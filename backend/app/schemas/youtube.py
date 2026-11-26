import re
import unicodedata
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.schemas.settings import Visibility

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]
ChannelId = Annotated[str, Field(pattern=r"^UC[A-Za-z0-9_-]{22}$")]
CategoryId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,2}$")]
Hashtags = Annotated[list[str], Field(max_length=8)]


class PublicationStatus(StrEnum):
    AWAITING_APPROVAL = "awaiting_approval"
    SUPERSEDED = "superseded"
    APPROVED = "approved"
    REJECTED = "rejected"
    QUEUED = "queued"
    UPLOADING = "uploading"
    PAUSED = "paused"
    NEEDS_RECONCILIATION = "needs_reconciliation"
    FAILED = "failed"
    UPLOADED = "uploaded"
    SCHEDULED = "scheduled"


def validate_text(text: str, *, multiline: bool) -> str:
    allowed = {"\n", "\t"} if multiline else set()
    if any(char in "<>" or (unicodedata.category(char).startswith("C") and char not in allowed) for char in text):
        raise ValueError("Remove angle brackets and control characters")
    return text


class MetadataCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    description: Description
    hashtags: Hashtags

    @field_validator("title")
    @classmethod
    def title_characters(cls, value: str) -> str:
        return validate_text(value, multiline=False)

    @field_validator("description")
    @classmethod
    def description_characters(cls, value: str) -> str:
        return validate_text(value, multiline=True)

    @field_validator("hashtags")
    @classmethod
    def valid_hashtags(cls, value: list[str]) -> list[str]:
        tags = []
        for raw in value:
            tag = raw.strip().removeprefix("#")
            if not re.fullmatch(r"\w{1,32}", tag) or not any(char.isalnum() for char in tag):
                raise ValueError("Hashtags must use up to 32 letters, numbers, or underscores")
            if tag.casefold() not in {existing.casefold() for existing in tags}:
                tags.append(tag)
        return tags


class YouTubeMetadata(MetadataCopy):
    contains_synthetic_media: bool | None = Field(default=None, strict=True)
    made_for_kids: bool | None = Field(default=None, strict=True)
    category_id: CategoryId = "27"
    visibility: Visibility = Visibility.PRIVATE
    publish_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def schedule_requires_private(self) -> Self:
        if self.publish_at and self.visibility is not Visibility.PRIVATE:
            raise ValueError("YouTube scheduling requires private visibility")
        return self


class MetadataEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1, strict=True)
    title: Title | None = None
    description: Description | None = None
    hashtags: Hashtags | None = None
    contains_synthetic_media: bool | None = Field(default=None, strict=True)
    made_for_kids: bool | None = Field(default=None, strict=True)
    category_id: CategoryId | None = None
    visibility: Visibility | None = None
    publish_at: AwareDatetime | None = None


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1, strict=True)


class ReviewDecision(ReviewRequest):
    approved: bool = Field(strict=True)


class PublishRequest(ReviewRequest):
    channel_id: ChannelId
    confirm_upload: Literal[True]
    certify_community_guidelines: Literal[True]
    confirm_public: bool = Field(default=False, strict=True)

    @field_validator("confirm_upload", "certify_community_guidelines", mode="before")
    @classmethod
    def explicit_confirmation(cls, value: object) -> object:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class UploadSummary(BaseModel):
    channel_id: str
    acknowledged_bytes: int
    total_bytes: int
    youtube_video_id: str | None
    actual_visibility: str | None
    actual_publish_at: str | None
    last_error: str | None


class UploadEvent(BaseModel):
    event: str
    details: dict[str, str | int | bool | None]
    created_at: AwareDatetime


class PublicationView(BaseModel):
    video_id: str
    status: PublicationStatus
    revision: int
    metadata: YouTubeMetadata
    metadata_source: str
    description_preview: str
    references: list[str]
    credits: list[str]
    disclosure: str
    upload: UploadSummary | None = None
    history: list[UploadEvent] = Field(default_factory=list)
