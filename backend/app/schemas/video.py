from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from app.schemas.research import ResearchMode, ScriptVersion, SourceDocument
from app.schemas.settings import ChannelSettings
from app.schemas.strategy import ApprovedStrategy


class MediaCredit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=50)
    asset_id: str = Field(min_length=1, max_length=100)
    title: str | None = Field(default=None, max_length=300)
    creator: str = Field(min_length=1, max_length=200)
    source_url: HttpUrl | None = None
    creator_url: HttpUrl | None = None
    license_name: str = Field(min_length=1, max_length=200)
    license_url: HttpUrl | None = None
    license_evidence_url: HttpUrl | None = None
    media_url: HttpUrl | None = None
    discovery_url: HttpUrl | None = None
    commercial_use: bool | None = None
    retrieved_at: AwareDatetime | None = None
    modifications: str = ""


class MediaAsset(BaseModel):
    segment_id: str
    path: Path
    kind: str = Field(pattern="^(still|video)$")
    query: str
    credit: MediaCredit
    additional_credits: list[MediaCredit] = Field(default_factory=list)
    start_fraction: float = Field(default=0, ge=0, lt=1)
    motion: Literal["push_in", "pull_back", "pan_left", "pan_right", "tilt_up"] | None = None
    transition: Literal["cut", "fade"] = "fade"


class MusicInput(BaseModel):
    path: Path
    credit: MediaCredit


class Cue(BaseModel):
    segment_id: str
    text: str
    start_sample: int = Field(ge=0)
    end_sample: int = Field(gt=0)


class Narration(BaseModel):
    path: Path
    engine: str
    voice: str
    speed: float
    tempo: float = 1.0
    sample_rate: int = Field(gt=0)
    total_samples: int = Field(gt=0)
    cues: list[Cue] = Field(min_length=1)

    @property
    def seconds(self) -> float:
        return self.total_samples / self.sample_rate


class ReviewedAudio(BaseModel):
    narration: Narration
    captions_srt: Path
    captions_ass: Path


class VideoInput(BaseModel):
    research_id: UUID
    mode: ResearchMode
    title: str
    settings: ChannelSettings
    script: ScriptVersion
    sources: list[SourceDocument]
    strategy: ApprovedStrategy | None = None
    music: MusicInput | None = None
    original_music: bool = False
    use_live_media: bool = False
    autonomous: bool = False
    allow_pixabay: bool = False
    allow_edge: bool = False
    reviewed_audio: ReviewedAudio | None = None


class VideoQuality(BaseModel):
    width: int = 0
    height: int = 0
    fps: float = 0
    duration_seconds: float = 0
    video_codec: str = ""
    audio_codec: str = ""
    audio_peak_dbfs: float | None = None
    audio_rms_dbfs: float | None = None
    longest_silence_seconds: float | None = None
    longest_black_seconds: float | None = None
    max_caption_delta_ms: float | None = None
    max_cue_onset_delay_ms: float | None = None
    caption_count: int = 0
    decoded: bool = False
    issues: list[str] = Field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.issues
