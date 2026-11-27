from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Guidance = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
VisualStyle = Literal["editorial 3D", "macro still life", "silhouette composition"]


class EditorialDirection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: Label
    topic_family: Label
    hook: Guidance
    duration_seconds: int = Field(ge=1, le=180, strict=True)
    pacing: Guidance
    visual_style: VisualStyle


class ApprovedStrategy(EditorialDirection):
    strategy_id: UUID
    recommendation_index: int


class AnalyticsSnapshot(BaseModel):
    id: UUID
    video_id: UUID
    collected_at: AwareDatetime
    status: Literal["available", "partial", "delayed", "unavailable"]
    reason: str | None = None
    retry_at: AwareDatetime | None = None
    start_date: date | None = None
    end_date: date | None = None
    visibility: Literal["public", "unlisted", "private"] | None = None
    first_week: bool = False
    metrics: dict[str, int | float] = Field(default_factory=dict)
    missing_metrics: list[str] = Field(default_factory=list)


class VideoPerformance(BaseModel):
    snapshot: AnalyticsSnapshot
    topic: str | None = None
    topic_family: str | None = None
    hook_style: str | None = None
    duration_seconds: float | None = None
    visual_style: str | None = None
    narration_pacing: str | None = None
    title_style: str | None = None
    description_style: str | None = None
    publishing_window: str | None = None
    eligible: bool
    limitations: list[str]


class PerformanceComparison(BaseModel):
    dimension: Literal[
        "topic_family", "hook_style", "duration", "visual_style", "narration_pacing", "title_style",
        "description_style", "publishing_window",
    ]
    metric: str
    groups: dict[str, list[UUID]]
    higher_group: str | None = None
    lower_group: str | None = None
    status: Literal["insufficient", "overlapping", "observed"]
    reason: str | None = None


class PerformanceReport(BaseModel):
    source: Literal["youtube", "synthetic"] = "youtube"
    videos: list[VideoPerformance]
    reason: str | None = None
    comparisons: list[PerformanceComparison]


class StrategyIdeas(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directions: list[EditorialDirection] = Field(min_length=2, max_length=4)


class Recommendation(EditorialDirection):
    intent: Literal["explore", "revisit"]
    rationale: Guidance
    confidence: float = Field(ge=0, le=1)
    evidence_ids: list[UUID] = Field(default_factory=list)
    observations: list[PerformanceComparison] = Field(default_factory=list)


class StrategyDecision(BaseModel):
    recommendation_index: int | None = None
    decided_at: AwareDatetime
    note: Guidance


class StrategyView(BaseModel):
    id: UUID
    created_at: AwareDatetime
    provider: Literal["groq", "gemini", "local"]
    reason: str | None = None
    recommendations: list[Recommendation]
    evidence: dict[UUID, AnalyticsSnapshot]
    decision: StrategyDecision | None = None
