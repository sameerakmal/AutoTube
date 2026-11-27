import logging
from datetime import UTC, datetime, time
from pathlib import Path
from threading import Lock
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.agents.provider import ResearchProblem, utc_now
from app.api.youtube import google_client
from app.core.config import AppConfig
from app.core.execution import media_lock
from app.graph.state import RunStatus
from app.models.database import AutomationRunRow, AutomationSettingsRow, VideoProductionRow, WorkflowRunRow
from app.schemas.research import ResearchMode
from app.services.research_runs import TERMINAL, ResearchRunner, read_channel_settings, workspace_lock
from app.services.video_runs import VideoRunner
from app.services.youtube_publications import Publications
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem

logger = logging.getLogger(__name__)


def production_id(research_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"autotube:dashboard:{research_id}")


def rerender_id(video_id: UUID, revision: int) -> UUID:
    return uuid5(NAMESPACE_URL, f"autotube:rerender:{video_id}:{revision}")


def dispatch_path(config: AppConfig) -> Path:
    return config.research_checkpoint_path.with_suffix(".dashboard-dispatch")


def start(engine: Engine, config: AppConfig, run_id: UUID, topic: str | None, strategy: UUID | None) -> UUID:
    with workspace_lock(dispatch_path(config)), Session(engine) as session:
        if session.get(AutomationRunRow, str(run_id)):
            raise YouTubeProblem("request_conflict", "Use Automation to recover the scheduled workflow.", 409)
        existing = session.get(WorkflowRunRow, str(run_id))
        if existing:
            saved_strategy = existing.strategy.get("strategy_id") if existing.strategy else None
            if not existing.dashboard_managed or existing.manual_topic != topic or saved_strategy != (
                str(strategy) if strategy else None
            ):
                raise YouTubeProblem("request_conflict", "This request ID belongs to a different generation request.", 409)
            return run_id
        settings = read_channel_settings(session)
        automation = session.get(AutomationSettingsRow, 1)
        if automation:
            from app.services.automation import daily_slot, open_run

            if open_run(session) or daily_slot(session, ZoneInfo(automation.timezone), utc_now()):
                raise YouTubeProblem("daily_short_limit", "Today's automation slot already has a workflow.", 409)
        tz = ZoneInfo(settings.timezone)
        midnight = datetime.combine(utc_now().astimezone(tz).date(), time.min, tz).astimezone(UTC)
        launched = session.scalar(select(func.count()).select_from(WorkflowRunRow).where(
            WorkflowRunRow.research_mode == ResearchMode.LIVE,
            WorkflowRunRow.created_at >= midnight,
        ))
        if launched >= min(settings.daily_video_count, 1):
            raise YouTubeProblem("daily_short_limit", "Today's Short generation limit has been reached. Resume the existing run if eligible.", 409)
        # Keep the start lock while the runner creates its own transaction.
        session.rollback()
        return ResearchRunner(engine, config).create(
            ResearchMode.LIVE, manual_topic=topic, strategy_id=strategy, dashboard_id=run_id,
        )


def record_dispatch_error(engine: Engine, run_id: UUID, code: str | None, message: str | None, retryable: bool) -> None:
    with Session(engine) as session:
        row = session.get(WorkflowRunRow, str(run_id))
        row.dashboard_error = {"code": code, "message": message, "retryable": retryable} if code else None
        session.commit()


def advance(engine: Engine, config: AppConfig, transport, run_id: UUID, progress=lambda _stage: None,
            *, allow_metadata_model: bool = True, autonomous: bool = False, video_id: UUID | None = None):
    progress("research")
    research = ResearchRunner(engine, config).resume(run_id)
    if research.status is not RunStatus.SUCCEEDED:
        return research
    progress("production")
    runner = VideoRunner(engine, config)
    primary_id = production_id(run_id)
    video_id = video_id or primary_id
    with Session(engine) as session:
        exists = session.get(VideoProductionRow, str(video_id)) is not None
    if not exists:
        if video_id != primary_id:
            runner.create_visual_rerender(primary_id, run_id=video_id)
        else:
            runner.create(run_id, use_live_media=True, run_id=video_id, **({"original_music": True, "autonomous": True} if autonomous else {}))
    video = runner.resume(video_id)
    if video.status is RunStatus.SUCCEEDED and not autonomous:
        progress("approval_queue")
        with google_client(transport) as client:
            publications = Publications(engine, config, client)
            if allow_metadata_model:
                publications.prepare(video_id)
            else:
                publications.prepare(video_id, allow_model=False)
    return video


def execute(engine: Engine, config: AppConfig, transport, run_id: UUID) -> None:
    try:
        with media_lock(config):
            with Session(engine) as session:
                research_row = session.get(WorkflowRunRow, str(run_id))
                research_row.dashboard_error = None
                session.commit()
            advance(engine, config, transport, run_id)
    except (ResearchProblem, VideoProblem, YouTubeProblem) as problem:
        retryable = (
            getattr(problem, "pause", False) or getattr(problem, "retryable", False)
            or getattr(problem, "temporary", False)
            or problem.code in {"active_run", "youtube_busy", "live_setup", "video_artifact_missing"}
        )
        record_dispatch_error(engine, run_id, problem.code, str(problem), retryable)
    except Exception:
        logger.error("Dashboard workflow execution stopped for run %s", run_id)
        record_dispatch_error(engine, run_id, "execution_stopped", "Execution stopped. Resume from the saved checkpoint.", True)


def resumable(status: str) -> bool:
    return status not in TERMINAL


def resume_research(engine: Engine, config: AppConfig, _transport, run_id: UUID) -> None:
    try:
        ResearchRunner(engine, config).resume(run_id)
        record_dispatch_error(engine, run_id, None, None, False)
    except ResearchProblem as problem:
        record_dispatch_error(engine, run_id, problem.code, str(problem), True)


def resume_video(engine: Engine, config: AppConfig, video_id: UUID) -> None:
    try:
        VideoRunner(engine, config).resume(video_id)
    except (ResearchProblem, VideoProblem) as problem:
        with Session(engine) as session:
            row = session.get(VideoProductionRow, str(video_id))
            row.last_error = {"stage": row.stage, "code": problem.code, "message": str(problem), "retryable": True}
            session.commit()


class BackgroundJobs:
    def __init__(self) -> None:
        self.lock = Lock()
        self.keys: set[str] = set()

    def active(self, key: str) -> bool:
        with self.lock:
            return key in self.keys

    def reserve(self, key: str) -> bool:
        with self.lock:
            if key in self.keys:
                return False
            self.keys.add(key)
            return True

    def run(self, key: str, function, *args) -> None:
        try:
            function(*args)
        finally:
            with self.lock:
                self.keys.discard(key)
