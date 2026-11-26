from enum import StrEnum
from typing import Annotated, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator, model_validator

SettingText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
LocalTime = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]


class Visibility(StrEnum):
    PRIVATE = "private"
    UNLISTED = "unlisted"
    PUBLIC = "public"


class ApprovalMode(StrEnum):
    MANUAL = "manual"
    AUTOMATIC = "automatic"


class ChannelSettingsFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel_name: SettingText = "AutoTube"
    niche: SettingText | None = None
    target_audience: SettingText = "General audience"
    language: SettingText = "English"
    min_duration_seconds: int = Field(default=30, ge=1, le=180, strict=True)
    max_duration_seconds: int = Field(default=60, ge=1, le=180, strict=True)
    width: int = Field(default=1080, gt=0, le=3840, multiple_of=2, strict=True)
    height: int = Field(default=1920, gt=0, le=3840, multiple_of=2, strict=True)
    frames_per_second: int = Field(default=30, ge=1, le=60, strict=True)
    narration_voice: SettingText = "af_heart"
    narration_speed: float = Field(default=1.0, ge=0.5, le=2.0, strict=True)
    caption_style: SettingText = "standard"
    music_preferences: SettingText | None = None
    daily_video_count: int = Field(default=1, ge=0, strict=True)
    publishing_time: LocalTime = "08:00"
    timezone: SettingText = "Asia/Kolkata"
    visibility: Visibility = Visibility.PRIVATE
    approval_mode: ApprovalMode = ApprovalMode.MANUAL
    restricted_topics: list[SettingText] = Field(default_factory=list, max_length=100)
    preferred_sources: list[HttpUrl] = Field(default_factory=list, max_length=100)
    retry_limit: int = Field(default=3, ge=0, strict=True)
    daily_api_request_limit: int | None = Field(default=None, ge=0, strict=True)
    daily_budget_inr: float = Field(default=0.0, ge=0, allow_inf_nan=False, strict=True)

    @field_validator("preferred_sources")
    @classmethod
    def validate_source_urls(cls, sources: list[HttpUrl]) -> list[HttpUrl]:
        if any(source.username is not None or source.password is not None for source in sources):
            raise ValueError("Source URLs cannot contain credentials")
        return sources

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, timezone: str) -> str:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Use a valid IANA time zone") from exc
        return timezone


class ChannelSettings(ChannelSettingsFields):
    @model_validator(mode="after")
    def validate_duration_range(self) -> Self:
        if self.min_duration_seconds > self.max_duration_seconds:
            raise ValueError("Minimum duration cannot exceed maximum duration")
        return self


class ChannelSettingsPatch(ChannelSettingsFields):
    """Update supplied fields and preserve omitted values."""
