from datetime import UTC, datetime, time, timedelta
from math import isfinite
from time import sleep
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.agents.provider import retry_delay, utc_now
from app.models.database import AnalyticsCooldownRow, AnalyticsSnapshotRow, YouTubeUploadRow
from app.schemas.strategy import AnalyticsSnapshot
from app.services.youtube_oauth import YouTubeOAuth
from app.services.youtube_publications import publication_lock
from app.tools.youtube import QUOTA_REASONS, VIDEO_ID, YOUTUBE_API, YouTubeProblem, response_json, send

REPORTS_API = "https://youtubeanalytics.googleapis.com/v2/reports"
METRICS = (
    "views", "engagedViews", "likes", "comments", "shares", "estimatedMinutesWatched",
    "averageViewDuration", "averageViewPercentage", "subscribersGained",
)
PACIFIC = ZoneInfo("America/Los_Angeles")
REPORTING_LAG = timedelta(days=4)
CACHE_TTL = timedelta(hours=12)
MAX_SNAPSHOT_AGE = timedelta(days=30)


def expire_snapshots(session: Session, channel_id: str, now: datetime) -> None:
    session.execute(delete(AnalyticsSnapshotRow).where(
        AnalyticsSnapshotRow.channel_id == channel_id, AnalyticsSnapshotRow.collected_at <= now - MAX_SNAPSHOT_AGE,
    ))


def latest_snapshot(session: Session, channel: str, video_id: UUID) -> AnalyticsSnapshot | None:
    row = session.scalar(select(AnalyticsSnapshotRow).where(
        AnalyticsSnapshotRow.channel_id == channel, AnalyticsSnapshotRow.video_id == str(video_id),
        AnalyticsSnapshotRow.collected_at > utc_now() - MAX_SNAPSHOT_AGE,
    ).order_by(AnalyticsSnapshotRow.collected_at.desc(), AnalyticsSnapshotRow.id.desc()).limit(1))
    return AnalyticsSnapshot.model_validate(row.result) if row else None


def parse_metrics(body: dict) -> dict[str, int | float]:
    rows = body.get("rows", [])
    if rows is None or rows == []:
        return {}
    headers = body.get("columnHeaders")
    if (
        not isinstance(headers, list)
        or not isinstance(rows, list)
        or len(rows) != 1
        or not isinstance(rows[0], list)
        or len(rows[0]) != len(headers)
    ):
        raise YouTubeProblem("analytics_invalid_response", "YouTube returned an invalid analytics report.", 502)
    values = {}
    for header, value in zip(headers, rows[0], strict=True):
        name = header.get("name") if isinstance(header, dict) else None
        if (
            name in METRICS and type(value) in {float, int}
            and value >= 0 and (type(value) is int or isfinite(value))
        ):
            values[name] = value
    return values


class AnalyticsLimit(YouTubeProblem):
    def __init__(self, retry_at: datetime):
        super().__init__("analytics_quota", "YouTube Analytics reached a quota or rate limit.", 503, temporary=True)
        self.retry_at = retry_at


