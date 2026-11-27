"""Approve, upload and verify a single direct public release."""

from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.database import AutomationEventRow, AutomationRunRow, AutomationSettingsRow, VideoProductionRow, YouTubePublicationRow, YouTubeUploadRow
from app.schemas.youtube import MetadataEdit, PublicationStatus, YouTubeMetadata
from app.services.dashboard_jobs import production_id
from app.services.publishing_controls import (
    AUTONOMOUS, EPOCHBYTE, PUBLIC_TEST, PUBLIC_ZONE, TEST_PRODUCTION_RESUME, audit,
    autonomous_run, aware, require_public_controls,
)
from app.services.publishing_gate import review_metadata_edit
from app.services.youtube_oauth import YouTubeOAuth
from app.services.youtube_publications import Publications, compose_description, fingerprint, publication_lock, publication_row
from app.services.youtube_uploads import (
    YouTubeData, YouTubeUploads, check_direct_slot, direct_package, event, require_direct_approval,
)
from app.tools.youtube import SCOPES, YOUTUBE_API, YouTubeProblem, check_youtube, response_json

PROCESSING_WINDOW = timedelta(hours=2)


class ReleaseWait(Exception):
    def __init__(self, until, stage):
        self.until, self.stage = until, stage


def release_video_id(session: Session, run_id: UUID) -> UUID:
    run = session.get(AutomationRunRow, str(run_id))
    if run and run.correction:
        return uuid5(NAMESPACE_URL, f"autotube:daily-correction:{run_id}:{run.correction}")
    if run and run.trigger == PUBLIC_TEST:
        draft_id = session.execute(select(YouTubePublicationRow.video_id).join(
            VideoProductionRow, VideoProductionRow.id == YouTubePublicationRow.video_id,
        ).where(VideoProductionRow.research_run_id == str(run_id),
                YouTubePublicationRow.status != PublicationStatus.SUPERSEDED)).scalar_one_or_none()
        if draft_id:
            return UUID(draft_id)
    return production_id(run_id)


def require_release_grant(session: Session, oauth: YouTubeOAuth) -> None:
    grant = oauth.open_grant(oauth.connection(session, EPOCHBYTE))
    if not set(SCOPES).issubset(grant.scopes):
        raise YouTubeProblem("youtube_upload_scope_required", "Connect EpochByte with upload and read access.")


def release_status(api: YouTubeData, remote_id: str, marker: str) -> dict:
    response = api.request("GET", f"{YOUTUBE_API}/videos", params={
        "part": "snippet,status,processingDetails", "id": remote_id,
        "fields": "items(id,snippet(channelId,publishedAt,tags,title,description,categoryId),status,processingDetails(processingStatus))",
    })
    check_youtube(response)
    items = response_json(response).get("items")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise YouTubeProblem("youtube_video_unverified", "YouTube has not returned the reserved video.", 503, temporary=True)
    item = items[0]
    snippet = item.get("snippet")
    if (item.get("id") != remote_id or not isinstance(snippet, dict) or snippet.get("channelId") != EPOCHBYTE
            or not isinstance(snippet.get("tags"), list) or marker not in snippet["tags"]):
        raise YouTubeProblem("youtube_video_unverified", "The video ID, EpochByte channel and upload marker did not match.")
    if not isinstance(item.get("status"), dict):
        raise YouTubeProblem("youtube_response_invalid", "YouTube returned no video status.", 503, temporary=True)
    return item


