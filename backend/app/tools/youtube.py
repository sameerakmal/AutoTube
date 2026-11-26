import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

OAUTH_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN = "https://oauth2.googleapis.com/token"
OAUTH_REVOKE = "https://oauth2.googleapis.com/revoke"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
UPLOAD_PATH = "/upload/youtube/v3/videos"
UPLOAD_API = "https://www.googleapis.com" + UPLOAD_PATH
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,64}")
CHUNK_BYTES = 4 * 1024 * 1024
ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
QUOTA_REASONS = {
    "quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg", "uploadLimitExceeded",
    "rateLimitExceeded", "userRateLimitExceeded",
}


class YouTubeProblem(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409, *, temporary: bool = False):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.temporary = temporary


@dataclass(frozen=True)
class UploadResult:
    offset: int | None = None
    video_id: str | None = None
    visibility: str | None = None
    publish_at: str | None = None
    expired: bool = False


def send(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    try:
        return client.request(method, url, follow_redirects=False, **kwargs)
    except (httpx.TransportError, httpx.InvalidURL):
        raise YouTubeProblem("youtube_network", "The YouTube or Google connection was interrupted.", 503, temporary=True) from None


def response_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
        if isinstance(data, dict):
            return data
    except (ValueError, UnicodeError):
        pass
    raise YouTubeProblem("youtube_response_invalid", "Google returned an invalid API response.", 502, temporary=True)


def check_youtube(response: httpx.Response) -> None:
    if response.status_code in {200, 201, 204}:
        return
    try:
        errors = response_json(response).get("error", {}).get("errors", [])
        reasons = {item.get("reason") for item in errors if isinstance(item, dict)}
    except (YouTubeProblem, TypeError, AttributeError):
        reasons = set()
    if response.status_code == 429 or reasons & QUOTA_REASONS:
        raise YouTubeProblem("youtube_quota", "YouTube quota or rate limits interrupted this upload.", 503, temporary=True)
    if response.status_code >= 500:
        raise YouTubeProblem("youtube_unavailable", "YouTube is temporarily unavailable.", 503, temporary=True)
    if response.status_code == 401:
        raise YouTubeProblem("youtube_reconnect", "Reconnect the authorized YouTube channel.", 409, temporary=True)
    if response.status_code == 403:
        raise YouTubeProblem("youtube_forbidden", "YouTube rejected this operation for the connected account or project.")
    raise YouTubeProblem("youtube_rejected", "YouTube rejected the upload request or metadata.", 422)


def safe_session_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        id_values = parse_qs(parts.query).get("upload_id", [])
        if (
            len(value) <= 3500 and parts.scheme == "https"
            and parts.netloc in {"www.googleapis.com", "youtube.googleapis.com"}
            and parts.path == UPLOAD_PATH and not parts.fragment
            and len(id_values) == 1 and re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,1500}", id_values[0])
        ):
            return value
    except ValueError:
        pass
    raise YouTubeProblem("youtube_session_invalid", "Google returned an invalid resumable upload URL.", 502, temporary=True)


def verified_receipt(data: dict, expected_channel: str | None = None) -> UploadResult:
    video_id = data.get("id")
    snippet, status = data.get("snippet"), data.get("status")
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
        raise YouTubeProblem("youtube_receipt_missing", "YouTube did not return a verified video ID.", 502, temporary=True)
    if expected_channel and isinstance(snippet, dict) and snippet.get("channelId", expected_channel) != expected_channel:
        raise YouTubeProblem("youtube_channel_mismatch", "YouTube returned a receipt for a different channel.", 409, temporary=True)
    status = status if isinstance(status, dict) else {}
    visibility = status.get("privacyStatus")
    publish_at = status.get("publishAt")
    if isinstance(publish_at, str):
        try:
            time = datetime.fromisoformat(publish_at.replace("Z", "+00:00"))
            publish_at = time.astimezone(UTC).isoformat() if time.tzinfo else None
        except ValueError:
            publish_at = None
    else:
        publish_at = None
    return UploadResult(
        video_id=video_id, visibility=visibility if visibility in ("private", "unlisted", "public") else None,
        publish_at=publish_at,
    )


def interpret_upload(response: httpx.Response, size: int, channel_id: str) -> UploadResult:
    if response.status_code == 404 or response.status_code == 410:
        return UploadResult(expired=True)
    if response.status_code == 308:
        received = response.headers.get("range")
        if received is None:
            return UploadResult(offset=0)
        match = re.fullmatch(r"bytes=0-(\d+)", received, flags=re.IGNORECASE)
        if not match or int(match[1]) >= size:
            raise YouTubeProblem("youtube_range_invalid", "YouTube returned an invalid upload offset.", 502, temporary=True)
        return UploadResult(offset=int(match[1]) + 1)
    check_youtube(response)
    return verified_receipt(response_json(response), channel_id)
