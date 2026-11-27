import base64
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from app.agents.provider import utc_now
from app.core.config import AppConfig
from app.models.database import (
    AnalyticsCooldownRow, AnalyticsSnapshotRow, AutomationEventRow, AutomationRunRow, AutomationSettingsRow,
    StrategyRunRow, YouTubeConnectionRow, YouTubeOAuthStateRow,
    YouTubePublicationRow, YouTubeUploadEventRow, YouTubeUploadRow,
)
from app.schemas.youtube import PublicationStatus
from app.services.publishing_controls import AUTONOMOUS, EPOCHBYTE, audit
from app.tools.youtube import (
    ANALYTICS_SCOPE, CHANNEL_ID, OAUTH_AUTHORIZE, OAUTH_REVOKE, OAUTH_TOKEN, PLAYLIST_ID, SCOPES, YOUTUBE_API,
    YouTubeProblem, check_youtube, response_json, send,
)

STATE_LIFETIME = timedelta(minutes=10)
CALLBACK_PATH = "/api/v1/youtube/callback"
BROWSER_COOKIE = "autotube_youtube_oauth"


class CredentialVault:
    def __init__(self, config: AppConfig):
        if not config.youtube_token_key:
            raise YouTubeProblem("youtube_setup", "Set the YouTube credential encryption key.", 503)
        try:
            self.fernet = Fernet(config.youtube_token_key.get_secret_value().encode("ascii"))
        except (ValueError, UnicodeError):
            raise YouTubeProblem("youtube_setup", "Configure a valid YouTube credential encryption key.", 503) from None

    def seal(self, purpose: str, value: str) -> str:
        return self.fernet.encrypt(f"{purpose}\n{value}".encode()).decode("ascii")

    def unseal(self, purpose: str, value: str) -> str:
        try:
            prefix, separator, text = self.fernet.decrypt(value.encode()).decode().partition("\n")
            if prefix == purpose and separator:
                return text
        except (InvalidToken, ValueError, UnicodeError):
            pass
        raise YouTubeProblem("youtube_decryption", "YouTube credentials could not be decrypted with the configured key.", 503)


@dataclass(frozen=True)
class Grant:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: datetime
    scopes: tuple[str, ...] = SCOPES


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def oauth_config(config: AppConfig) -> tuple[str, str, str]:
    if not config.youtube_client_id or not config.youtube_client_secret:
        raise YouTubeProblem("youtube_setup", "Configure the Google OAuth client ID and secret.", 503)
    redirect_uri = config.youtube_redirect_uri
    try:
        parts = urlsplit(redirect_uri)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            parts.path == CALLBACK_PATH and parts.hostname and not parts.query and not parts.fragment
            and not parts.username and not parts.password
            and (parts.scheme == "https" or (parts.scheme == "http" and loopback))
        ):
            return config.youtube_client_id, config.youtube_client_secret.get_secret_value(), redirect_uri
    except ValueError:
        pass
    raise YouTubeProblem("youtube_setup", "Configure an HTTPS OAuth callback or the local loopback callback.", 503)


