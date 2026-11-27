"""A single workspace scheduler backed by an execution journal and the production checkpoints."""

import logging
import re
import resource
import shutil
import sys
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Event
from typing import Literal
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine, exists, func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agents.provider import ResearchProblem, utc_now
from app.agents.research import duplicate
from app.api.youtube import google_client
from app.core.config import AppConfig
from app.core.execution import media_lock, workspace_lock
from app.graph.state import RunStatus, WorkflowError, WorkflowStage
from app.models.database import (
    AutomationEventRow, AutomationRunRow, AutomationSettingsRow, StrategyRunRow, VideoProductionRow, WorkflowRunRow,
    YouTubeConnectionRow, YouTubePublicationRow, YouTubeUploadRow,
)
from app.schemas.research import ResearchMode
from app.schemas.youtube import PublicationStatus
from app.services import autonomous_release, dashboard_jobs
from app.services.publishing_controls import (
    AUTONOMOUS, EPOCHBYTE, PUBLIC_TEST, PUBLIC_ZONE, TEST_PRODUCTION_RESUME, audit, aware,
    controls_path, public_count, require_public_controls,
)
from app.services.publishing_gate import review_release
from app.services.analytics_reports import performance_report
from app.services.maintenance import prune_temporary_artifacts
from app.services.research_runs import ResearchRunner, read_channel_settings
from app.services.strategies import approved_direction, decide_strategy, propose_strategy
from app.services.youtube_analytics import YouTubeAnalytics
from app.services.youtube_oauth import YouTubeOAuth
from app.services.youtube_publications import publication_lock
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
OPEN = ("queued", "running", "retry_wait", "release_wait", "paused")
CLOCK_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
FAILURE_LIMIT = 3
GENERATION_TEST_AUTHORIZED = "generation_test_authorized"


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(strict=True)
    local_time: str = Field(pattern=CLOCK_PATTERN)
    mode: Literal["manual", "semi_autonomous", "fully_autonomous"] | None = None
    publish_time: str | None = Field(default=None, pattern=CLOCK_PATTERN)
    public_enabled: bool | None = Field(default=None, strict=True)
    authorize_public: bool = Field(default=False, strict=True)
    timezone: str = Field(min_length=1, max_length=64)
    generation_test_day: date | None = None

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Enter an IANA time zone such as Asia/Kolkata.") from None
        return value


def wall_time(day: date, local_time: time, zone: ZoneInfo) -> datetime:
    # Use the first occurrence on a fall-back day. In a spring gap the UTC
    # round trip shifts the requested time forward by the gap.
    return datetime.combine(day, local_time, zone).astimezone(UTC)


def day_start(day: date, zone: ZoneInfo) -> datetime:
    return wall_time(day, time.min, zone)


def daily_slot(session: Session, zone: ZoneInfo, now: datetime, *, same_day_only: bool = False) -> AutomationRunRow | None:
    day = now.astimezone(zone).date()
    start = day_start(day, zone)
    condition = AutomationRunRow.day == day if same_day_only else or_(
        AutomationRunRow.day == day, AutomationRunRow.created_at >= start,
        AutomationRunRow.attempted_at >= start, AutomationRunRow.finished_at >= start,
    )
    return session.scalar(select(AutomationRunRow).where(condition).order_by(AutomationRunRow.created_at.desc()).limit(1))


def other_live_work(session: Session, zone: ZoneInfo, day: date, *, generation_test: bool = False) -> bool:
    start, end = day_start(day, zone), day_start(day + timedelta(days=1), zone)
    research = exists().where(
        WorkflowRunRow.research_mode == ResearchMode.LIVE, WorkflowRunRow.created_at >= start,
        WorkflowRunRow.created_at < end, ~exists().where(AutomationRunRow.id == WorkflowRunRow.id),
    )
    if generation_test:
        research = research.where(WorkflowRunRow.status != RunStatus.FAILED)
    return bool(session.scalar(select(or_(
        research,
        exists().where(VideoProductionRow.research_run_id == WorkflowRunRow.id,
                       WorkflowRunRow.research_mode == ResearchMode.LIVE,
                       VideoProductionRow.status == RunStatus.SUCCEEDED,
                       VideoProductionRow.updated_at >= start, VideoProductionRow.updated_at < end,
                       ~exists().where(AutomationRunRow.id == WorkflowRunRow.id)),
    ))))


def schedule_times(session: Session, settings: AutomationSettingsRow, now: datetime,
                   *, same_day_only: bool = False, test_receipt_id: str | None = None) -> tuple[datetime | None, datetime]:
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    clock = time.fromisoformat(settings.local_time)
    today_at = wall_time(today, clock, zone)
    due = today_at if today_at <= now else wall_time(today - timedelta(days=1), clock, zone)
    future = today_at if now < today_at else wall_time(today + timedelta(days=1), clock, zone)
    effective = aware(settings.effective_at) if settings.effective_at else now
    current = daily_slot(session, zone, now, same_day_only=same_day_only)
    if ((current and current.id != test_receipt_id)
            or other_live_work(session, zone, today, generation_test=test_receipt_id is not None)):
        return None, wall_time(today + timedelta(days=1), clock, zone)
    due_day = due.astimezone(zone).date()
    coverage = select(AutomationRunRow.id).where(or_(
        AutomationRunRow.scheduled_for >= due, AutomationRunRow.day == due_day,
    ))
    if test_receipt_id:
        coverage = coverage.where(AutomationRunRow.id != test_receipt_id)
    covered = session.scalar(select(coverage.exists()))
    if due < effective or covered or (due_day != today and (same_day_only or other_live_work(session, zone, due_day))):
        return None, future
    return due, future


