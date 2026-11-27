from datetime import UTC, datetime, time
from hashlib import file_digest, sha256
from json import dumps
from os import fstat
from time import monotonic
from uuid import UUID, uuid4

import httpx
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.provider import utc_now
from app.core.config import AppConfig
from app.agents.provider import ResearchProblem
from app.models.database import AutomationSettingsRow, YouTubePublicationRow, YouTubeUploadEventRow, YouTubeUploadRow
from app.schemas.settings import Visibility
from app.schemas.youtube import PublicationStatus, PublishRequest, ReviewDecision, YouTubeMetadata
from app.services.publishing_controls import AUTONOMOUS, EPOCHBYTE, PUBLIC_TEST, PUBLIC_ZONE, audit, authorize_mutation, autonomous_run, public_count, require_public_controls
from app.services.youtube_oauth import CredentialVault, YouTubeOAuth
from app.services.youtube_publications import (
    MIN_SCHEDULE_LEAD, Publications, compose_description, publication_lock, publication_row,
    require_disclosures, validate_schedule,
)
from app.tools.youtube import (
    CHUNK_BYTES, UPLOAD_API, VIDEO_ID, YOUTUBE_API, UploadResult, YouTubeProblem, check_youtube,
    interpret_upload, response_json, safe_session_url, send, verified_receipt,
)

MAX_UPLOAD_SECONDS = 15 * 60
PLAYLIST_PAGES = 4


