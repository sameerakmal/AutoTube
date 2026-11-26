"""A single workspace scheduler backed by an execution journal and the production checkpoints."""

import logging
import resource
import shutil
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine, exists, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agents.provider import ResearchProblem, utc_now
from app.agents.research import duplicate
from app.api.youtube import google_client
from app.core.config import AppConfig
from app.core.execution import media_lock, workspace_lock
from app.graph.state import RunStatus, WorkflowError, WorkflowStage
from app.models.database import (
    AutomationRunRow, AutomationSettingsRow, StrategyRunRow, VideoProductionRow, WorkflowRunRow,
)
from app.schemas.research import ResearchMode
from app.services import dashboard_jobs
from app.services.analytics_reports import performance_report
from app.services.maintenance import prune_temporary_artifacts
from app.services.research_runs import ResearchRunner, read_channel_settings
from app.services.strategies import approved_direction, propose_strategy
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
OPEN = ("queued", "running", "retry_wait")


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(strict=True)
    local_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Enter an IANA time zone such as Asia/Kolkata.") from None
        return value


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC)


def wall_time(day: date, local_time: time, zone: ZoneInfo) -> datetime:
    # Use the first occurrence on a fall-back day. In a spring gap the UTC
    # round trip shifts the requested time forward by the gap.
    return datetime.combine(day, local_time, zone).astimezone(UTC)


def day_start(day: date, zone: ZoneInfo) -> datetime:
    return wall_time(day, time.min, zone)


def daily_slot(session: Session, zone: ZoneInfo, now: datetime) -> AutomationRunRow | None:
    day = now.astimezone(zone).date()
    start = day_start(day, zone)
    return session.scalar(select(AutomationRunRow).where(or_(
        AutomationRunRow.day == day, AutomationRunRow.created_at >= start,
        AutomationRunRow.attempted_at >= start, AutomationRunRow.finished_at >= start,
    )).order_by(AutomationRunRow.created_at.desc()).limit(1))


def other_live_work(session: Session, zone: ZoneInfo, day: date) -> bool:
    start, end = day_start(day, zone), day_start(day + timedelta(days=1), zone)
    return bool(session.scalar(select(or_(
        exists().where(WorkflowRunRow.research_mode == ResearchMode.LIVE,
                       WorkflowRunRow.created_at >= start, WorkflowRunRow.created_at < end,
                       ~exists().where(AutomationRunRow.id == WorkflowRunRow.id)),
        exists().where(VideoProductionRow.research_run_id == WorkflowRunRow.id,
                       WorkflowRunRow.research_mode == ResearchMode.LIVE,
                       VideoProductionRow.status == RunStatus.SUCCEEDED,
                       VideoProductionRow.updated_at >= start, VideoProductionRow.updated_at < end,
                       ~exists().where(AutomationRunRow.id == WorkflowRunRow.id)),
    ))))


def schedule_times(session: Session, settings: AutomationSettingsRow, now: datetime) -> tuple[datetime | None, datetime]:
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    clock = time.fromisoformat(settings.local_time)
    today_at = wall_time(today, clock, zone)
    due = today_at if today_at <= now else wall_time(today - timedelta(days=1), clock, zone)
    future = today_at if now < today_at else wall_time(today + timedelta(days=1), clock, zone)
    effective = aware(settings.effective_at) if settings.effective_at else now
    if daily_slot(session, zone, now) or other_live_work(session, zone, today):
        return None, wall_time(today + timedelta(days=1), clock, zone)
    due_day = due.astimezone(zone).date()
    covered = session.scalar(select(exists().where(or_(
        AutomationRunRow.scheduled_for >= due, AutomationRunRow.day == due_day,
    ))))
    if due < effective or covered or (due_day != today and other_live_work(session, zone, due_day)):
        return None, future
    return due, future


def open_run(session: Session) -> AutomationRunRow | None:
    return session.scalar(select(AutomationRunRow).where(AutomationRunRow.status.in_(OPEN))
                          .order_by(AutomationRunRow.created_at.desc()).limit(1))


def production_allowed(session: Session) -> bool:
    return read_channel_settings(session).daily_video_count > 0