def published_test_receipt(session: Session, day: date) -> AutomationRunRow | None:
    return session.scalar(select(AutomationRunRow).where(
        AutomationRunRow.day == day, AutomationRunRow.trigger == PUBLIC_TEST,
        AutomationRunRow.status == "succeeded", AutomationRunRow.release_started_at.is_not(None),
        AutomationRunRow.published_at >= day_start(day, PUBLIC_ZONE),
        AutomationRunRow.published_at < day_start(day + timedelta(days=1), PUBLIC_ZONE),
    ))


def open_run(session: Session) -> AutomationRunRow | None:
    return session.scalar(select(AutomationRunRow).where(AutomationRunRow.status.in_(OPEN))
                          .order_by(AutomationRunRow.created_at.desc()).limit(1))


def production_allowed(session: Session) -> bool:
    return read_channel_settings(session).daily_video_count > 0


def awaiting_oauth(session: Session, row: AutomationRunRow) -> bool:
    if not row.dashboard_public or row.stage != "authorization_required":
        return False
    connection = session.get(YouTubeConnectionRow, 1)
    return not connection or not connection.encrypted_tokens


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
        with (workspace_lock(self.admission), workspace_lock(controls_path(self.config)),
              Session(self.engine) as session):
            row = session.get(AutomationSettingsRow, 1)
            fields = schedule.model_dump(exclude_unset=True, exclude={"authorize_public", "generation_test_day"})
            if schedule.mode is None:
                fields["mode"] = "semi_autonomous" if schedule.enabled else (
                    "manual" if row.mode == "manual" else row.mode
                )
            if self.config.daily_public_review_enabled:
                if fields["mode"] == AUTONOMOUS:
                    raise YouTubeProblem("invalid_automation_mode", "Select semi-autonomous dashboard approval.")
                if fields["mode"] == "semi_autonomous" and schedule.timezone != PUBLIC_ZONE.key:
                    raise YouTubeProblem("public_timezone_required", "EpochByte daily drafts use Asia/Kolkata.")
            if fields["mode"] == "manual":
                fields["enabled"] = False
            if fields["mode"] != AUTONOMOUS:
                fields["public_enabled"] = False
            if schedule.authorize_public and not fields.get("public_enabled"):
                raise YouTubeProblem("authorization_requires_publishing", "Enable autonomous publishing to record its authorization.")
            old_schedule = (row.enabled, row.local_time, row.timezone)
            old_mode = row.mode
            changed = any(getattr(row, key) != value for key, value in fields.items())
            for key, value in fields.items():
                setattr(row, key, value)
            if row.public_enabled:
                if row.timezone != PUBLIC_ZONE.key:
                    raise YouTubeProblem("public_timezone_required", "EpochByte public releases use Asia/Kolkata.")
                require_public_controls(self.config, row, activating=True)
                if not (row.authorized_at or schedule.authorize_public):
                    raise YouTubeProblem("autonomous_authorization_required", "Explicitly authorize daily EpochByte public releases.")
                with google_client(self.transport) as client:
                    autonomous_release.require_release_grant(session, YouTubeOAuth(self.engine, self.config, client))
                if row.authorized_at is None:
                    row.authorized_at = self.clock()
                    audit(session, "autonomous_authorized", channel_id=EPOCHBYTE,
                          action_scope="direct public upload of one individually approved Short per IST day")
            if old_schedule != (row.enabled, row.local_time, row.timezone) or old_mode != row.mode:
                row.effective_at = self.clock() if row.enabled else None
                if row.enabled and row.mode == AUTONOMOUS:
                    zone = ZoneInfo(row.timezone)
                    now = self.clock()
                    today = wall_time(now.astimezone(zone).date(), time.fromisoformat(row.local_time), zone)
                    row.effective_at = min(now, today)
            if schedule.generation_test_day is not None:
                now = self.clock()
                today = now.astimezone(PUBLIC_ZONE).date()
                receipt = published_test_receipt(session, today)
                if (not self.config.daily_public_review_enabled or not row.enabled
                        or row.mode != "semi_autonomous" or schedule.generation_test_day != today or not receipt):
                    raise YouTubeProblem("generation_test_unavailable",
                                         "A same-day generation test requires an enabled dashboard schedule and a published test receipt.")
                scheduled = wall_time(today, time.fromisoformat(row.local_time), PUBLIC_ZONE)
                row.effective_at = min(aware(row.effective_at) if row.effective_at else now, scheduled)
                if session.scalar(select(AutomationEventRow.id).where(
                    AutomationEventRow.action == GENERATION_TEST_AUTHORIZED, AutomationEventRow.run_id == receipt.id,
                ).limit(1)) is None:
                    audit(session, GENERATION_TEST_AUTHORIZED, receipt.id, day=today.isoformat())
            if changed:
                audit(session, "settings_changed", mode=row.mode, enabled=row.enabled, local_time=row.local_time,
                      timezone=row.timezone, publish_time=row.publish_time, public_enabled=row.public_enabled)
            session.commit()
        self.wake.set()

    def emergency(self, stop: bool) -> None:
        with Session(self.engine) as session:
            row = session.get(AutomationSettingsRow, 1)
            row.emergency_stop = stop
            row.enabled = False
            row.public_enabled = False
            if not stop:
                row.suspended = False
            audit(session, "emergency_stop" if stop else "controls_reset")
            session.commit()
        self.wake.set()

    @staticmethod
    def blocked(settings, row=None) -> bool:
        return settings.emergency_stop or settings.suspended or (
            row is not None and row.trigger == "scheduled" and not settings.enabled
        ) or (
            row is not None and row.mode == AUTONOMOUS and (
                settings.mode != AUTONOMOUS or not settings.public_enabled
            )
        ) or (
            row is not None and row.dashboard_public and (not settings.enabled or settings.mode != "semi_autonomous")
        )

    def reserve(self, session: Session, settings: AutomationSettingsRow, now: datetime,
                due: datetime, trigger: str, *, generation_test: bool = False) -> AutomationRunRow:
        row = AutomationRunRow(id=str(uuid4()), day=now.astimezone(ZoneInfo(settings.timezone)).date(),
                               timezone=settings.timezone, trigger=trigger, scheduled_for=due,
                               created_at=now, status="queued", stage="analytics", mode=settings.mode,
                               dashboard_public=self.config.daily_public_review_enabled and settings.mode == "semi_autonomous",
                               generation_test=generation_test)
        session.add(row)
        session.flush()
        audit(session, "run_reserved", row.id, trigger=trigger, mode=row.mode, generation_test=generation_test)
        return row

    def trigger(self) -> str:
        with workspace_lock(self.admission), Session(self.engine) as session:
            if not production_allowed(session):
                raise YouTubeProblem("daily_short_limit", "The channel's daily Short target is zero.", 409)
            now = self.clock()
            settings = session.get(AutomationSettingsRow, 1)
            if self.blocked(settings):
                raise YouTubeProblem("automation_paused", "Clear emergency stop or automatic suspension before running.")
            if settings.mode == AUTONOMOUS:
                require_public_controls(self.config, settings)
            zone = ZoneInfo(settings.timezone)
            existing = daily_slot(session, zone, now, same_day_only=self.config.daily_public_review_enabled)
            if existing:
                return existing.id
            if self.config.daily_public_review_enabled and settings.mode == "semi_autonomous" and not settings.enabled:
                raise YouTubeProblem("automation_paused", "Enable daily automation before starting a daily draft.")
            if open_run(session):
                raise YouTubeProblem("automation_pending", "Recover the existing automation run first.", 409)
            if other_live_work(session, zone, now.astimezone(zone).date()):
                raise YouTubeProblem("daily_short_limit", "Today's Short generation slot is already in use.", 409)
            configured = wall_time(now.astimezone(zone).date(), time.fromisoformat(settings.local_time), zone)
            due = configured if settings.mode == AUTONOMOUS and configured < now else now
            row = self.reserve(session, settings, now, due, "manual")
            run_id = row.id
            session.commit()
        self.wake.set()
        return run_id

    def eligible(self, row: AutomationRunRow, now: datetime) -> bool:
        return row.status in {"running", "retry_wait", "release_wait", "paused"} and row.attempts < MAX_ATTEMPTS and (
            row.retry_at is None or aware(row.retry_at) <= now
        )

    def recover(self, run_id: UUID) -> None:
        with media_lock(self.config), workspace_lock(self.admission), Session(self.engine) as session:
            if not production_allowed(session):
                raise YouTubeProblem("daily_short_limit", "The channel's daily Short target is zero.", 409)
            row = open_run(session)
            now = self.clock()
            if row is None:
                failed = session.get(AutomationRunRow, str(run_id))
                if failed and failed.generation_test and failed.status == "failed":
                    self.requeue_test_research(session, failed, now)
                    session.commit()
                    self.wake.set()
                    return
            if row is None or row.id != str(run_id) or not self.eligible(row, now):
                raise YouTubeProblem("automation_recovery_unavailable", "This run is outside its recovery window.", 409)
            settings = session.get(AutomationSettingsRow, 1)
            if row.mode == AUTONOMOUS:
                require_public_controls(self.config, settings)
            if self.blocked(settings) and row.mode == AUTONOMOUS:
                raise YouTubeProblem("automation_paused", "Resume automation before recovering this run.")
            row.status = "queued"
            row.retry_at = None
            audit(session, "recovery_requested", row.id)
            session.commit()
        self.wake.set()

    def schedule_test_production_resume(self, run_id: UUID, request_limit: int,
                                        repairs: dict[int, str] | None = None,
                                        reference_shots: dict | None = None) -> None:
        """Queue a bounded production correction for a public-locked daily test."""
        now = self.clock()
        with media_lock(self.config), workspace_lock(self.admission), Session(self.engine) as session:
            run = session.get(AutomationRunRow, str(run_id))
            settings = session.get(AutomationSettingsRow, 1)
            current_limit = read_channel_settings(session).daily_api_request_limit
            previous = self.test_production_resume(session, str(run_id))
            if (
                not run or run.status != "failed" or not run.generation_test or not run.dashboard_public
                or run.trigger != "scheduled" or run.release_started_at or run.published_at
                or run.day != now.astimezone(PUBLIC_ZONE).date() or self.blocked(settings, run)
                or not self.test_receipt_id(session, settings, now) or open_run(session) is not None
                or not production_allowed(session) or not current_limit or not current_limit < request_limit <= current_limit + 10
            ):
                raise YouTubeProblem("automation_recovery_unavailable", "This daily test is outside its production recovery window.", 409)

            video_id = str(dashboard_jobs.production_id(run_id))
            video = session.get(VideoProductionRow, video_id)
            error = (run.error or {}).get("code")
            if repairs or reference_shots:
                checks = (run.safety or {}).get("checks", {})
                issues = (run.safety or {}).get("issues", [])
                flagged = {int(number) for issue in issues for number in re.findall(r"\bimage (\d+)\b", issue, re.I)}
                previous_references = (previous or {}).get("reference_shots", {})
                unrendered = False
                if previous_references and reference_shots and not previous.get("reclaimed"):
                    # A draining worker may have claimed the slot before it loaded
                    # the reference-shot code. Requeue only if both reviews used the same artifact.
                    reviews = list(session.scalars(select(AutomationEventRow.details).where(
                        AutomationEventRow.run_id == run.id, AutomationEventRow.action == "safety_result",
                    ).order_by(AutomationEventRow.id.desc()).limit(2)))
                    digests = [review.get("artifact_sha256") for review in reviews]
                    unrendered = len(digests) == 2 and bool(digests[0]) and digests[0] == digests[1]
                    if unrendered:
                        flagged.update(map(int, previous_references))
                eligible = (
                    previous and error == "publishing_safety_failed"
                    and (unrendered or (
                        not previous_references and bool(previous.get("repairs")) == bool(reference_shots)
                    ))
                    and {key for key, passed in checks.items() if not passed} == {"illustration_review"}
                    and set(repairs or map(int, reference_shots)) == flagged and 1 <= len(flagged) <= 4
                    and all(10 <= len(prompt.strip()) <= 500 for prompt in (repairs or {}).values())
                    and video and video.status == RunStatus.SUCCEEDED
                )
            else:
                unrendered = False
                eligible = (
                    not previous and error == "cloudflare_quota" and run.stage == WorkflowStage.SELECT_MEDIA
                    and video and video.status == RunStatus.FAILED and video.stage == WorkflowStage.SELECT_MEDIA
                    and (video.last_error or {}).get("code") == "cloudflare_quota"
                )
            if (
                not eligible or video.research_run_id != run.id
                or session.get(YouTubePublicationRow, video_id) or session.get(YouTubeUploadRow, video_id)
            ):
                raise YouTubeProblem("automation_recovery_unavailable", "No eligible saved production checkpoint was found.", 409)

            audit(session, TEST_PRODUCTION_RESUME, run.id, video_id=video_id, request_limit=request_limit,
                  attempt=run.attempts + 1, repairs={str(i): prompt for i, prompt in (repairs or {}).items()},
                  reference_shots=reference_shots or {}, reclaimed=unrendered)
            video.status, video.last_error, video.updated_at = RunStatus.QUEUED, None, now
            run.status, run.finished_at, run.retry_at, run.error, run.safety = "queued", None, None, None, None
            session.commit()
        self.wake.set()

    @staticmethod
    def test_production_resume(session: Session, run_id: str) -> dict | None:
        return session.scalar(select(AutomationEventRow.details).where(
            AutomationEventRow.run_id == run_id, AutomationEventRow.action == TEST_PRODUCTION_RESUME,
        ).order_by(AutomationEventRow.id.desc()).limit(1))

    def can_requeue_test_research(self, session: Session, settings: AutomationSettingsRow,
                                  run: AutomationRunRow, now: datetime) -> bool:
        error = (run.error or {}).get("code")
        if (
            not run.generation_test or run.status != "failed"
            or run.day != now.astimezone(PUBLIC_ZONE).date() or run.attempts >= MAX_ATTEMPTS
            or self.blocked(settings, run) or not run.dashboard_public
            or run.release_started_at or run.published_at or run.safety
            or (error not in {"insufficient_evidence", "no_eligible_topic"}
                and not (error == "invalid_model_output" and run.stage == WorkflowStage.COLLECT_EVIDENCE))
            or not self.test_receipt_id(session, settings, now)
        ):
            return False
        research = session.get(WorkflowRunRow, run.id)
        return bool(research and research.status == RunStatus.FAILED and not session.scalar(select(or_(
            exists().where(VideoProductionRow.research_run_id == run.id),
            exists().where(AutomationEventRow.run_id == run.id, AutomationEventRow.action == self.requeue_event(run)),
        ))))

    def requeue_test_research(self, session: Session, run: AutomationRunRow, now: datetime) -> None:
        settings = session.get(AutomationSettingsRow, 1)
        if not self.can_requeue_test_research(session, settings, run, now):
            raise YouTubeProblem("automation_recovery_unavailable", "This run is outside its recovery window.", 409)
        research = session.get(WorkflowRunRow, run.id)
        research.status, research.stage = RunStatus.QUEUED, WorkflowStage.LOAD_CONTEXT
        research.finished_at = research.research_error = research.dashboard_error = None
        research.updated_at = now
        run.status, run.stage = "queued", "research"
        audit(session, self.requeue_event(run), run.id)
        run.finished_at = run.retry_at = run.error = None

    @staticmethod
    def requeue_event(run: AutomationRunRow) -> str:
        if (run.error or {}).get("code") == "invalid_model_output":
            return "test_evidence_requeued"
        return "test_research_requeued"

    def claim(self, now: datetime) -> str | None:
        review_lock = publication_lock(self.config) if self.config.daily_public_review_enabled else nullcontext()
        with workspace_lock(self.admission), review_lock, Session(self.engine) as session:
            if not production_allowed(session):
                return None
            settings = session.get(AutomationSettingsRow, 1)
            row = open_run(session)
            if row and row.mode == AUTONOMOUS and settings.mode != AUTONOMOUS:
                row.status, row.finished_at = "skipped", now
                row.error = {"code": "mode_changed", "message": "Operating mode changed before public release."}
                audit(session, "run_finished", row.id, status="skipped", **row.error)
                session.commit()
                row = None
            if self.blocked(settings, row):
                return None
            if row is None:
                if not settings.enabled or settings.mode == "manual":
                    return None
                if settings.mode == AUTONOMOUS and not settings.public_enabled:
                    return None
                test_receipt_id = self.test_receipt_id(session, settings, now)
                due, _ = schedule_times(session, settings, now, same_day_only=self.config.daily_public_review_enabled,
                                        test_receipt_id=test_receipt_id)
                if due is None:
                    return None
                row = self.reserve(session, settings, now, due, "scheduled", generation_test=test_receipt_id is not None)
            elif not settings.enabled and row.status != "queued" and row.mode != AUTONOMOUS:
                return None
            elif awaiting_oauth(session, row):
                return None
            elif row.retry_at and aware(row.retry_at) > now:
                return None

            if row.dashboard_public and row.published_at:
                row.status, row.stage = "succeeded", "published"
                row.finished_at, row.retry_at, row.error = now, None, None
                session.commit()
                return None
            continuation = row.status in {"release_wait", "paused"}
            test_resume = self.test_production_resume(session, row.id) if row.generation_test else None
            authorized_attempt = (
                test_resume and row.status == "queued" and test_resume["attempt"] == row.attempts + 1
            )
            if authorized_attempt and row.day != now.astimezone(PUBLIC_ZONE).date():
                row.status, row.finished_at = "failed", now
                row.error = {"code": "generation_test_expired", "message": "The daily generation test window closed."}
                audit(session, "run_finished", row.id, status="failed", **row.error)
                session.commit()
                return None
            if row.attempts >= MAX_ATTEMPTS and not continuation and not authorized_attempt:
                row.status, row.finished_at = "failed", now
                row.error = {"code": "interrupted", "message": "The worker stopped during the final recovery attempt."}
                audit(session, "run_finished", row.id, status="failed", **row.error)
                self.suspend_after_failures(session, row)
                session.commit()
                return None

            row.status, row.attempted_at = "running", now
            if not continuation:
                row.attempts += 1
            row.retry_at = None
            audit(session, "run_started", row.id, attempt=row.attempts)
            run_id = row.id
            session.commit()
            return run_id

    def test_receipt_id(self, session: Session, settings: AutomationSettingsRow, now: datetime) -> str | None:
        if not (self.config.daily_public_review_enabled and settings.mode == "semi_autonomous"
                and settings.timezone == PUBLIC_ZONE.key):
            return None
        receipt = published_test_receipt(session, now.astimezone(PUBLIC_ZONE).date())
        if receipt and session.scalar(select(exists().where(
            AutomationEventRow.action == GENERATION_TEST_AUTHORIZED, AutomationEventRow.run_id == receipt.id,
        ))):
            return receipt.id
        return None

    def times(self, session, settings, now):
        return schedule_times(session, settings, now, same_day_only=self.config.daily_public_review_enabled,
                              test_receipt_id=self.test_receipt_id(session, settings, now))

    def expire_drafts(self, now: datetime) -> None:
        with Session(self.engine) as session:
            day = now.astimezone(PUBLIC_ZONE).date()
            candidates = list(session.scalars(select(AutomationRunRow).where(
                AutomationRunRow.dashboard_public.is_(True), AutomationRunRow.day < day,
                AutomationRunRow.status.in_((*OPEN, "awaiting_approval")),
            )))
        if not candidates:
            return
        with publication_lock(self.config), Session(self.engine) as session:
            for previous in candidates:
                row = session.get(AutomationRunRow, previous.id)
                if row.status not in (*OPEN, "awaiting_approval") or row.published_at:
                    continue
                if row.release_started_at:
                    if now - aware(row.release_started_at) < autonomous_release.PROCESSING_WINDOW:
                        continue
                    row.status, row.stage, row.finished_at, row.retry_at = "failed", "verification_pending", now, None
                    row.error = {"code": "youtube_release_uncertain", "message": "The upload window closed. Check the existing YouTube receipt."}
                    audit(session, "daily_receipt_pending", row.id)
                    continue
                video_id = str(autonomous_release.release_video_id(session, UUID(row.id)))
                draft = session.get(YouTubePublicationRow, video_id)
                if draft:
                    draft.status, draft.decision, draft.updated_at = PublicationStatus.FAILED, None, now
                row.status, row.stage, row.finished_at, row.retry_at = "failed", "expired", now, None
                row.error = {"code": "public_slot_expired", "message": "The IST approval and upload window closed."}
                audit(session, "daily_draft_expired", row.id)
            session.commit()

    def tick(self) -> None:
        now = self.clock()
        if self.config.daily_public_review_enabled:
            self.expire_drafts(now)
        with Session(self.engine) as session:
            settings = session.get(AutomationSettingsRow, 1)
            pending = open_run(session) if settings else None
            if not settings:
                return
            if pending and pending.mode == AUTONOMOUS and settings.mode != AUTONOMOUS and not self.blocked(settings):
                reconcile = None
            elif self.blocked(settings, pending):
                if not pending or not (pending.mode == AUTONOMOUS or pending.dashboard_public):
                    return
                reconcile = pending.id
            else:
                reconcile = None
                if pending:
                    if awaiting_oauth(session, pending):
                        return
                    if not settings.enabled and pending.status != "queued" and pending.mode != AUTONOMOUS:
                        return
                    if pending.retry_at and aware(pending.retry_at) > now:
                        return
                elif not settings.enabled or self.times(session, settings, now)[0] is None:
                    return
            if not production_allowed(session):
                return
        if reconcile:
            self.reconcile_paused(UUID(reconcile), now)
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
            if row.stage != stage:
                row.stage = stage
                audit(session, "stage_changed", row.id, stage=stage)
                session.commit()

    def research(self, run_id: UUID) -> None:
        with Session(self.engine) as session:
            if session.get(WorkflowRunRow, str(run_id)):
                return
            channel = read_channel_settings(session)
            row = session.get(AutomationRunRow, str(run_id))
            automatic = row.mode == AUTONOMOUS
            dashboard_public = row.dashboard_public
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
        if dashboard_public:
            runner.create(ResearchMode.LIVE, strategy_id=strategy_id, dashboard_id=run_id)
            return
        self.progress(run_id, "analytics")
        if automatic:
            self.collect_analytics()
        report = performance_report(self.engine, self.config)
        self.progress(run_id, "strategy")
        if strategy_id is None:
            # A newly drafted recommendation remains in the human decision queue.
            with google_client(self.transport) as client:
                try:
                    draft = propose_strategy(self.engine, self.config, client,
                                             strategy_id=uuid5(NAMESPACE_URL, f"autotube:daily-strategy:{run_id}"), report=report)
                    if automatic and report.source == "youtube":
                        intent = "explore" if self.clock().astimezone(ZoneInfo(channel.timezone)).date().toordinal() % 3 == 0 else "revisit"
                        for index, idea in enumerate(draft.recommendations):
                            if idea.intent == intent and idea.confidence >= 0.6 and len(idea.evidence_ids) >= 6:
                                if not draft.decision:
                                    decide_strategy(self.engine, draft.id, index, "Automatically applied using observed retention in comparable cohorts.")
                                strategy_id = draft.id
                                break
                except ResearchProblem as problem:
                    if problem.code != "strategy_no_ideas":
                        raise
        runner.create(ResearchMode.LIVE, strategy_id=strategy_id, dashboard_id=run_id)

    def execute(self, run_id: UUID) -> None:
        started = monotonic()
        cpu_start, _, _ = metrics()
        error = None
        stage = None
        wait = None
        with Session(self.engine) as session:
            row = session.get(AutomationRunRow, str(run_id))
            automatic = row.mode == AUTONOMOUS
            dashboard_public = row.dashboard_public
            correction = row.correction
            safety_passed = bool(row.safety and row.safety.get("passed"))
            video_id = autonomous_release.release_video_id(session, run_id)
            draft = session.get(YouTubePublicationRow, str(video_id)) if dashboard_public else None
            approved = bool(draft and draft.decision and draft.decision.get("approved"))
            test_only = row.generation_test and self.test_production_resume(session, row.id) is not None
        try:
            if not (dashboard_public and safety_passed):
                self.config.video_output_dir.mkdir(parents=True, exist_ok=True)
                try:
                    prune_temporary_artifacts(self.config, self.clock())
                except OSError:
                    logger.warning("Automation scratch-file cleanup could not finish")
                if shutil.disk_usage(self.config.video_output_dir).free < self.config.minimum_free_disk_mib * 1024**2:
                    raise ResearchProblem("disk_space_low", "Free space is below the configured media threshold.")
            if automatic:
                with google_client(self.transport) as client, Session(self.engine) as session:
                    require_public_controls(self.config, session.get(AutomationSettingsRow, 1))
                    autonomous_release.require_release_grant(session, YouTubeOAuth(self.engine, self.config, client))
                self.reconcile_previous(run_id)
            if approved:
                self.reconcile_previous(run_id)
            if dashboard_public and safety_passed:
                result = None
            else:
                self.research(run_id)
                result = dashboard_jobs.advance(
                    self.engine, self.config, self.transport, run_id,
                    lambda name: self.progress(run_id, name), allow_metadata_model=False,
                    **({"autonomous": True} if automatic or dashboard_public else {}),
                    **({"video_id": video_id} if correction else {}),
                )
            if (automatic or dashboard_public) and (result is None or result.status is RunStatus.SUCCEEDED):
                with google_client(self.transport) as client:
                    if not safety_passed or automatic:
                        self.progress(run_id, "publishing_safety_gate")
                        review_release(self.engine, self.config, client, run_id, video_id)
                    if test_only:
                        raise YouTubeProblem("public_short_approval_required", "This generation test stops at approval.")
                    autonomous_release.release(self.engine, self.config, client, run_id, video_id,
                                               self.clock, lambda name: self.progress(run_id, name))
                self.progress(run_id, "published")
            if result is not None and result.status is not RunStatus.SUCCEEDED:
                stage = result.stage
                error = result.errors[-1] if result.errors else issue(
                    "workflow_failed", "The workflow stopped before passing its quality gates.",
                )
                if result.status is not RunStatus.PAUSED:
                    error = error.model_copy(update={"retryable": False})
        except autonomous_release.ReleaseWait as waiting:
            wait = waiting
        except ResearchProblem as problem:
            error = issue(problem.code, str(problem), problem.pause or problem.code == "active_run", problem.retry_after)
        except (VideoProblem, YouTubeProblem) as problem:
            error = issue(problem.code, str(problem), getattr(problem, "temporary", False) or
                          problem.code in {"youtube_busy", "media_tool_timeout", "youtube_reconnect"})
        except Exception as exc:
            logger.error("Automation run %s stopped with %s", run_id, type(exc).__name__)
            error = issue("execution_stopped", "Execution stopped. The worker can retry from its checkpoint.", True)

        now = self.clock()
        cpu, app_rss, child_rss = metrics()
        folder = self.config.video_output_dir / str(video_id)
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
            if error and row.stage == "publishing_safety_gate" and not (row.safety and row.safety.get("passed")):
                if not row.safety:
                    row.safety = {"passed": False, "checks": {}, "issues": [error.code]}
            if wait:
                row.status, row.retry_at, row.stage = "release_wait", wait.until, wait.stage
            elif error and error.code == "public_short_approval_required":
                row.status, row.stage, row.error = "awaiting_approval", "awaiting_public_approval", None
            elif error and dashboard_public and error.code == "youtube_reconnect":
                row.status, row.stage, row.retry_at = "paused", "authorization_required", None
            elif error and error.code in {"publishing_paused", "emergency_stop"}:
                row.status = "paused"
                row.retry_at = None
            elif error and error.retryable and row.attempts < MAX_ATTEMPTS:
                delay = max(60 * 2 ** (row.attempts - 1), error.retry_after or 0)
                retry_at = now + timedelta(seconds=delay)
                if error.code == "daily_request_limit":
                    retry_at = max(retry_at, datetime.combine(now.date() + timedelta(days=1), time.min, UTC))
                row.status, row.retry_at = "retry_wait", retry_at
            else:
                row.status, row.finished_at = ("failed" if error else "succeeded"), now
                if error and automatic and error.code in {"publishing_safety_failed", "daily_public_limit",
                                                          "daily_request_limit", "provider_quota", "cloudflare_quota"}:
                    row.status = "skipped"
                self.suspend_after_failures(session, row)
            audit(session, "attempt_finished", row.id, attempt=row.attempts, status=row.status, stage=row.stage,
                  error=row.error)
            session.commit()
            logger.info("Automation run %s finished attempt %d (%s, %s)", run_id, row.attempts, row.status,
                        row.error["code"] if row.error else row.stage)

    def suspend_after_failures(self, session: Session, row: AutomationRunRow) -> None:
        if row.mode != AUTONOMOUS or row.status not in {"failed", "skipped"}:
            return
        recent = list(session.scalars(select(AutomationRunRow).where(
            AutomationRunRow.mode == AUTONOMOUS, AutomationRunRow.status.in_(("failed", "skipped", "succeeded")),
        ).order_by(AutomationRunRow.created_at.desc()).limit(FAILURE_LIMIT)))
        if len(recent) == FAILURE_LIMIT and all(item.status in {"failed", "skipped"} for item in recent):
            settings = session.get(AutomationSettingsRow, 1)
            settings.enabled = settings.public_enabled = False
            settings.suspended = True
            audit(session, "automatic_suspension", row.id, consecutive_failures=FAILURE_LIMIT)

    def reconcile_paused(self, run_id: UUID, now: datetime) -> None:
        with Session(self.engine) as session:
            row = session.get(AutomationRunRow, str(run_id))
            if row.retry_at and aware(row.retry_at) > now:
                return
            video_id = autonomous_release.release_video_id(session, run_id)
            upload = session.get(YouTubeUploadRow, str(video_id))
            if not upload or not (upload.final_chunk_possible or row.release_started_at):
                return
            if row.published_at or now - aware(row.attempted_at or row.created_at) > autonomous_release.PROCESSING_WINDOW:
                return
            row.retry_at = now + timedelta(minutes=1)
            session.commit()
        try:
            self.reconcile(run_id)
        except (ResearchProblem, YouTubeProblem):
            logger.info("Paused automation run %s is waiting for YouTube reconciliation", run_id)

    def reconcile(self, run_id: UUID, *, studio_synthetic_video: str | None = None) -> None:
        with Session(self.engine) as session:
            video_id = autonomous_release.release_video_id(session, run_id)
        with google_client(self.transport) as client:
            autonomous_release.reconcile(self.engine, self.config, client, run_id, video_id, self.clock,
                                         studio_synthetic_video=studio_synthetic_video)

    def reconcile_previous(self, current: UUID) -> None:
        with Session(self.engine) as session:
            previous = session.scalars(select(AutomationRunRow).where(
                AutomationRunRow.id != str(current),
                or_(AutomationRunRow.mode == AUTONOMOUS, AutomationRunRow.dashboard_public.is_(True)),
                AutomationRunRow.status.in_(("failed", "skipped", "test_verification")),
                AutomationRunRow.published_at.is_(None),
            ).order_by(AutomationRunRow.created_at.desc()))
            pending = []
            for row in previous:
                video_id = autonomous_release.release_video_id(session, UUID(row.id))
                upload = session.get(YouTubeUploadRow, str(video_id))
                if row.release_started_at or (upload and upload.final_chunk_possible and not upload.youtube_video_id):
                    pending.append(UUID(row.id))
        for old_run in pending:
            self.reconcile(old_run)
            with Session(self.engine) as session:
                row = session.get(AutomationRunRow, str(old_run))
                video_id = autonomous_release.release_video_id(session, old_run)
                upload = session.get(YouTubeUploadRow, str(video_id))
                if (row.release_started_at and not row.published_at) or (
                    upload and upload.final_chunk_possible and not upload.youtube_video_id
                ):
                    raise YouTubeProblem("youtube_release_uncertain", "Reconcile the previous EpochByte upload or release first.")

    def collect_analytics(self) -> None:
        with Session(self.engine) as session:
            videos = list(session.scalars(select(YouTubeUploadRow.video_id).where(
                YouTubeUploadRow.channel_id == EPOCHBYTE, YouTubeUploadRow.actual_visibility == "public",
                YouTubeUploadRow.youtube_video_id.is_not(None),
            ).order_by(YouTubeUploadRow.actual_publish_at.desc()).limit(12)))
        if not videos:
            return
        with google_client(self.transport) as client:
            collector = YouTubeAnalytics(YouTubeOAuth(self.engine, self.config, client))
            for video in videos:
                try:
                    snapshot = collector.collect(UUID(video))
                    if snapshot.reason in {"analytics_scope_required", "analytics_quota", "youtube_reconnect"}:
                        break
                except YouTubeProblem:
                    break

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
        due, generation_time = self.times(session, settings, now)
        next_time = generation_time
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
        rows = list(session.execute(select(AutomationRunRow, WorkflowRunRow.id, WorkflowRunRow.stage)
                    .outerjoin(WorkflowRunRow, WorkflowRunRow.id == AutomationRunRow.id)
                    .order_by(AutomationRunRow.created_at.desc()).limit(30)))
        productions = [str(autonomous_release.release_video_id(session, UUID(row.id))) for row, _, _ in rows]
        video_states = {key: (status, stage) for key, status, stage in session.execute(
            select(VideoProductionRow.id, VideoProductionRow.status, VideoProductionRow.stage)
            .where(VideoProductionRow.id.in_(productions))
        )}
        history = []
        uploads = {upload.video_id: upload for upload in session.scalars(
            select(YouTubeUploadRow).where(YouTubeUploadRow.video_id.in_(productions))
        )}
        for (row, research_id, research_stage), video_id in zip(rows, productions):
            stage = row.stage
            video_state = video_states.get(video_id)
            if row.status == "running":
                if stage == "research" and research_stage:
                    stage = research_stage
                if stage == "production" and video_state:
                    stage = video_state[1]
            status = "paused" if row.status in OPEN and self.blocked(settings, row) else row.status
            generation = "generated" if video_state and video_state[0] == RunStatus.SUCCEEDED else (
                status if status != "running" else stage
            )
            publishing = "published" if row.published_at else (
                "awaiting_approval" if row.stage == "approval_queue" else (
                    row.stage if status in {"running", "release_wait"} and generation == "generated" else status
                )
            )
            if row.dashboard_public:
                publishing = "published" if row.published_at else {
                    "approved": "approved", "awaiting_public_approval": "awaiting_approval",
                    "uploading_publicly": "uploading", "verifying_public_release": "uploading",
                }.get(row.stage, status) if status not in {"failed", "rejected", "paused"} else status
            history.append({
                "id": row.id, "day": row.day, "timezone": row.timezone, "trigger": row.trigger,
                "mode": row.mode, "status": status, "generation_status": generation,
                "publishing_status": publishing, "stage": stage, "attempts": row.attempts, "error": row.error, "resources": row.resources,
                "scheduled_for": aware(row.scheduled_for),
                "attempted_at": aware(row.attempted_at) if row.attempted_at else None,
                "finished_at": aware(row.finished_at) if row.finished_at else None,
                "retry_at": aware(row.retry_at) if row.retry_at else None,
                "eligible_recovery": allowed and not running and (
                    (row.id == pending.id and self.eligible(row, now) and not self.blocked(settings))
                    if pending else self.can_requeue_test_research(session, settings, row, now)
                ),
                "research_id": research_id, "safety": row.safety, "video_id": video_id if video_state else None,
                "dashboard_public": row.dashboard_public,
                "disclosure_readback_missing": video_id in uploads
                and (uploads[video_id].last_error or "").endswith("_readback_missing"),
                "youtube_video_id": row.youtube_video_id,
                "youtube_url": f"https://www.youtube.com/shorts/{row.youtube_video_id}" if row.published_at and row.youtube_video_id else None,
                "published_at": aware(row.published_at) if row.published_at else None,
                "reconciliation_available": (row.mode == AUTONOMOUS or row.dashboard_public and video_id in uploads)
                and row.status in {"failed", "skipped", "paused", "test_verification"}
                and not row.published_at,
            })
        zone = ZoneInfo(settings.timezone)
        current = daily_slot(session, zone, now, same_day_only=self.config.daily_public_review_enabled)
        events = session.scalars(select(AutomationEventRow).order_by(AutomationEventRow.id.desc()).limit(50))
        return {
            "enabled": settings.enabled, "local_time": settings.local_time, "timezone": settings.timezone,
            "mode": settings.mode, "publish_time": settings.publish_time, "public_enabled": settings.public_enabled,
            "authorized": bool(settings.authorized_at), "emergency_stop": settings.emergency_stop,
            "suspended": settings.suspended, "daily_public_limit": 1, "estimated_paid_cost_inr": 0,
            "daily_public_used": public_count(session, now, PUBLIC_ZONE),
            "daily_public_review_enabled": self.config.daily_public_review_enabled,
            "next_generation": (due or generation_time) if settings.enabled and allowed and not self.blocked(settings) else None,
            "pending_approvals": session.scalar(select(func.count()).select_from(AutomationRunRow).where(
                AutomationRunRow.dashboard_public.is_(True), AutomationRunRow.status == "awaiting_approval",
                AutomationRunRow.day == now.astimezone(PUBLIC_ZONE).date(),
            )),
            "next_execution": (next_time if pending else due or next_time)
            if settings.enabled and allowed and not self.blocked(settings, pending)
            and (settings.mode != AUTONOMOUS or settings.public_enabled) else None,
            "generation_paused": not allowed or self.blocked(settings),
            "active": running, "max_attempts": MAX_ATTEMPTS, "history": history,
            "last_execution": next((row for row in history if row["attempts"]), None),
            "today": next((row for row in history if current and row["id"] == current.id), None),
            "audit": [{"action": row.action, "run_id": row.run_id, "details": row.details,
                       "created_at": aware(row.created_at)} for row in events],
        }
