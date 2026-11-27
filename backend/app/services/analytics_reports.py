from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.agents.analytics import analyze, assess_video
from app.agents.research import normalized
from app.core.config import AppConfig
from app.models.database import AutomationSettingsRow, VideoProductionRow, YouTubeConnectionRow, YouTubePublicationRow, YouTubeUploadRow
from app.schemas.strategy import PerformanceReport
from app.schemas.video import VideoInput
from app.services.video_runs import VideoRunner
from app.services.youtube_analytics import latest_snapshot
from app.tools.video_tools import VideoProblem


def hook_style(text: str) -> str:
    if not text.rstrip().endswith("?"):
        return "statement or invitation"
    start = normalized(text).split()
    if start and start[0] in {"how", "why", "what", "where", "when", "which", "who"}:
        return "open question"
    return "closed question"


def performance_report(engine: Engine, config: AppConfig, video_id: UUID | None = None) -> PerformanceReport:
    runner = VideoRunner(engine, config)
    videos = []
    with Session(engine) as session:
        schedule = session.get(AutomationSettingsRow, 1)
        zone = ZoneInfo(schedule.timezone if schedule else "Asia/Kolkata")
        connection = session.get(YouTubeConnectionRow, 1)
        if not connection or not connection.encrypted_tokens:
            return analyze(videos, reason="youtube_reconnect")
        if config.youtube_channel_id and config.youtube_channel_id != connection.channel_id:
            return analyze(videos, reason="youtube_channel_mismatch")
        query = (
            select(VideoProductionRow, YouTubeUploadRow)
            .join(YouTubeUploadRow, YouTubeUploadRow.video_id == VideoProductionRow.id)
            .where(YouTubeUploadRow.channel_id == connection.channel_id, YouTubeUploadRow.youtube_video_id.is_not(None))
        )
        if video_id is not None:
            query = query.where(VideoProductionRow.id == str(video_id))
        rows = session.execute(query.order_by(VideoProductionRow.created_at.desc(), VideoProductionRow.id).limit(100)).all()
        for row, receipt in rows:
            snapshot = latest_snapshot(session, connection.channel_id, UUID(row.id))
            if snapshot is None:
                continue
            inputs = VideoInput.model_validate(row.input_data)
            duration, style = None, None
            try:
                video = runner.load(UUID(row.id), require_artifact=False)
            except VideoProblem:
                pass
            else:
                if video.quality and video.quality.duration_seconds > 0:
                    duration = video.quality.duration_seconds
                providers = {asset.credit.provider for asset in video.media}
                if providers == {"cloudflare"}:
                    style = video.inputs.strategy.visual_style if video.inputs.strategy else "editorial 3D"
                elif providers:
                    style = "AutoTube illustration" if providers == {"original"} else " / ".join(sorted(providers))
                inputs = video.inputs
            pacing = None
            if duration and inputs.settings.language.casefold() == "english":
                words = sum(len(segment.narration.split()) for segment in inputs.script.draft.segments().values())
                pacing = "up to 135 words per minute" if words * 60 / duration <= 135 else "over 135 words per minute"
            publication = session.get(YouTubePublicationRow, row.id)
            title = publication.metadata_draft.get("title") if publication else None
            description = publication.metadata_draft.get("description") if publication else None
            window = None
            if receipt.actual_publish_at and receipt.actual_visibility == "public":
                hour = datetime.fromisoformat(receipt.actual_publish_at).astimezone(zone).hour
                start = hour - hour % 4
                window = f"{start:02}:00–{(start + 4) % 24:02}:00 {zone.key}"
            videos.append(assess_video(
                snapshot, topic=inputs.title,
                topic_family=inputs.strategy.topic_family if inputs.strategy else None,
                hook_style=hook_style(inputs.script.draft.hook.narration), duration_seconds=duration, visual_style=style,
                narration_pacing=pacing,
                title_style=("question title" if title.rstrip().endswith("?") else "statement title") if title else None,
                description_style=("up to 120 characters" if len(description) <= 120 else "over 120 characters") if description else None,
                publishing_window=window,
            ))
    reason = None if videos else ("snapshot_missing" if rows else "no_verified_uploads")
    return analyze(videos, reason=reason)
