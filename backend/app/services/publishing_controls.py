"""Shared controls for YouTube mutations from the scheduler and operator APIs."""

from contextlib import contextmanager
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.execution import workspace_lock
from app.models.database import (
    AutomationEventRow, AutomationRunRow, AutomationSettingsRow, VideoProductionRow, YouTubePublicationRow, YouTubeUploadRow,
)
from app.tools.youtube import YouTubeProblem

EPOCHBYTE = "UCYLdAOSTXvjj22zrpT6sWxA"
AUTONOMOUS = "fully_autonomous"
PUBLIC_TEST = "public_test"
PUBLIC_ZONE = ZoneInfo("Asia/Kolkata")
TEST_PRODUCTION_RESUME = "test_production_resume_authorized"


def active_test_production(session: Session, video_id: str, now: datetime) -> dict | None:
    """Return the temporary allowance only for the authorized, currently executing video."""
    run = session.execute(select(AutomationRunRow, AutomationEventRow.details).join(
        VideoProductionRow, VideoProductionRow.research_run_id == AutomationRunRow.id,
    ).join(
        AutomationEventRow, AutomationEventRow.run_id == AutomationRunRow.id,
    ).where(
        VideoProductionRow.id == video_id, AutomationRunRow.generation_test.is_(True),
        AutomationRunRow.day == now.astimezone(PUBLIC_ZONE).date(), AutomationRunRow.status == "running",
        AutomationEventRow.action == TEST_PRODUCTION_RESUME,
    ).order_by(AutomationEventRow.id.desc()).limit(1)).one_or_none()
    if run:
        owner, details = run
        if details["video_id"] == video_id and details["attempt"] == owner.attempts:
            return details
    return None


def test_production_budget(session: Session, video_id: str, now: datetime) -> int | None:
    details = active_test_production(session, video_id, now)
    return details["request_limit"] if details else None


def audit(session: Session, action: str, run_id: str | None = None, **details) -> None:
    session.add(AutomationEventRow(action=action, run_id=run_id, details=details))


def autonomous_run(session: Session, video_id: str) -> AutomationRunRow | None:
    return session.scalar(select(AutomationRunRow).join(
        VideoProductionRow, VideoProductionRow.research_run_id == AutomationRunRow.id,
    ).where(VideoProductionRow.id == video_id, or_(
        AutomationRunRow.mode == AUTONOMOUS, AutomationRunRow.dashboard_public.is_(True),
    )))


def controls_path(config):
    return config.youtube_checkpoint_path.with_suffix(".mutations")


def require_public_controls(config, settings: AutomationSettingsRow, *, activating: bool = False,
                            one_off: bool = False, dashboard_public: bool = False) -> None:
    if settings.emergency_stop or settings.suspended:
        raise YouTubeProblem("publishing_paused", "Publishing is paused by emergency stop or automatic suspension.")
    if dashboard_public:
        if not config.daily_public_review_enabled or not settings.enabled or settings.mode != "semi_autonomous":
            raise YouTubeProblem("publishing_paused", "Daily dashboard publishing is paused.")
    elif config.daily_public_review_enabled:
        raise YouTubeProblem("publishing_paused", "Daily public publishing requires dashboard approval.")
    elif not one_off and (settings.mode != AUTONOMOUS or not (
        activating or settings.public_enabled and settings.authorized_at
    )):
        raise YouTubeProblem("publishing_paused", "Autonomous public publishing is disabled.")
    if config.youtube_channel_id != EPOCHBYTE:
        raise YouTubeProblem("youtube_channel_mismatch", "Configure the EpochByte channel ID for autonomous publishing.")
    if not (config.youtube_uploads_enabled and config.youtube_nonprivate_enabled):
        raise YouTubeProblem("youtube_uploads_disabled", "Both YouTube publishing switches must be enabled.")


@contextmanager
def authorize_mutation(engine, config, video_id: str, *, autonomous_id: str | None = None):
    # The same lock serializes a media write with changes to the controls. Commit
    # the emergency stop independently so it takes effect even during an HTTP request.
    with workspace_lock(controls_path(config)), Session(engine) as session:
        settings = session.get(AutomationSettingsRow, 1)
        if settings and settings.emergency_stop:
            raise YouTubeProblem("emergency_stop", "Emergency stop is active.", 409, temporary=True)
        owner = autonomous_run(session, video_id)
        if owner and owner.id != autonomous_id:
            raise YouTubeProblem("autonomous_upload_owned", "Use Automation to recover this upload.")
        if autonomous_id:
            if not owner or not owner.safety or owner.safety.get("passed") is not True:
                raise YouTubeProblem("safety_gate_required", "The autonomous release has no passing safety result.")
            require_public_controls(config, settings, one_off=owner.trigger == PUBLIC_TEST,
                                    dashboard_public=owner.dashboard_public)
            if owner.trigger == "scheduled" and not settings.enabled:
                raise YouTubeProblem("publishing_paused", "Daily automation is paused.")
        yield


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or UTC)


def public_count(session: Session, now: datetime, zone: ZoneInfo, *,
                 exclude: str | None = None, exclude_upload: str | None = None) -> int:
    day = now.astimezone(zone).date()
    runs = session.scalars(select(AutomationRunRow).where(AutomationRunRow.release_started_at.is_not(None)))
    count = sum(
        row.id != exclude and (row.published_at is None or aware(row.published_at).astimezone(zone).date() == day)
        for row in runs
    )
    legacy = session.execute(select(YouTubeUploadRow, YouTubePublicationRow).join(
        YouTubePublicationRow, YouTubePublicationRow.video_id == YouTubeUploadRow.video_id,
    ).where(YouTubeUploadRow.channel_id == EPOCHBYTE, YouTubeUploadRow.confirm_public.is_(True)))
    for upload, publication in legacy:
        direct_marker = "autotube-" + upload.video_id.replace("-", "")
        if upload.video_id == exclude_upload or upload.marker == direct_marker:
            continue
        if upload.final_chunk_possible and not upload.youtube_video_id:
            count += 1
        elif upload.actual_publish_at or upload.actual_visibility == "public":
            stamp = datetime.fromisoformat(upload.actual_publish_at) if upload.actual_publish_at else publication.updated_at
            count += aware(stamp).astimezone(zone).date() == day
    return count

