from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]


def media_executable(name: str) -> str:
    local = BACKEND_DIR.parent / ".tools" / "media-env" / "bin" / name
    return str(local) if local.is_file() else name


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AUTOTUBE_",
        env_file=BACKEND_DIR.parent / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: str = Field(default=f"sqlite:///{BACKEND_DIR / 'autotube.db'}", repr=False)
    admin_token: SecretStr | None = None
    dashboard_password: SecretStr | None = Field(default=None, min_length=16, max_length=512)
    research_checkpoint_path: Path = BACKEND_DIR / "research-checkpoints.db"
    llm_primary_provider: Literal["gemini", "groq"] = "groq"
    llm_fallback_provider: Literal["gemini", "groq", "none"] = "gemini"
    groq_api_key: SecretStr | None = None
    groq_free_tier_confirmed: bool = False
    gemini_api_key: SecretStr | None = None
    gemini_free_tier_confirmed: bool = False
    cloudflare_account_id: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{32}$", repr=False)
    cloudflare_api_token: SecretStr | None = None
    cloudflare_workers_free_confirmed: bool = False
    cloudflare_usage_path: Path = BACKEND_DIR / "cloudflare-usage.db"
    stock_media_enabled: bool = False
    pexels_api_key: SecretStr | None = None
    openverse_enabled: bool = False
    media_user_agent: str = "AutoTube/0.1 (local editorial video production; httpx)"
    pixabay_api_key: SecretStr | None = None
    video_checkpoint_path: Path = BACKEND_DIR / "video-checkpoints.db"
    video_output_dir: Path = BACKEND_DIR.parent / "output" / "videos"
    automation_poll_seconds: int = Field(default=30, ge=1, le=300)
    minimum_free_disk_mib: int = Field(default=1024, ge=0)
    temporary_artifact_retention_days: int = Field(default=7, ge=1)
    log_dir: Path = BACKEND_DIR.parent / "output" / "logs"
    log_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    log_backups: int = Field(default=4, ge=1, le=20)
    kokoro_model_path: Path = BACKEND_DIR.parent / ".tools/kokoro/kokoro-v1.0.onnx"
    kokoro_voices_path: Path = BACKEND_DIR.parent / ".tools/kokoro/voices-v1.0.bin"
    ffmpeg: str = Field(default_factory=lambda: media_executable("ffmpeg"))
    ffprobe: str = Field(default_factory=lambda: media_executable("ffprobe"))
    edge_tts_terms_confirmed: bool = False
    edge_tts_voice: str | None = None
    youtube_client_id: str | None = None
    youtube_client_secret: SecretStr | None = None
    youtube_token_key: SecretStr | None = None
    youtube_redirect_uri: str = "http://localhost:8000/api/v1/youtube/callback"
    youtube_channel_id: str | None = None
    youtube_checkpoint_path: Path = BACKEND_DIR / "youtube-checkpoints.db"
    youtube_uploads_enabled: bool = False
    youtube_nonprivate_enabled: bool = False
    daily_public_review_enabled: bool = False

    @field_validator("admin_token")
    @classmethod
    def validate_admin_token(cls, token: SecretStr | None) -> SecretStr | None:
        if token is not None:
            value = token.get_secret_value()
            if any(not 33 <= ord(character) <= 126 for character in value):
                raise ValueError("Admin token must use printable ASCII without spaces")
        return token