class YouTubeAnalytics:
    def __init__(self, oauth: YouTubeOAuth):
        self.oauth = oauth

    def request(self, channel: str, url: str, params: dict) -> dict:
        refreshed = False
        for attempt in range(3):
            try:
                token = self.oauth.access_token(channel)
                response = send(
                    self.oauth.client, "GET", url, params=params, headers={"Authorization": f"Bearer {token}"},
                )
                if response.status_code == 401 and not refreshed:
                    refreshed = True
                    token = self.oauth.access_token(channel, force_refresh=True)
                    response = send(
                        self.oauth.client, "GET", url, params=params, headers={"Authorization": f"Bearer {token}"},
                    )
            except YouTubeProblem as problem:
                if problem.code not in {"youtube_network", "oauth_unavailable"} or attempt == 2:
                    raise
                sleep(0.5 * 2 ** attempt)
                continue
            if response.status_code == 200:
                return response_json(response)
            delay = retry_delay(response)
            try:
                error = response_json(response).get("error", {})
                reasons = {item.get("reason") for item in error.get("errors", []) if isinstance(item, dict)}
                reasons.update(item.get("reason") for item in error.get("details", []) if isinstance(item, dict))
                status = error.get("status")
            except (YouTubeProblem, AttributeError, TypeError):
                reasons, status = set(), None
            if response.status_code == 429 or reasons & QUOTA_REASONS or status == "RESOURCE_EXHAUSTED":
                now = utc_now()
                daily = bool(reasons & {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"})
                if daily:
                    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
                    retry_at = datetime.combine(tomorrow, time.min, PACIFIC).astimezone(UTC)
                else:
                    retry_at = now + timedelta(seconds=max(1, delay) if delay is not None else 300)
                if daily and delay is not None:
                    retry_at = max(retry_at, now + timedelta(seconds=delay))
                raise AnalyticsLimit(retry_at)
            if response.status_code == 408 or response.status_code >= 500:
                if attempt < 2 and (delay is None or delay <= 5):
                    sleep(max(0.5 * 2 ** attempt, delay or 0))
                    continue
                raise YouTubeProblem("analytics_unavailable", "YouTube Analytics is temporarily unavailable.", 503)
            if reasons & {"accessNotConfigured", "SERVICE_DISABLED"}:
                raise YouTubeProblem("analytics_api_disabled", "Enable the YouTube Analytics API for the OAuth project.")
            if reasons & {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}:
                raise YouTubeProblem("analytics_scope_required", "Reconnect with read-only YouTube Analytics access.")
            if response.status_code == 401:
                raise YouTubeProblem("youtube_reconnect", "Reconnect the authorized YouTube channel.")
            raise YouTubeProblem("analytics_rejected", "YouTube rejected the analytics request.", 502)
        raise AssertionError("Unreachable analytics retry state")

    def fetch(self, channel: str, remote_id: str, snapshot: AnalyticsSnapshot) -> None:
        body = self.request(channel, f"{YOUTUBE_API}/videos", {"id": remote_id, "part": "snippet,status"})
        items = body.get("items")
        if items == []:
            snapshot.reason = "video_unavailable"
            return
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise YouTubeProblem("analytics_invalid_response", "YouTube returned invalid video metadata.", 502)
        item = items[0]
        snippet, status = item.get("snippet", {}), item.get("status", {})
        if (
            item.get("id") != remote_id or not isinstance(snippet, dict)
            or snippet.get("channelId") != channel
        ):
            raise YouTubeProblem("analytics_channel_mismatch", "YouTube returned a video outside the connected channel.")
        visibility = status.get("privacyStatus") if isinstance(status, dict) else None
        if visibility not in ("public", "unlisted", "private"):
            raise YouTubeProblem("analytics_invalid_response", "YouTube returned invalid video visibility.", 502)
        snapshot.visibility = visibility
        try:
            published = datetime.fromisoformat(snippet["publishedAt"])
            if published.tzinfo is None:
                raise ValueError
            start = published.astimezone(PACIFIC).date()
        except (KeyError, ValueError, TypeError):
            raise YouTubeProblem("analytics_invalid_response", "YouTube returned no usable video date.", 502) from None
        today = snapshot.collected_at.astimezone(PACIFIC).date()
        end = min(today, start + timedelta(days=6))
        snapshot.start_date, snapshot.end_date = start, end
        snapshot.first_week = visibility == "public" and end <= today - REPORTING_LAG
        if start > end:
            snapshot.status, snapshot.reason = "delayed", "future_video_date"
            return
        params = {
            "ids": f"channel=={channel}", "filters": f"video=={remote_id}",
            "startDate": start.isoformat(), "endDate": end.isoformat(), "metrics": ",".join(METRICS),
        }
        metrics = parse_metrics(self.request(channel, REPORTS_API, params))
        snapshot.metrics = metrics
        snapshot.missing_metrics = [metric for metric in METRICS if metric not in metrics]
        if metrics:
            snapshot.status = "partial" if snapshot.missing_metrics or end > today - REPORTING_LAG else "available"
            snapshot.reason = "reporting_delay_possible" if end > today - REPORTING_LAG else (
                "metrics_unavailable" if snapshot.missing_metrics else None
            )
        elif end > today - REPORTING_LAG:
            snapshot.status, snapshot.reason = "delayed", "no_report_rows_yet"
        else:
            snapshot.reason = "no_report_rows"

    def collect(self, video_id: UUID) -> AnalyticsSnapshot:
        with publication_lock(self.oauth.config):
            with Session(self.oauth.engine) as session:
                connection = self.oauth.connection(session)
                channel = connection.channel_id
                receipt = session.get(YouTubeUploadRow, str(video_id))
                if (
                    receipt is None or receipt.channel_id != channel or not receipt.youtube_video_id
                    or not VIDEO_ID.fullmatch(receipt.youtube_video_id)
                ):
                    raise YouTubeProblem("analytics_video_unverified", "Use a locally verified upload for this channel.", 404)
                remote_id = receipt.youtube_video_id
                now = utc_now()
                expire_snapshots(session, channel, now)
                session.commit()
                cached = latest_snapshot(session, channel, video_id)
                cooldown = session.get(AnalyticsCooldownRow, channel)
                retry_at = cooldown.retry_at.replace(tzinfo=UTC) if cooldown else None
            if cached and cached.collected_at > now - CACHE_TTL and cached.reason in {
                None, "metrics_unavailable", "reporting_delay_possible", "no_report_rows_yet", "no_report_rows",
                "video_unavailable", "future_video_date",
            }:
                return cached
            snapshot = AnalyticsSnapshot(
                id=uuid4(), video_id=video_id, collected_at=now, status="unavailable", missing_metrics=list(METRICS),
            )
            if retry_at and retry_at > now:
                return snapshot.model_copy(update={"reason": "analytics_quota", "retry_at": retry_at})
            try:
                self.fetch(channel, remote_id, snapshot)
            except AnalyticsLimit as limit:
                snapshot.reason, snapshot.retry_at = limit.code, limit.retry_at
            except YouTubeProblem as problem:
                snapshot.reason = problem.code
            with Session(self.oauth.engine) as session:
                if snapshot.retry_at:
                    session.merge(AnalyticsCooldownRow(channel_id=channel, retry_at=snapshot.retry_at))
                # A revoked refresh grant clears the snapshots and must not recreate one.
                try:
                    self.oauth.connection(session, channel)
                except YouTubeProblem:
                    return snapshot
                session.add(AnalyticsSnapshotRow(
                    id=str(snapshot.id), channel_id=channel, video_id=str(video_id),
                    collected_at=now, result=snapshot.model_dump(mode="json"),
                ))
                session.commit()
            return snapshot