def issue(code: str, message: str, retryable: bool = False,
          retry_after: float | None = None) -> WorkflowError:
    return WorkflowError(stage=WorkflowStage.LOAD_CONTEXT, code=code, message=message,
                         retryable=retryable, retry_after=retry_after)


def metrics() -> tuple[float, int, int]:
    app, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    scale = 1 if sys.platform == "darwin" else 1024
    return (app.ru_utime + app.ru_stime + children.ru_utime + children.ru_stime,
            int(app.ru_maxrss * scale), int(children.ru_maxrss * scale))


def artifact_size(folder: Path) -> int:
    try:
        return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file() and not path.is_symlink())
    except OSError:
        return 0


class Scheduler:
    def __init__(self, engine: Engine, config: AppConfig, transport=None, *, clock=utc_now):
        self.engine, self.config, self.transport, self.clock = engine, config, transport, clock
        self.wake = Event()
        self.stop = Event()
        self.admission = dashboard_jobs.dispatch_path(config)

    def configure(self, schedule: Schedule) -> None:
        with workspace_lock(self.admission), Session(self.engine) as session:
            row = session.get(AutomationSettingsRow, 1)
            changed = any(getattr(row, key) != value for key, value in schedule.model_dump().items())
            if changed:
                for key, value in schedule.model_dump().items():
                    setattr(row, key, value)
                row.effective_at = self.clock() if row.enabled else None
                session.commit()
        self.wake.set()

    @staticmethod
    def reserve(session: Session, settings: AutomationSettingsRow, now: datetime,
                due: datetime, trigger: str) -> AutomationRunRow:
        row = AutomationRunRow(id=str(uuid4()), day=now.astimezone(ZoneInfo(settings.timezone)).date(),
                               timezone=settings.timezone, trigger=trigger, scheduled_for=due,
                               created_at=now, status="queued", stage="analytics")
        session.add(row)
        return row

    def trigger(self) -> str:
        with workspace_lock(self.admission), Session(self.engine) as session:
            if not production_allowed(session):
                raise YouTubeProblem("daily_short_limit", "The channel's daily Short target is zero.", 409)
            now = self.clock()
            settings = session.get(AutomationSettingsRow, 1)
            zone = ZoneInfo(settings.timezone)
            existing = daily_slot(session, zone, now)
            if existing:
                return existing.id
            if open_run(session):
                raise YouTubeProblem("automation_pending", "Recover the existing automation run first.", 409)
            if other_live_work(session, zone, now.astimezone(zone).date()):
                raise YouTubeProblem("daily_short_limit", "Today's Short generation slot is already in use.", 409)
            row = self.reserve(session, settings, now, now, "manual")
            run_id = row.id
            session.commit()
        self.wake.set()
        return run_id

    def eligible(self, row: AutomationRunRow, now: datetime) -> bool:
        return row.status in {"running", "retry_wait"} and row.attempts < MAX_ATTEMPTS and (
            row.retry_at is None or aware(row.retry_at) <= now
        )

    def recover(self, run_id: UUID) -> None:
        with media_lock(self.config), workspace_lock(self.admission), Session(self.engine) as session:
            if not production_allowed(session):
                raise YouTubeProblem("daily_short_limit", "The channel's daily Short target is zero.", 409)
            row = open_run(session)
            now = self.clock()
            if row is None or row.id != str(run_id) or not self.eligible(row, now):
                raise YouTubeProblem("automation_recovery_unavailable", "This run is outside its recovery window.", 409)
            row.status = "queued"
            row.retry_at = None
            session.commit()
        self.wake.set()

    def claim(self, now: datetime) -> str | None:
        with workspace_lock(self.admission), Session(self.engine) as session:
            if not production_allowed(session):
                return None
            settings = session.get(AutomationSettingsRow, 1)
            row = open_run(session)
            if row is None:
                if not settings.enabled:
                    return None
                due, _ = schedule_times(session, settings, now)
                if due is None:
                    return None
                row = self.reserve(session, settings, now, due, "scheduled")
                session.flush()
            elif not settings.enabled and row.status != "queued":
                return None
            elif row.retry_at and aware(row.retry_at) > now:
                return None

            if row.attempts >= MAX_ATTEMPTS:
                row.status, row.finished_at = "failed", now
                row.error = {"code": "interrupted", "message": "The worker stopped during the final recovery attempt."}
                session.commit()
                return None

            row.status, row.attempted_at = "running", now
            row.attempts += 1
            row.retry_at = None
            run_id = row.id
            session.commit()
            return run_id

    def tick(self) -> None:
        now = self.clock()
        with Session(self.engine) as session:
            settings = session.get(AutomationSettingsRow, 1)
            pending = open_run(session) if settings else None
            if pending:
                if not settings.enabled and pending.status != "queued":
                    return
                if pending.retry_at and aware(pending.retry_at) > now:
                    return
            elif not settings or not settings.enabled or schedule_times(session, settings, now)[0] is None:
                return
            if not production_allowed(session):
                return
        try:
            with media_lock(self.config):
                if self.stop.is_set():
                    return
                if run_id := self.claim(self.clock()):
                    self.execute(UUID(run_id))
        except ResearchProblem as problem:
            if problem.code != "active_run":
                raise

    def progress(self, run_id: UUID, stage: str) -> None:
        with Session(self.engine) as session:
            row = session.get(AutomationRunRow, str(run_id))
            row.stage = stage
            session.commit()

    def research(self, run_id: UUID) -> None:
        with Session(self.engine) as session:
            if session.get(WorkflowRunRow, str(run_id)):
                return
            channel = read_channel_settings(session)
            history = list(session.scalars(select(WorkflowRunRow).where(
                WorkflowRunRow.research_mode == ResearchMode.LIVE,
            ).order_by(WorkflowRunRow.created_at.desc()).limit(100)))
            topics = [row.selected_topic for row in history if row.selected_topic]
            inputs = session.scalars(select(WorkflowRunRow.strategy).where(WorkflowRunRow.strategy.is_not(None)))
            used = {strategy["strategy_id"] for strategy in inputs}
            strategies = session.scalars(select(StrategyRunRow).where(StrategyRunRow.decision.is_not(None))
                                         .order_by(StrategyRunRow.created_at.desc(), StrategyRunRow.id.desc()))
            strategy_id = None
            for row in strategies:
                if row.id in used or row.decision["recommendation_index"] is None:
                    continue
                try:
                    direction = approved_direction(session, UUID(row.id), channel)
                except ResearchProblem:
                    continue
                if not duplicate(direction.topic, topics):
                    strategy_id = direction.strategy_id
                    break

        runner = ResearchRunner(self.engine, self.config)
        runner.require_live_setup(channel)
        self.progress(run_id, "analytics")
        report = performance_report(self.engine, self.config)
        self.progress(run_id, "strategy")
        if strategy_id is None:
            # A newly drafted recommendation remains in the human decision queue.
            with google_client(self.transport) as client:
                try:
                    propose_strategy(self.engine, self.config, client,
                                     strategy_id=uuid5(NAMESPACE_URL, f"autotube:daily-strategy:{run_id}"), report=report)
                except ResearchProblem as problem:
                    if problem.code != "strategy_no_ideas":
                        raise
        runner.create(ResearchMode.LIVE, strategy_id=strategy_id, dashboard_id=run_id)

    def execute(self, run_id: UUID) -> None:
        started = monotonic()
        cpu_start, _, _ = metrics()
        error = None
        stage = None
        try:
            self.config.video_output_dir.mkdir(parents=True, exist_ok=True)
            try:
                prune_temporary_artifacts(self.config, self.clock())
            except OSError:
                logger.warning("Automation scratch-file cleanup could not finish")
            if shutil.disk_usage(self.config.video_output_dir).free < self.config.minimum_free_disk_mib * 1024**2:
                raise ResearchProblem("disk_space_low", "Free space is below the configured media threshold.")
            self.research(run_id)
            result = dashboard_jobs.advance(self.engine, self.config, self.transport, run_id,
                                            lambda name: self.progress(run_id, name), allow_metadata_model=False)
            if result.status is not RunStatus.SUCCEEDED:
                stage = result.stage
                error = result.errors[-1] if result.errors else issue(
                    "workflow_failed", "The workflow stopped before passing its quality gates.",
                )
                if result.status is not RunStatus.PAUSED:
                    error = error.model_copy(update={"retryable": False})
        except ResearchProblem as problem:
            error = issue(problem.code, str(problem), problem.pause or problem.code == "active_run", problem.retry_after)
        except (VideoProblem, YouTubeProblem) as problem:
            error = issue(problem.code, str(problem), getattr(problem, "temporary", False) or
                          problem.code in {"youtube_busy", "media_tool_timeout"})
        except Exception as exc:
            logger.error("Automation run %s stopped with %s", run_id, type(exc).__name__)
            error = issue("execution_stopped", "Execution stopped. The worker can retry from its checkpoint.", True)

        now = self.clock()
        cpu, app_rss, child_rss = metrics()
        folder = self.config.video_output_dir / str(dashboard_jobs.production_id(run_id))
        output_bytes = artifact_size(folder)
        with Session(self.engine) as session:
            row = session.get(AutomationRunRow, str(run_id))
            totals = row.resources or {}
            row.resources = {
                "active_seconds": round(totals.get("active_seconds", 0) + monotonic() - started, 2),
                "cpu_seconds": round(totals.get("cpu_seconds", 0) + cpu - cpu_start, 2),
                "app_peak_rss_bytes": app_rss, "child_peak_rss_bytes": child_rss,
                "artifact_bytes": output_bytes,
                "elapsed_seconds": round((now - aware(row.created_at)).total_seconds(), 2),
            }
            if stage:
                row.stage = stage
            row.error = {"code": error.code, "message": error.message} if error else None
            if error and error.retryable and row.attempts < MAX_ATTEMPTS:
                delay = max(60 * 2 ** (row.attempts - 1), error.retry_after or 0)
                retry_at = now + timedelta(seconds=delay)
                if error.code == "daily_request_limit":
                    retry_at = max(retry_at, datetime.combine(now.date() + timedelta(days=1), time.min, UTC))
                row.status, row.retry_at = "retry_wait", retry_at
            else:
                row.status, row.finished_at = ("failed" if error else "succeeded"), now
            session.commit()
            logger.info("Automation run %s finished attempt %d (%s, %s)", run_id, row.attempts, row.status,
                        row.error["code"] if row.error else row.stage)

    def serve(self) -> None:
        reported = None
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.tick()
                reported = None
            except Exception as exc:
                reason = "database unavailable or migrations pending" if isinstance(exc, OperationalError) else type(exc).__name__
                if reported != reason:
                    logger.warning("Automation scheduler waiting: %s", reason)
                    reported = reason
            self.wake.wait(self.config.automation_poll_seconds)

    def snapshot(self, session: Session) -> dict:
        settings = session.get(AutomationSettingsRow, 1)
        now = self.clock()
        due, next_time = schedule_times(session, settings, now)
        allowed = production_allowed(session)
        pending = open_run(session)
        if pending is not None:
            next_time = aware(pending.retry_at) if pending.retry_at else now
        running = False
        if pending and pending.status == "running":
            try:
                with media_lock(self.config):
                    pass
            except ResearchProblem:
                running = True
        rows = session.execute(select(AutomationRunRow, WorkflowRunRow.id)
                               .outerjoin(WorkflowRunRow, WorkflowRunRow.id == AutomationRunRow.id)
                               .order_by(AutomationRunRow.created_at.desc()).limit(30))
        history = [{
            "id": row.id, "day": row.day, "timezone": row.timezone, "trigger": row.trigger, "status": row.status,
            "stage": row.stage, "attempts": row.attempts, "error": row.error, "resources": row.resources,
            "scheduled_for": aware(row.scheduled_for), "attempted_at": aware(row.attempted_at) if row.attempted_at else None,
            "finished_at": aware(row.finished_at) if row.finished_at else None,
            "retry_at": aware(row.retry_at) if row.retry_at else None,
            "eligible_recovery": pending is not None and row.id == pending.id
            and allowed and not running and self.eligible(row, now),
            "research_id": research_id,
        } for row, research_id in rows]
        return {
            "enabled": settings.enabled, "local_time": settings.local_time, "timezone": settings.timezone,
            "next_execution": (next_time if pending else due or next_time) if settings.enabled and allowed else None,
            "generation_paused": not allowed,
            "active": running, "max_attempts": MAX_ATTEMPTS, "history": history,
            "last_execution": next((row for row in history if row["attempts"]), None),
        }