def confirm_release(session: Session, run, publication, upload, item: dict, now: datetime,
                    *, studio_synthetic_video: str | None = None) -> bool:
    remote = item["status"]
    processing = (item.get("processingDetails") or {}).get("processingStatus")
    if processing in {"failed", "terminated"} or remote.get("uploadStatus") in {"failed", "rejected", "deleted"}:
        raise YouTubeProblem("youtube_processing_failed", "YouTube could not process the upload.")
    if remote.get("privacyStatus") != "public" or remote.get("publishAt"):
        return False
    if processing != "succeeded" or remote.get("uploadStatus") != "processed":
        return False
    if run.dashboard_public:
        expected = direct_package(publication)["youtube_metadata"]["snippet"]
        snippet = item["snippet"]
        if any(snippet.get(field) != expected[field] for field in ("title", "description", "categoryId")) or (
            sorted(snippet["tags"]) != sorted(expected["tags"])
        ):
            raise YouTubeProblem("youtube_metadata_differs", "YouTube returned metadata that differs from the approved revision.")
    missing = []
    made_for_kids = publication.metadata_draft.get("made_for_kids")
    audience_fields = [remote[field] for field in ("selfDeclaredMadeForKids", "madeForKids") if field in remote]
    if any(value is not made_for_kids for value in audience_fields) or (
        not run.dashboard_public and "selfDeclaredMadeForKids" not in remote
    ):
        raise YouTubeProblem("youtube_disclosure_unverified", "YouTube did not confirm the audience disclosure.")
    if "selfDeclaredMadeForKids" not in remote:
        missing.append("audience")
    synthetic = publication.metadata_draft.get("contains_synthetic_media")
    if "containsSyntheticMedia" in remote:
        if remote["containsSyntheticMedia"] is not synthetic:
            raise YouTubeProblem("youtube_disclosure_unverified", "YouTube returned a different synthetic media disclosure.")
    elif studio_synthetic_video == upload.youtube_video_id and synthetic is True:
        audit(session, "synthetic_disclosure_checked_in_studio", run.id, youtube_video_id=upload.youtube_video_id)
    elif run.dashboard_public:
        missing.append("synthetic")
    else:
        raise YouTubeProblem("youtube_synthetic_studio_required",
                             "Public visibility and processing verified. Confirm the AI disclosure for this ID in YouTube Studio.")
    if not run.release_started_at:
        raise YouTubeProblem("youtube_unexpected_public", "The reserved video was already public before AutoTube authorized release.")
    raw = item["snippet"].get("publishedAt")
    try:
        official = datetime.fromisoformat(raw).astimezone(UTC)
    except (TypeError, ValueError):
        official = now
    # A private owner's view can report upload time. If YouTube still reports
    # that older timestamp, retain the conservative local verification time.
    started = aware(run.release_started_at).replace(microsecond=0)
    run.published_at = official if started <= official <= now else now
    if run.trigger == PUBLIC_TEST or run.dashboard_public:
        run.status, run.stage, run.finished_at = "succeeded", "published", now
        run.retry_at, run.error = None, None
    upload.actual_visibility = "public"
    upload.actual_publish_at = run.published_at.isoformat()
    upload.last_error = f"youtube_{'_'.join(missing)}_readback_missing" if missing else None
    event(session, upload, "public_verified", youtube_video_id=upload.youtube_video_id,
          published_at=upload.actual_publish_at)
    audit(session, "public_verified", run.id, youtube_video_id=upload.youtube_video_id,
          published_at=upload.actual_publish_at, disclosure_readback_missing=missing)
    session.commit()
    return True


def approve(engine, config, run_id: UUID, video_id: UUID, digest: str, now: datetime,
            *, dashboard: bool = False) -> bool:
    """Bind express consent to the final artifact and exact YouTube request."""
    with publication_lock(config), Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        publication = session.get(YouTubePublicationRow, str(video_id))
        if (not run or not (run.dashboard_public if dashboard else run.mode == AUTONOMOUS)
                or not publication or release_video_id(session, run_id) != video_id
                or not run.safety or not run.safety.get("passed")):
            raise YouTubeProblem("public_short_unavailable", "No validated direct public draft exists for this run.")
        if run.generation_test and session.scalar(select(AutomationEventRow.id).where(
            AutomationEventRow.run_id == run.id, AutomationEventRow.action == TEST_PRODUCTION_RESUME,
        )):
            raise YouTubeProblem("daily_public_limit", "This generation test is locked against publication.", 409)
        package = direct_package(publication)
        if digest != package["approval_sha256"] or run.safety.get("artifact_sha256") != package["artifact_sha256"]:
            raise YouTubeProblem("public_approval_stale", "Review and approve the current Short and metadata.")
        one_off = run.trigger == PUBLIC_TEST
        settings = session.get(AutomationSettingsRow, 1)
        require_public_controls(config, settings, one_off=one_off, dashboard_public=dashboard)
        if not one_off and now.astimezone(PUBLIC_ZONE).date() != run.day:
            raise YouTubeProblem("public_slot_expired", "The approved Short is outside its scheduled release day.")
        if publication.decision and publication.decision.get("approval_sha256") == digest:
            return one_off
        if run.status != "awaiting_approval" or publication.status != PublicationStatus.AWAITING_APPROVAL:
            raise YouTubeProblem("public_approval_unavailable", "This Short is outside its approval window.")
        path = Publications(engine, config, None).media_path(video_id)
        if fingerprint(path) != (publication.artifact_sha256, publication.size_bytes):
            raise YouTubeProblem("artifact_changed", "The video changed after review preparation.")
        publication.decision = {
            "revision": publication.revision, "approved": True, "approval_sha256": digest,
            "certify_community_guidelines": True,
        }
        publication.status = "approved"
        publication.updated_at = now
        if not one_off:
            run.status = "queued"
            run.stage = "approved"
            if dashboard:
                run.attempts = 0
        audit(session, "direct_public_approved", run.id, approval_sha256=digest, channel_id=EPOCHBYTE)
        session.commit()
        return one_off


