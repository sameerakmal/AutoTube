from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.graph.state import ApiUsage, RunStatus, WorkflowError, WorkflowStage
from app.schemas.video import MediaAsset, MusicInput, Narration, VideoInput, VideoQuality


class VideoState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    inputs: VideoInput
    status: RunStatus = RunStatus.QUEUED
    stage: WorkflowStage = WorkflowStage.SELECT_MEDIA
    created_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    media: list[MediaAsset] = Field(default_factory=list)
    music: MusicInput | None = None
    narration: Narration | None = None
    measurements_seconds: list[float] = Field(default_factory=list)
    captions_srt: Path | None = None
    captions_ass: Path | None = None
    candidate: Path | None = None
    video_path: Path | None = None
    licenses_path: Path | None = None
    quality: VideoQuality | None = None
    timings_seconds: dict[str, float] = Field(default_factory=dict)
    external_requests: int = 0
    api_usage: dict[str, ApiUsage] = Field(default_factory=dict)
    retries: dict[WorkflowStage, int] = Field(default_factory=dict)
    errors: list[WorkflowError] = Field(default_factory=list)
    next_stage: WorkflowStage | None = None
    retime_target_seconds: float | None = None
    edge_selected: bool = False