class YouTubeData:
    def __init__(self, oauth: YouTubeOAuth, channel_id: str):
        self.oauth, self.channel_id = oauth, channel_id

    def request(self, method: str, url: str, *, chunk: bool = False, **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", {})
        token = self.oauth.access_token(self.channel_id)
        response = send(self.oauth.client, method, url, headers={**headers, "Authorization": f"Bearer {token}"}, **kwargs)
        if response.status_code != 401:
            return response
        token = self.oauth.access_token(self.channel_id, force_refresh=True)
        if chunk:
            raise YouTubeProblem("youtube_token_refreshed", "Authorization refreshed. Checking the upload offset.", 503, temporary=True)
        return send(self.oauth.client, method, url, headers={**headers, "Authorization": f"Bearer {token}"}, **kwargs)

    def initialize(self, payload: dict, size: int) -> str:
        parts = ",".join(payload)
        reply = self.request("POST", UPLOAD_API, params={
            "uploadType": "resumable", "part": parts,
        }, headers={
            "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size),
        }, json=payload)
        check_youtube(reply)
        return safe_session_url(reply.headers.get("location", ""))

    def probe(self, url: str, size: int) -> UploadResult:
        reply = self.request("PUT", safe_session_url(url), headers={
            "Content-Length": "0", "Content-Range": f"bytes */{size}",
        }, content=b"")
        return interpret_upload(reply, size, self.channel_id)

    def chunk(self, url: str, size: int, start: int, data: bytes) -> UploadResult:
        reply = self.request("PUT", safe_session_url(url), chunk=True, headers={
            "Content-Type": "video/mp4", "Content-Length": str(len(data)),
            "Content-Range": f"bytes {start}-{start + len(data) - 1}/{size}",
        }, content=data)
        return interpret_upload(reply, size, self.channel_id)

    def find_marker(self, playlist: str, marker: str) -> UploadResult | None:
        page: str | None = None
        seen_pages: set[str] = set()
        match: UploadResult | None = None
        for _ in range(PLAYLIST_PAGES):
            params: dict[str, str | int] = {
                "part": "contentDetails", "playlistId": playlist, "maxResults": 50,
                "fields": "nextPageToken,items(contentDetails/videoId)",
            }
            if page:
                params["pageToken"] = page
            response = self.request("GET", f"{YOUTUBE_API}/playlistItems", params=params)
            check_youtube(response)
            body = response_json(response)
            ids = [
                details["videoId"] for item in body.get("items", []) if isinstance(item, dict)
                and isinstance(details := item.get("contentDetails"), dict)
                and isinstance(details.get("videoId"), str) and VIDEO_ID.fullmatch(details["videoId"])
            ]
            if ids:
                response = self.request("GET", f"{YOUTUBE_API}/videos", params={
                    "part": "snippet,status", "id": ",".join(ids),
                    "fields": "items(id,snippet(channelId,tags),status(privacyStatus,publishAt))",
                })
                check_youtube(response)
                for item in response_json(response).get("items", []):
                    snippet = item.get("snippet") if isinstance(item, dict) else None
                    if not isinstance(snippet, dict) or snippet.get("channelId") != self.channel_id:
                        continue
                    tags = snippet.get("tags")
                    if not isinstance(tags, list) or marker not in tags:
                        continue
                    confirmed = verified_receipt(item, self.channel_id)
                    if match and match.video_id != confirmed.video_id:
                        raise YouTubeProblem("youtube_multiple_matches", "The upload marker matches multiple remote videos.")
                    match = confirmed
            page = body.get("nextPageToken")
            if not isinstance(page, str) or not page or page in seen_pages or len(page) > 1024:
                break
            seen_pages.add(page)
        return match


def event(session: Session, row: YouTubeUploadRow, action: str, **details) -> None:
    session.add(YouTubeUploadEventRow(video_id=row.video_id, event=action, details=details))


def upload_payload(publication: YouTubePublicationRow, metadata: YouTubeMetadata, marker: str) -> dict:
    require_disclosures(metadata)
    tags = [*metadata.hashtags, marker]
    if len(",".join(tags)) > 500:
        raise YouTubeProblem("invalid_tags", "The video tags exceed YouTube's combined tag limit.", 422)
    status = {
        "privacyStatus": metadata.visibility.value,
        "selfDeclaredMadeForKids": metadata.made_for_kids,
        "containsSyntheticMedia": metadata.contains_synthetic_media,
    }
    if metadata.publish_at:
        status["publishAt"] = metadata.publish_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {
        "snippet": {
            "title": metadata.title,
            "description": compose_description(metadata, publication.references, publication.credits, publication.disclosure),
            "tags": tags,
            "categoryId": metadata.category_id,
        },
        "status": status,
    }


def direct_package(publication: YouTubePublicationRow) -> dict:
    metadata = YouTubeMetadata.model_validate(publication.metadata_draft)
    if metadata.visibility is not Visibility.PUBLIC or metadata.publish_at:
        raise YouTubeProblem("direct_public_required", "Direct release requires a new public, unscheduled draft.")
    payload = upload_payload(publication, metadata, f"autotube-{UUID(publication.video_id).hex}")
    payload["paidProductPlacementDetails"] = {"hasPaidProductPlacement": False}
    package = {
        "channel_id": EPOCHBYTE, "video_id": publication.video_id, "revision": publication.revision,
        "artifact_sha256": publication.artifact_sha256, "youtube_metadata": payload,
    }
    digest = sha256(dumps(package, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return package | {"approval_sha256": digest}


def require_direct_approval(owner, publication: YouTubePublicationRow) -> dict:
    package = direct_package(publication)
    if (
        not owner.safety or owner.safety.get("passed") is not True
        or owner.safety.get("artifact_sha256") != publication.artifact_sha256
        or not publication.decision
        or publication.decision.get("approved") is not True
        or publication.decision.get("revision") != publication.revision
        or publication.decision.get("approval_sha256") != package["approval_sha256"]
        or publication.decision.get("certify_community_guidelines") is not True
    ):
        raise YouTubeProblem("public_short_approval_required", "Approve the exact Short and its YouTube metadata.")
    return package["youtube_metadata"]


def check_direct_slot(session: Session, owner, settings, now: datetime) -> None:
    if owner.trigger != PUBLIC_TEST:
        local = now.astimezone(PUBLIC_ZONE)
        if local.date() != owner.day:
            raise YouTubeProblem("public_slot_expired", "The approved Short is outside its scheduled release day.")
        if not owner.dashboard_public and local.time() < max(time(17), time.fromisoformat(settings.publish_time or "17:00")):
            raise YouTubeProblem("public_slot_not_due", "The public release slot is not due.", temporary=True)
    if owner.generation_test:
        raise YouTubeProblem("daily_public_limit", "This one-time run is a generation and dashboard approval test.")
    if public_count(session, now, PUBLIC_ZONE, exclude=owner.id):
        raise YouTubeProblem("daily_public_limit", "The daily public slot is used or a previous release is unverified.")


def mark(publication: YouTubePublicationRow, status: PublicationStatus) -> None:
    publication.status = status
    publication.updated_at = utc_now()


class YouTubeUploads:
    def __init__(self, engine: Engine, config: AppConfig, client: httpx.Client):
        self.engine, self.config, self.client = engine, config, client
        self.oauth = YouTubeOAuth(engine, config, client)
        self.publications = Publications(engine, config, client)

    def permit_visibility(self, metadata: YouTubeMetadata, confirm_public: bool) -> None:
        goes_public = metadata.visibility is Visibility.PUBLIC or metadata.publish_at is not None
        if (metadata.visibility is not Visibility.PRIVATE or goes_public) and not self.config.youtube_nonprivate_enabled:
            raise YouTubeProblem("nonprivate_disabled", "Enable non-private YouTube publishing before using this visibility.")
        if goes_public and not confirm_public:
            raise YouTubeProblem("public_confirmation_required", "Confirm public visibility explicitly, including scheduled releases.")

    def queue(self, video_id: UUID, request: PublishRequest, *, private_only: bool = False):
        return self.reserve(video_id, request, private_only=private_only)

    def reserve(self, video_id: UUID, request: PublishRequest | None = None, *, private_only: bool = False,
                autonomous_id: str | None = None):
        channel_id = EPOCHBYTE if autonomous_id else request.channel_id
        confirm_public = True if autonomous_id else request.confirm_public
        if not self.config.youtube_uploads_enabled:
            raise YouTubeProblem("youtube_uploads_disabled", "Live uploads are disabled. Enable them only for an authorized upload.", 403)
        CredentialVault(self.config)
        with publication_lock(self.config), Session(self.engine) as session:
            publication = publication_row(session, video_id)
            owner = autonomous_run(session, publication.video_id)
            settings = session.get(AutomationSettingsRow, 1)
            if settings and settings.emergency_stop:
                raise YouTubeProblem("emergency_stop", "Emergency stop is active.")
            if autonomous_id:
                if not owner or owner.id != autonomous_id:
                    raise YouTubeProblem("autonomous_upload_owned", "Use Automation to recover this upload.")
                require_public_controls(self.config, settings, one_off=owner.trigger == PUBLIC_TEST,
                                        dashboard_public=owner.dashboard_public)
                require_direct_approval(owner, publication)
                revision = publication.revision
            else:
                if owner:
                    raise YouTubeProblem("autonomous_upload_owned", "Use Automation to recover this upload.")
                if publication.status == PublicationStatus.AWAITING_APPROVAL:
                    self.publications.checkpoint(publication)
                    session.commit()
                decision = ReviewDecision.model_validate(publication.decision) if publication.decision else None
                if not decision or not decision.approved:
                    raise YouTubeProblem("youtube_approval_required", "Approve the current version of the metadata before uploading.")
                revision = request.revision
                if decision.revision != publication.revision or revision != publication.revision:
                    raise YouTubeProblem("approval_stale", "The upload request does not match the approved metadata revision.")
            metadata = YouTubeMetadata.model_validate(publication.metadata_draft)
            if private_only and (metadata.visibility is not Visibility.PRIVATE or metadata.publish_at):
                raise YouTubeProblem("private_upload_only", "The dashboard allows only private, unscheduled uploads.", 403)
            self.permit_visibility(metadata, confirm_public)
            if not autonomous_id and channel_id == EPOCHBYTE and (metadata.visibility is Visibility.PUBLIC or metadata.publish_at):
                self.require_operator_public_slot(session, settings, metadata, str(video_id))
            self.oauth.connection(session, channel_id)
            row = session.get(YouTubeUploadRow, publication.video_id)
            if row and row.channel_id != channel_id:
                raise YouTubeProblem("youtube_channel_mismatch", "This upload is bound to its originally authorized channel.")
            if row and autonomous_id and row.marker != f"autotube-{video_id.hex}":
                raise YouTubeProblem("legacy_upload", "This Short already has an upload from the earlier publishing flow.")
            if row and row.youtube_video_id:
                return self.publications.view(session, publication), False
            if row and publication.status == PublicationStatus.FAILED:
                raise YouTubeProblem("youtube_upload_failed", "Review the last YouTube error before attempting this upload again.")
            if not row or (not row.encrypted_session and not row.final_chunk_possible):
                validate_schedule(metadata, minimum_lead=MIN_SCHEDULE_LEAD)
            if not row:
                if session.scalar(select(YouTubeUploadRow.video_id).where(
                    YouTubeUploadRow.channel_id == channel_id, YouTubeUploadRow.final_chunk_possible.is_(True),
                    YouTubeUploadRow.youtube_video_id.is_(None),
                ).limit(1)):
                    raise YouTubeProblem("youtube_upload_uncertain", "Resolve the previous upload before starting a new one.")
                if session.scalar(select(YouTubeUploadRow.video_id).where(
                    YouTubeUploadRow.channel_id == channel_id,
                    YouTubeUploadRow.artifact_sha256 == publication.artifact_sha256,
                )):
                    raise YouTubeProblem("youtube_duplicate", "An upload of this exact MP4 already exists or is being reconciled on this channel.")
                row = YouTubeUploadRow(
                    video_id=publication.video_id, channel_id=channel_id,
                    artifact_sha256=publication.artifact_sha256,
                    marker=f"autotube-{video_id.hex if autonomous_id else uuid4().hex}",
                )
                session.add(row)
                try:
                    session.flush()
                except IntegrityError:
                    session.rollback()
                    raise YouTubeProblem("youtube_duplicate", "An upload of this exact MP4 already exists or is being reconciled.") from None
                event(session, row, "upload_reserved", revision=revision, requested_visibility=metadata.visibility.value)
            row.confirm_public = confirm_public
            if publication.status != PublicationStatus.NEEDS_RECONCILIATION:
                mark(publication, PublicationStatus.QUEUED)
            session.commit()
            return self.publications.view(session, publication), True

    def require_operator_public_slot(self, session: Session, settings, metadata: YouTubeMetadata, video_id: str) -> None:
        if self.config.daily_public_review_enabled:
            raise YouTubeProblem("dashboard_approval_required", "Use the daily Approval Queue for public EpochByte uploads.")
        if settings.mode == AUTONOMOUS and settings.public_enabled:
            raise YouTubeProblem("autonomous_public_slot", "Autonomous publishing manages EpochByte's public slots.")
        zone = PUBLIC_ZONE
        if public_count(session, metadata.publish_at or utc_now(), zone, exclude_upload=video_id):
            raise YouTubeProblem("daily_public_limit", "The EpochByte public slot is already used or reserved.")

    def save_receipt(
        self, session: Session, publication: YouTubePublicationRow, row: YouTubeUploadRow,
        receipt: UploadResult, *, reconciled: bool,
    ) -> None:
        metadata = YouTubeMetadata.model_validate(publication.metadata_draft)
        assert receipt.video_id is not None
        row.youtube_video_id = receipt.video_id
        row.actual_visibility = receipt.visibility
        row.actual_publish_at = receipt.publish_at
        row.acknowledged_bytes = publication.size_bytes
        row.encrypted_session = None
        status = PublicationStatus.SCHEDULED if (
            receipt.visibility == "private" and receipt.publish_at and metadata.publish_at
        ) else PublicationStatus.UPLOADED
        mismatch = (
            receipt.visibility != metadata.visibility.value
            or bool(metadata.publish_at) != bool(receipt.publish_at)
            or (metadata.publish_at is not None and receipt.publish_at != metadata.publish_at.astimezone(UTC).isoformat())
        )
        row.last_error = "youtube_status_differs" if mismatch else None
        mark(publication, status)
        event(
            session, row, "upload_reconciled" if reconciled else "upload_confirmed",
            youtube_video_id=receipt.video_id, visibility=receipt.visibility,
            publish_at=receipt.publish_at, status_differs=mismatch,
        )
        session.commit()

    def reconcile(
        self, session: Session, publication: YouTubePublicationRow, row: YouTubeUploadRow,
        api: YouTubeData, playlist_id: str,
    ) -> None:
        row.encrypted_session = None
        mark(publication, PublicationStatus.NEEDS_RECONCILIATION)
        session.commit()
        receipt = api.find_marker(playlist_id, row.marker)
        if receipt is not None:
            self.save_receipt(session, publication, row, receipt, reconciled=True)
            return
        row.last_error = "youtube_upload_uncertain"
        event(session, row, "reconciliation_pending", code=row.last_error)
        session.commit()

    def apply_offset(
        self, session: Session, publication: YouTubePublicationRow, row: YouTubeUploadRow, result: UploadResult,
    ) -> None:
        previous = row.acknowledged_bytes
        assert result.offset is not None
        row.acknowledged_bytes = result.offset
        if previous != result.offset:
            event(session, row, "upload_progress", acknowledged_bytes=result.offset)
        session.commit()

    def process(self, video_id: UUID, *, autonomous_id: str | None = None, clock=utc_now) -> None:
        try:
            with publication_lock(self.config), Session(self.engine) as session:
                publication = publication_row(session, video_id)
                row = session.get(YouTubeUploadRow, str(video_id))
                if not row or row.youtube_video_id or publication.status not in {
                    PublicationStatus.QUEUED, PublicationStatus.UPLOADING,
                    PublicationStatus.PAUSED, PublicationStatus.NEEDS_RECONCILIATION,
                }:
                    return
                try:
                    self.transfer(session, publication, row, video_id, autonomous_id=autonomous_id, clock=clock)
                except ResearchProblem as problem:
                    row.last_error = problem.code
                    mark(publication, PublicationStatus.PAUSED)
                    event(session, row, "upload_interrupted", code=problem.code, status=PublicationStatus.PAUSED.value)
                    session.commit()
                except YouTubeProblem as problem:
                    row.last_error = problem.code
                    if publication.status == PublicationStatus.NEEDS_RECONCILIATION:
                        status = PublicationStatus.NEEDS_RECONCILIATION
                    elif problem.temporary or row.final_chunk_possible:
                        status = PublicationStatus.PAUSED
                    else:
                        status = PublicationStatus.FAILED
                        if problem.code == "schedule_expired":
                            row.encrypted_session = None
                            row.acknowledged_bytes = 0
                    mark(publication, status)
                    event(session, row, "upload_interrupted", code=problem.code, status=status.value)
                    session.commit()
        except YouTubeProblem as problem:
            if problem.code != "youtube_busy":
                raise

    def transfer(
        self, session: Session, publication: YouTubePublicationRow, row: YouTubeUploadRow, video_id: UUID,
        *, autonomous_id: str | None = None, clock=utc_now,
    ) -> None:
        if not self.config.youtube_uploads_enabled:
            raise YouTubeProblem("youtube_uploads_disabled", "Live uploads are disabled.", 403, temporary=True)
        connection = self.oauth.connection(session, row.channel_id)
        playlist = connection.uploads_playlist_id
        api = YouTubeData(self.oauth, row.channel_id)
        if publication.status == PublicationStatus.NEEDS_RECONCILIATION:
            self.reconcile(session, publication, row, api, playlist)
            return
        metadata = YouTubeMetadata.model_validate(publication.metadata_draft)
        self.permit_visibility(metadata, row.confirm_public)
        owner = autonomous_run(session, row.video_id) if autonomous_id else None
        payload = require_direct_approval(owner, publication) if owner else upload_payload(publication, metadata, row.marker)
        vault = CredentialVault(self.config)
        purpose = f"upload:{row.video_id}"
        size = publication.size_bytes
        url = vault.unseal(purpose, row.encrypted_session) if row.encrypted_session else None
        mark(publication, PublicationStatus.UPLOADING)
        row.last_error = None
        session.commit()

        if url:
            result = api.probe(url, size)
            if result.video_id:
                self.save_receipt(session, publication, row, result, reconciled=True)
                return
            if result.expired:
                if row.final_chunk_possible:
                    self.reconcile(session, publication, row, api, playlist)
                    return
                url = None
                row.encrypted_session = None
                row.acknowledged_bytes = 0
                event(session, row, "incomplete_session_expired")
                session.commit()
            else:
                self.apply_offset(session, publication, row, result)
                if row.acknowledged_bytes == size:
                    self.reconcile(session, publication, row, api, playlist)
                    return
        elif row.final_chunk_possible:
            self.reconcile(session, publication, row, api, playlist)
            return

        path = self.publications.media_path(video_id)
        try:
            with path.open("rb") as source:
                initial_stat = fstat(source.fileno())
                if initial_stat.st_size != size or file_digest(source, "sha256").hexdigest() != row.artifact_sha256:
                    raise YouTubeProblem("artifact_changed", "The approved MP4 changed before upload.")
                if url is None:
                    validate_schedule(metadata, minimum_lead=MIN_SCHEDULE_LEAD)
                    with authorize_mutation(self.engine, self.config, row.video_id, autonomous_id=autonomous_id):
                        if session.scalar(select(YouTubeUploadRow.video_id).where(
                            YouTubeUploadRow.channel_id == row.channel_id, YouTubeUploadRow.video_id != row.video_id,
                            YouTubeUploadRow.final_chunk_possible.is_(True), YouTubeUploadRow.youtube_video_id.is_(None),
                        ).limit(1)):
                            raise YouTubeProblem("youtube_upload_uncertain", "Resolve the previous upload before starting a new one.")
                        if owner:
                            session.expire_all()
                            check_direct_slot(session, owner, session.get(AutomationSettingsRow, 1), clock())
                        url = api.initialize(payload, size)
                    row.encrypted_session = vault.seal(purpose, url)
                    event(session, row, "resumable_session_created")
                    session.commit()
                deadline = monotonic() + MAX_UPLOAD_SECONDS
                recoveries = 0
                while row.acknowledged_bytes < size:
                    validate_schedule(metadata, minimum_lead=MIN_SCHEDULE_LEAD)
                    if monotonic() >= deadline:
                        raise YouTubeProblem("youtube_upload_timeout", "The upload reached its local execution limit.", 503, temporary=True)
                    start = row.acknowledged_bytes
                    current_stat = fstat(source.fileno())
                    if current_stat.st_mtime_ns != initial_stat.st_mtime_ns or current_stat.st_size != size:
                        raise YouTubeProblem("artifact_changed", "The approved MP4 changed during upload.")
                    source.seek(start)
                    chunk = source.read(min(CHUNK_BYTES, size - start))
                    if len(chunk) != min(CHUNK_BYTES, size - start):
                        raise YouTubeProblem("artifact_changed", "The approved MP4 could not be read in full.")
                    try:
                        with authorize_mutation(self.engine, self.config, row.video_id, autonomous_id=autonomous_id):
                            if owner:
                                session.expire_all()
                                check_direct_slot(session, owner, session.get(AutomationSettingsRow, 1), clock())
                            if start + len(chunk) == size and not row.final_chunk_possible:
                                if owner:
                                    owner.release_started_at = clock()
                                    audit(session, "public_insert_final_chunk", owner.id)
                                if not autonomous_id and row.channel_id == EPOCHBYTE and (
                                    metadata.visibility is Visibility.PUBLIC or metadata.publish_at
                                ):
                                    session.expire_all()
                                    settings = session.get(AutomationSettingsRow, 1)
                                    self.require_operator_public_slot(session, settings, metadata, str(video_id))
                                row.final_chunk_possible = True
                                event(session, row, "final_chunk_started", offset=start)
                                session.commit()
                            result = api.chunk(url, size, start, chunk)
                    except YouTubeProblem as problem:
                        if not problem.temporary or problem.code in {"youtube_quota", "youtube_reconnect", "emergency_stop", "publishing_paused"} or recoveries >= 2:
                            raise
                        recoveries += 1
                        result = api.probe(url, size)
                    if result.video_id:
                        self.save_receipt(session, publication, row, result, reconciled=False)
                        return
                    if result.expired:
                        if row.final_chunk_possible:
                            self.reconcile(session, publication, row, api, playlist)
                            return
                        raise YouTubeProblem("youtube_session_expired", "YouTube expired the incomplete session. Resume to retry.", 503, temporary=True)
                    self.apply_offset(session, publication, row, result)
                    if row.acknowledged_bytes <= start:
                        recoveries += 1
                        if recoveries > 2:
                            raise YouTubeProblem("youtube_no_progress", "YouTube did not acknowledge additional bytes.", 503, temporary=True)
                self.reconcile(session, publication, row, api, playlist)
        except OSError:
            raise YouTubeProblem("video_artifact_missing", "The verified MP4 could not be read.", 404, temporary=True) from None