class YouTubeOAuth:
    def __init__(self, engine: Engine, config: AppConfig, client: httpx.Client):
        self.engine = engine
        self.config = config
        self.client = client

    def begin(self, *, analytics: bool = False) -> tuple[str, str]:
        client_id, _, redirect = oauth_config(self.config)
        vault = CredentialVault(self.config)
        state, browser, verifier = token_urlsafe(32), token_urlsafe(32), token_urlsafe(48)
        hashed_state = digest(state)
        challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        purposes = ["analytics"] if analytics else []
        scopes = SCOPES + ((ANALYTICS_SCOPE,) if analytics else ())
        now = utc_now()
        with Session(self.engine) as session:
            session.execute(delete(YouTubeOAuthStateRow).where(YouTubeOAuthStateRow.expires_at <= now))
            session.add(YouTubeOAuthStateRow(
                digest=hashed_state, browser_digest=digest(browser),
                encrypted_verifier=vault.seal(f"oauth:{hashed_state}", ":".join([verifier, *purposes])),
                expires_at=now + STATE_LIFETIME,
            ))
            session.commit()
        params = {
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "scope": " ".join(scopes), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true" if purposes else "false",
        }
        return f"{OAUTH_AUTHORIZE}?{urlencode(params)}", browser

    def consume(self, state: str | None, browser: str | None) -> str:
        if not state or not browser or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", value) for value in (state, browser)
        ):
            raise YouTubeProblem("oauth_invalid_state", "The browser authorization request is invalid or expired.", 400)
        hashed = digest(state)
        table = YouTubeOAuthStateRow
        vault = CredentialVault(self.config)
        with Session(self.engine) as session:
            verifier = session.scalar(
                delete(table).where(
                    table.digest == hashed, table.browser_digest == digest(browser), table.expires_at > utc_now(),
                ).returning(table.encrypted_verifier)
            )
            session.commit()
        if not verifier:
            raise YouTubeProblem("oauth_invalid_state", "The browser authorization request is invalid or expired.", 400)
        return vault.unseal(f"oauth:{hashed}", verifier)

    def token_request(
        self, parameters: dict[str, str], *, old_grant: Grant | None = None,
        expected_scopes: tuple[str, ...] = SCOPES,
    ) -> Grant:
        client_id, secret, _ = oauth_config(self.config)
        response = send(self.client, "POST", OAUTH_TOKEN, data={
            "client_id": client_id, "client_secret": secret, **parameters,
        })
        if response.status_code == 429 or response.status_code >= 500:
            raise YouTubeProblem("oauth_unavailable", "Google authentication is temporarily unavailable.", 503, temporary=True)
        payload = response_json(response)
        if response.status_code != 200:
            if payload.get("error") == "invalid_grant":
                raise YouTubeProblem("oauth_invalid_grant", "The Google grant expired or was revoked. Reconnect the channel.")
            raise YouTubeProblem("oauth_token_rejected", "Google rejected the OAuth request.", 502)
        access = payload.get("access_token")
        refresh = payload.get("refresh_token", old_grant.refresh_token if old_grant else None)
        expiry = payload.get("expires_in")
        scopes = payload.get("scope")
        if scopes is not None and (not isinstance(scopes, str) or not set(expected_scopes).issubset(scopes.split())):
            raise YouTubeProblem("oauth_scope_missing", "Grant the requested YouTube permissions.")
        token_type = payload.get("token_type")
        if (
            not isinstance(token_type, str) or token_type.lower() != "bearer"
            or not isinstance(access, str) or not access
            or not isinstance(refresh, str) or not refresh
            or type(expiry) is not int or not 1 <= expiry <= 86400
        ):
            raise YouTubeProblem("oauth_tokens_incomplete", "Google did not return a usable offline authorization grant.", 502)
        assumed_scopes = old_grant.scopes if old_grant else expected_scopes
        granted_scopes = tuple(scopes.split()) if scopes is not None else assumed_scopes
        return Grant(access, refresh, utc_now() + timedelta(seconds=expiry), granted_scopes)

    def save_grant(self, row: YouTubeConnectionRow, grant: Grant) -> None:
        row.encrypted_tokens = CredentialVault(self.config).seal(f"grant:{row.channel_id}", json.dumps({
            "access": grant.access_token, "refresh": grant.refresh_token, "expiry": grant.expires_at.isoformat(),
            "scopes": grant.scopes,
        }))

    def open_grant(self, row: YouTubeConnectionRow) -> Grant:
        if not row.encrypted_tokens:
            raise YouTubeProblem("youtube_reconnect", "Connect or reconnect the YouTube channel.", 409, temporary=True)
        raw = CredentialVault(self.config).unseal(f"grant:{row.channel_id}", row.encrypted_tokens)
        try:
            values = json.loads(raw)
            return Grant(values["access"], values["refresh"], datetime.fromisoformat(values["expiry"]),
                         tuple(values.get("scopes", SCOPES)))
        except (KeyError, ValueError, TypeError):
            raise YouTubeProblem("youtube_decryption", "The saved OAuth grant is invalid.", 503) from None

    def connection(self, session: Session, expected_channel: str | None = None) -> YouTubeConnectionRow:
        row = session.get(YouTubeConnectionRow, 1)
        if not row or not row.encrypted_tokens:
            raise YouTubeProblem("youtube_reconnect", "Connect or reconnect the YouTube channel.", 409, temporary=True)
        pinned = self.config.youtube_channel_id
        if (expected_channel and row.channel_id != expected_channel) or (pinned and row.channel_id != pinned):
            raise YouTubeProblem("youtube_channel_mismatch", "The connected YouTube channel differs from the authorized target.")
        return row

    def connect(
        self, *, state: str | None, browser: str | None, code: str | None, error: str | None,
    ) -> str:
        verifier, *purposes = self.consume(state, browser).split(":")
        scopes = SCOPES + ((ANALYTICS_SCOPE,) if "analytics" in purposes else ())
        if error or not code or len(code) > 4096:
            raise YouTubeProblem("oauth_denied", "Google authorization was cancelled or rejected.", 400)
        _, _, redirect = oauth_config(self.config)
        grant = self.token_request({
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "code_verifier": verifier,
        }, expected_scopes=scopes)
        response = send(self.client, "GET", f"{YOUTUBE_API}/channels", params={
            "part": "contentDetails", "mine": "true", "maxResults": 2,
        }, headers={"Authorization": f"Bearer {grant.access_token}"})
        check_youtube(response)
        data = response_json(response)
        items = data.get("items")
        if (
            not isinstance(items, list) or len(items) != 1 or data.get("nextPageToken")
            or not isinstance(items[0], dict)
        ):
            raise YouTubeProblem("youtube_channel_ambiguous", "Authorize exactly one YouTube channel.")
        channel = items[0].get("id")
        details = items[0].get("contentDetails")
        related = details.get("relatedPlaylists") if isinstance(details, dict) else None
        playlist = related.get("uploads") if isinstance(related, dict) else None
        if not isinstance(channel, str) or not CHANNEL_ID.fullmatch(channel):
            raise YouTubeProblem("youtube_channel_invalid", "No usable YouTube channel ID was returned.")
        if not isinstance(playlist, str) or not PLAYLIST_ID.fullmatch(playlist):
            raise YouTubeProblem("youtube_channel_invalid", "The authorized YouTube channel has no usable uploads playlist.")
        if self.config.youtube_channel_id and channel != self.config.youtube_channel_id:
            raise YouTubeProblem("youtube_channel_mismatch", "The authorized channel differs from the configured channel.")
        with Session(self.engine) as session:
            row = session.get(YouTubeConnectionRow, 1)
            if row and row.channel_id != channel:
                raise YouTubeProblem("youtube_disconnect_first", "Disconnect the current YouTube channel before connecting another.")
            if row is None:
                row = YouTubeConnectionRow(id=1, channel_id=channel, uploads_playlist_id=playlist)
                session.add(row)
            row.uploads_playlist_id = playlist
            if ANALYTICS_SCOPE not in grant.scopes:
                self.forget_analytics(session, channel)
            self.save_grant(row, grant)
            session.commit()
        return channel

    def access_token(self, channel_id: str, *, force_refresh: bool = False) -> str:
        with Session(self.engine) as session:
            row = self.connection(session, channel_id)
            grant = self.open_grant(row)
            if not force_refresh and grant.expires_at.astimezone(UTC) > utc_now() + timedelta(seconds=60):
                return grant.access_token
            try:
                updated = self.token_request({
                    "grant_type": "refresh_token", "refresh_token": grant.refresh_token,
                }, old_grant=grant)
            except YouTubeProblem as problem:
                if problem.code == "oauth_invalid_grant":
                    self.forget_remote_data(session, row.channel_id)
                    row.encrypted_tokens = None
                    session.commit()
                    raise YouTubeProblem("youtube_reconnect", str(problem), 409, temporary=True) from None
                raise
            if ANALYTICS_SCOPE in grant.scopes and ANALYTICS_SCOPE not in updated.scopes:
                self.forget_analytics(session, row.channel_id)
            self.save_grant(row, updated)
            session.commit()
            return updated.access_token

    def status(self) -> dict:
        with Session(self.engine) as session:
            row = session.get(YouTubeConnectionRow, 1)
            scopes = ()
            if row and row.encrypted_tokens:
                try:
                    scopes = self.open_grant(row).scopes
                except YouTubeProblem:
                    pass
            return {
                "direct_upload_scopes": set(SCOPES).issubset(scopes),
                "analytics_scope": ANALYTICS_SCOPE in scopes,
                "connected": bool(row and row.encrypted_tokens),
                "channel_id": row.channel_id if row else None,
                "reauthorization_required": bool(row and not row.encrypted_tokens),
                "uploads_enabled": self.config.youtube_uploads_enabled,
                "nonprivate_enabled": self.config.youtube_nonprivate_enabled,
            }

    def disconnect(self) -> bool | None:
        with Session(self.engine) as session:
            row = session.get(YouTubeConnectionRow, 1)
            session.execute(delete(YouTubeOAuthStateRow))
            if row is None:
                session.commit()
                return None
            revoked = False
            if row.encrypted_tokens:
                try:
                    token = self.open_grant(row).refresh_token
                    response = send(self.client, "POST", OAUTH_REVOKE, data={"token": token})
                    revoked = response.status_code == 200
                except YouTubeProblem:
                    pass
            self.forget_remote_data(session, row.channel_id)
            session.delete(row)
            session.commit()
        return revoked

    @staticmethod
    def forget_analytics(session: Session, channel_id: str) -> None:
        session.execute(delete(AnalyticsSnapshotRow).where(AnalyticsSnapshotRow.channel_id == channel_id))
        session.execute(delete(AnalyticsCooldownRow).where(AnalyticsCooldownRow.channel_id == channel_id))
        for strategy in session.scalars(select(StrategyRunRow).where(StrategyRunRow.channel_id == channel_id)):
            strategy.evidence = {}
            strategy.channel_id = None
            strategy.recommendations = [
                {**item, "evidence_ids": [], "observations": [], "confidence": 0.25,
                 "rationale": "Try this distinct editorial direction as an untested experiment."}
                if item["evidence_ids"] else item for item in strategy.recommendations
            ]

    @staticmethod
    def forget_remote_data(session: Session, channel_id: str) -> None:
        YouTubeOAuth.forget_analytics(session, channel_id)
        completed = set()
        if channel_id == EPOCHBYTE:
            settings = session.get(AutomationSettingsRow, 1)
            if settings and settings.authorized_at:
                settings.authorized_at = None
                settings.public_enabled = False
                if settings.mode == AUTONOMOUS:
                    settings.enabled = False
                audit(session, "autonomous_authorization_revoked")
            for run in session.scalars(select(AutomationRunRow).where(AutomationRunRow.youtube_video_id.is_not(None))):
                if run.published_at:
                    completed.add(run.youtube_video_id)
                run.youtube_video_id = None
            for entry in session.scalars(select(AutomationEventRow).where(
                AutomationEventRow.action.in_(("public_verified", "public_update_started", "synthetic_disclosure_checked_in_studio")),
            )):
                entry.details = {key: value for key, value in entry.details.items() if key != "youtube_video_id"}
        uploads = list(session.scalars(select(YouTubeUploadRow).where(YouTubeUploadRow.channel_id == channel_id)))
        for upload in uploads:
            publication = session.get(YouTubePublicationRow, upload.video_id)
            if upload.youtube_video_id in completed:
                upload.final_chunk_possible = False
            elif publication and (upload.encrypted_session or upload.final_chunk_possible):
                publication.status = (
                    PublicationStatus.NEEDS_RECONCILIATION if upload.final_chunk_possible else PublicationStatus.PAUSED
                )
                publication.updated_at = utc_now()
                upload.last_error = "youtube_reconnect"
            upload.encrypted_session = None
            upload.acknowledged_bytes = 0
            upload.youtube_video_id = upload.actual_visibility = upload.actual_publish_at = None
        if uploads:
            history = session.scalars(select(YouTubeUploadEventRow).where(
                YouTubeUploadEventRow.video_id.in_(
                    select(YouTubeUploadRow.video_id).where(YouTubeUploadRow.channel_id == channel_id)
                ),
            ))
            for entry in history:
                entry.details = {
                    key: value for key, value in entry.details.items()
                    if key not in {"youtube_video_id", "visibility", "publish_at"}
                }
