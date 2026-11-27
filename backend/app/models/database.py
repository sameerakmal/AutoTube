from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, false, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ChannelConfigRow(Base):
    __tablename__ = "channel_config"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_channel_config_singleton"),
        CheckConstraint("version >= 1", name="ck_channel_config_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(server_default="1")


class WorkflowRunRow(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (Index("ix_workflow_runs_status_created_at", "status", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    stage: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    research_mode: Mapped[str | None] = mapped_column(String(16))
    research_input: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    strategy: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    manual_topic: Mapped[str | None] = mapped_column(String(160))
    dashboard_managed: Mapped[bool] = mapped_column(server_default=false())
    dashboard_error: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    selected_topic: Mapped[str | None] = mapped_column(String(400))
    research_error: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    model_requests: Mapped[int] = mapped_column(server_default="0")


class ModelUsageRow(Base):
    __tablename__ = "daily_model_usage"
    __table_args__ = (CheckConstraint("requests >= 1", name="ck_daily_model_usage_requests"),)

    day: Mapped[date] = mapped_column(primary_key=True)
    requests: Mapped[int]


class LLMUsageRow(Base):
    __tablename__ = "llm_usage"

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    model: Mapped[str] = mapped_column(String(80), primary_key=True)
    requests: Mapped[int]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]


class VideoProductionRow(Base):
    __tablename__ = "video_productions"
    __table_args__ = (Index("ix_video_productions_research_run_id", "research_run_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    research_run_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"))
    status: Mapped[str] = mapped_column(String(32))
    stage: Mapped[str] = mapped_column(String(32))
    input_data: Mapped[dict[str, Any]] = mapped_column(JSON)
    video_path: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    model_requests: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class YouTubeConnectionRow(Base):
    __tablename__ = "youtube_connection"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    channel_id: Mapped[str] = mapped_column(String(64))
    uploads_playlist_id: Mapped[str] = mapped_column(String(64))
    encrypted_tokens: Mapped[str | None] = mapped_column(Text)


class YouTubeOAuthStateRow(Base):
    __tablename__ = "youtube_oauth_states"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    browser_digest: Mapped[str] = mapped_column(String(64))
    encrypted_verifier: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class YouTubePublicationRow(Base):
    __tablename__ = "youtube_publications"

    video_id: Mapped[str] = mapped_column(ForeignKey("video_productions.id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    review_round: Mapped[int]
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int]
    metadata_draft: Mapped[dict[str, Any]] = mapped_column(JSON)
    metadata_source: Mapped[str] = mapped_column(String(16))
    credits: Mapped[list[str]] = mapped_column(JSON)
    references: Mapped[list[str]] = mapped_column(JSON)
    disclosure: Mapped[str] = mapped_column(Text)
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class YouTubeUploadRow(Base):
    __tablename__ = "youtube_uploads"
    __table_args__ = (
        UniqueConstraint("channel_id", "artifact_sha256", name="uq_youtube_upload_channel_artifact"),
    )

    video_id: Mapped[str] = mapped_column(ForeignKey("youtube_publications.video_id"), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64))
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    marker: Mapped[str] = mapped_column(String(70), unique=True)
    encrypted_session: Mapped[str | None] = mapped_column(Text)
    acknowledged_bytes: Mapped[int] = mapped_column(server_default="0")
    final_chunk_possible: Mapped[bool] = mapped_column(server_default=false())
    confirm_public: Mapped[bool] = mapped_column(server_default=false())
    youtube_video_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    actual_visibility: Mapped[str | None] = mapped_column(String(16))
    actual_publish_at: Mapped[str | None] = mapped_column(String(48))
    last_error: Mapped[str | None] = mapped_column(String(64))


class YouTubeUploadEventRow(Base):
    __tablename__ = "youtube_upload_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("youtube_uploads.video_id"), index=True)
    event: Mapped[str] = mapped_column(String(48))
    details: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AnalyticsSnapshotRow(Base):
    __tablename__ = "youtube_analytics_snapshots"
    __table_args__ = (Index("ix_analytics_channel_video_collected", "channel_id", "video_id", "collected_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64))
    video_id: Mapped[str] = mapped_column(ForeignKey("youtube_uploads.video_id"))
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(JSON)


class AnalyticsCooldownRow(Base):
    __tablename__ = "youtube_analytics_cooldowns"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StrategyRunRow(Base):
    __tablename__ = "strategy_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    channel_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    provider: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64))
    recommendations: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))


class DashboardRevisionRequestRow(Base):
    __tablename__ = "dashboard_revision_requests"

    video_id: Mapped[str] = mapped_column(ForeignKey("youtube_publications.video_id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    note: Mapped[str] = mapped_column(String(400))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AutomationSettingsRow(Base):
    __tablename__ = "automation_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_automation_settings_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    enabled: Mapped[bool] = mapped_column(server_default=false())
    local_time: Mapped[str] = mapped_column(String(5), server_default="17:00")
    timezone: Mapped[str] = mapped_column(String(64), server_default="Asia/Kolkata")
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    mode: Mapped[str] = mapped_column(String(24), server_default="manual")
    publish_time: Mapped[str | None] = mapped_column(String(5))
    public_enabled: Mapped[bool] = mapped_column(server_default=false())
    emergency_stop: Mapped[bool] = mapped_column(server_default=false())
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended: Mapped[bool] = mapped_column(server_default=false())


class AutomationRunRow(Base):
    __tablename__ = "automation_runs"
    __table_args__ = (UniqueConstraint("day", "generation_test", name="uq_automation_runs_day_generation_test"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # Also the research run ID.
    day: Mapped[date]
    generation_test: Mapped[bool] = mapped_column(server_default=false())
    timezone: Mapped[str] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(16))
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(server_default="0")
    status: Mapped[str] = mapped_column(String(24))
    stage: Mapped[str] = mapped_column(String(32))
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    resources: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))

    mode: Mapped[str] = mapped_column(String(24), server_default="semi_autonomous")
    dashboard_public: Mapped[bool] = mapped_column(server_default=false())
    correction: Mapped[int] = mapped_column(server_default="0")
    safety: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    release_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    youtube_video_id: Mapped[str | None] = mapped_column(String(11))


class AutomationEventRow(Base):
    __tablename__ = "automation_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("automation_runs.id"))
    action: Mapped[str] = mapped_column(String(40))
    details: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
