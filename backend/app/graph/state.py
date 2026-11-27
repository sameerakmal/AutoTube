from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.schemas.research import Evidence, RankedTopic, ResearchMode, ScriptVersion, SourceDocument
from app.schemas.settings import ChannelSettings
from app.schemas.strategy import ApprovedStrategy


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkflowStage(StrEnum):
    LOAD_CONTEXT = "load_context"
    RESEARCH_TOPICS = "research_topics"
    SELECT_TOPIC = "select_topic"
    COLLECT_EVIDENCE = "collect_evidence"
    GENERATE_SCRIPT = "generate_script"
    EVALUATE_SCRIPT = "evaluate_script"
    SELECT_MEDIA = "select_media"
    GENERATE_NARRATION = "generate_narration"
    GENERATE_SUBTITLES = "generate_subtitles"
    RENDER_VIDEO = "render_video"
    CHECK_QUALITY = "check_quality"
    PREPARE_METADATA = "prepare_metadata"
    APPROVAL = "approval"
    UPLOAD = "upload"
    PERSIST_RESULTS = "persist_results"


class WorkflowError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: WorkflowStage
    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    retryable: bool
    retry_after: float | None = Field(default=None, ge=0)


class ApiUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: int = Field(default=0, ge=0, strict=True)
    input_tokens: int = Field(default=0, ge=0, strict=True)
    output_tokens: int = Field(default=0, ge=0, strict=True)


class WorkflowState(BaseModel):
    """Shared run context. Modules add their structured outputs as they are implemented."""

    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    channel_config: ChannelSettings
    status: RunStatus = RunStatus.QUEUED
    stage: WorkflowStage = WorkflowStage.LOAD_CONTEXT
    retries: dict[WorkflowStage, Annotated[int, Field(ge=0, strict=True)]] = Field(default_factory=dict)
    errors: list[WorkflowError] = Field(default_factory=list)
    api_usage: dict[str, ApiUsage] = Field(default_factory=dict)
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: AwareDatetime | None = None
    research_mode: ResearchMode = ResearchMode.OFFLINE
    strategy: ApprovedStrategy | None = None
    manual_topic: str | None = Field(default=None, max_length=160)
    recent_topics: list[str] = Field(default_factory=list)
    sources: list[SourceDocument] = Field(default_factory=list)
    topic_candidates: list[RankedTopic] = Field(default_factory=list)
    selected_topic: RankedTopic | None = None
    topic_attempts: list[str] = Field(default_factory=list)
    evergreen_checked: bool = False
    evidence_strategy: Literal["primary", "expand", "alternative"] = "primary"
    alternative_source_ids: list[str] = Field(default_factory=list)
    topic_script_start: int = 0
    evidence: list[Evidence] = Field(default_factory=list)
    script_versions: list[ScriptVersion] = Field(default_factory=list)
    research_notes: list[str] = Field(default_factory=list)