def review_draft(engine, config, client, video_id: UUID, revision: int, now: datetime,
                 *, edit: MetadataEdit | None = None, regenerate: bool = False) -> None:
    with publication_lock(config), Session(engine) as session:
        run = autonomous_run(session, str(video_id))
        draft = publication_row(session, video_id)
        if not run or not run.dashboard_public or release_video_id(session, UUID(run.id)) != video_id:
            raise YouTubeProblem("public_short_unavailable", "Open the current daily Short from the Approval Queue.")
        if run.day != now.astimezone(PUBLIC_ZONE).date():
            raise YouTubeProblem("public_slot_expired", "The IST approval window closed.")
        if draft.revision != revision:
            raise YouTubeProblem("approval_stale", "Reload the current metadata revision.")
        pending = run.status == "awaiting_approval" and draft.status == PublicationStatus.AWAITING_APPROVAL
        unsent = run.status == "queued" and draft.status == PublicationStatus.APPROVED
        if not (pending or unsent) or session.get(YouTubeUploadRow, str(video_id)):
            raise YouTubeProblem("draft_locked", "The daily draft can no longer be changed.")
        if edit is not None:
            changes = edit.model_dump(exclude_unset=True, exclude={"revision"})
            if changes.keys() - {"title", "description", "hashtags", "category_id"}:
                raise YouTubeProblem("invalid_metadata", "Edit only the title, description, hashtags and category.", 422)
            try:
                metadata = YouTubeMetadata.model_validate(draft.metadata_draft | changes)
            except ValidationError:
                raise YouTubeProblem("invalid_metadata", "Check the title, description, hashtags and category.", 422) from None
            updated = metadata.model_dump(mode="json")
            if updated == draft.metadata_draft:
                return
            compose_description(metadata, draft.references, draft.credits, draft.disclosure)
            review_metadata_edit(engine, config, client, video_id, metadata)
            draft.metadata_draft = updated
            draft.revision += 1
            run.status, run.stage = "awaiting_approval", "awaiting_public_approval"
            draft.status = PublicationStatus.AWAITING_APPROVAL
            audit(session, "daily_metadata_revised", run.id, revision=draft.revision)
        elif regenerate:
            if run.correction:
                raise YouTubeProblem("correction_limit", "The daily visual regeneration has already been used.")
            run.correction = 1
            run.status, run.stage, run.attempts = "queued", "select_media", 0
            run.safety = None
            draft.status = PublicationStatus.SUPERSEDED
            audit(session, "daily_regeneration_requested", run.id, video_id=str(video_id))
        else:
            run.status, run.stage, run.finished_at = "rejected", "rejected", now
            draft.status = PublicationStatus.REJECTED
            audit(session, "daily_draft_rejected", run.id, video_id=str(video_id))
        draft.decision, draft.updated_at = None, now
        run.retry_at, run.error = None, None
        session.commit()


def release(engine, config, client, run_id: UUID, video_id: UUID, clock, progress) -> None:
    oauth = YouTubeOAuth(engine, config, client)
    now = clock()
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        reconcile_expired = (run.dashboard_public and run.release_started_at
                             and run.day != now.astimezone(PUBLIC_ZONE).date())
    if reconcile_expired:
        reconcile(engine, config, client, run_id, video_id, clock)
        with Session(engine) as session:
            run = session.get(AutomationRunRow, str(run_id))
            if run.published_at:
                return
            if now - aware(run.release_started_at) < PROCESSING_WINDOW:
                raise ReleaseWait(now + timedelta(minutes=1), "verifying_public_release")
        raise YouTubeProblem("youtube_release_uncertain", "The upload window closed. Check the existing YouTube receipt.")
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        if run.published_at:
            return
        publication = session.get(YouTubePublicationRow, str(video_id))
        if run.dashboard_public:
            require_direct_approval(run, publication)
        require_release_grant(session, oauth)
        settings = session.get(AutomationSettingsRow, 1)
        require_public_controls(config, settings, one_off=run.trigger == PUBLIC_TEST,
                                dashboard_public=run.dashboard_public)
        require_direct_approval(run, publication)
        upload = session.get(YouTubeUploadRow, str(video_id))
        needs_transfer = not upload or not upload.youtube_video_id
        if needs_transfer:
            now = clock()
            local = now.astimezone(PUBLIC_ZONE)
            earliest = datetime.combine(local.date(), max(time(17), time.fromisoformat(
                settings.publish_time or "17:00"
            )), PUBLIC_ZONE)
            if run.trigger != PUBLIC_TEST and not run.dashboard_public and local.date() == run.day and local < earliest:
                raise ReleaseWait(earliest.astimezone(UTC), "waiting_to_publish")
            if run.release_started_at and now - aware(run.release_started_at) >= PROCESSING_WINDOW:
                raise YouTubeProblem("youtube_release_uncertain", "Reconcile the previous upload in Automation.")
            check_direct_slot(session, run, settings, now)

    if needs_transfer:
        uploads = YouTubeUploads(engine, config, client)
        if run.dashboard_public:
            api = YouTubeData(oauth, EPOCHBYTE)
            reply = api.request("GET", f"{YOUTUBE_API}/channels", params={"part": "id", "mine": "true"})
            check_youtube(reply)
            if [item.get("id") for item in response_json(reply).get("items", [])] != [EPOCHBYTE]:
                raise YouTubeProblem("youtube_channel_mismatch", "The current OAuth grant did not verify EpochByte.")
        progress("uploading_publicly")
        uploads.reserve(video_id, autonomous_id=str(run_id))
        uploads.process(video_id, autonomous_id=str(run_id), clock=clock)

    with publication_lock(config), Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        upload = session.get(YouTubeUploadRow, str(video_id))
        publication = session.get(YouTubePublicationRow, str(video_id))
        if not upload or not upload.youtube_video_id:
            raise YouTubeProblem(upload.last_error if upload and upload.last_error else "youtube_upload_pending",
                                 "The upload has no verified YouTube receipt.",
                                 temporary=publication.status != "failed")
        run.youtube_video_id = upload.youtube_video_id
        session.commit()
        api = YouTubeData(oauth, EPOCHBYTE)
        progress("verifying_public_release")
        item = release_status(api, upload.youtube_video_id, upload.marker)
        now = clock()
        if confirm_release(session, run, publication, upload, item, now):
            return
        if run.release_started_at and now - aware(run.release_started_at) < PROCESSING_WINDOW:
            raise ReleaseWait(now + timedelta(minutes=1), "verifying_public_release")
        raise YouTubeProblem("youtube_release_uncertain", "YouTube has not verified public visibility and successful processing.")


def reconcile(engine, config, client, run_id: UUID, video_id: UUID, clock,
              *, studio_synthetic_video: str | None = None) -> None:
    """Read back existing mutations even while writes are paused."""
    uploads = YouTubeUploads(engine, config, client)
    with publication_lock(config), Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        if run is None or (run.mode != AUTONOMOUS and not run.dashboard_public):
            raise YouTubeProblem("automation_run_missing", "No autonomous run exists for this ID.", 404)
        upload = session.get(YouTubeUploadRow, str(video_id))
        if run.published_at:
            if run.status != "succeeded":
                run.status, run.stage, run.finished_at = "succeeded", "published", clock()
                run.retry_at, run.error = None, None
                session.commit()
            return
        if not upload:
            return
        api = YouTubeData(uploads.oauth, EPOCHBYTE)
        if not upload.youtube_video_id and upload.final_chunk_possible:
            playlist = uploads.oauth.connection(session, EPOCHBYTE).uploads_playlist_id
            publication = session.get(YouTubePublicationRow, str(video_id))
            receipt = api.find_marker(playlist, upload.marker)
            if receipt:
                uploads.save_receipt(session, publication, upload, receipt, reconciled=True)
        if upload.youtube_video_id:
            run.youtube_video_id = upload.youtube_video_id
            session.commit()
            if run.release_started_at:
                item = release_status(api, upload.youtube_video_id, upload.marker)
                publication = session.get(YouTubePublicationRow, str(video_id))
                if confirm_release(session, run, publication, upload, item, clock(),
                                   studio_synthetic_video=studio_synthetic_video):
                    run.status, run.stage, run.finished_at = "succeeded", "published", clock()
                    run.retry_at, run.error = None, None
                    session.commit()
