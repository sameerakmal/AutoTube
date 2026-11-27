import sqlite3
from contextlib import closing
from datetime import UTC
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from sqlalchemy import func, select

from app.agents.provider import ResearchProblem, utc_now
from app.agents.routing import provider_availability
from app.api.dashboard_auth import NO_STORE
from app.api.dependencies import DatabaseSession, require_admin
from app.api.youtube import OAuth, PublicationService, authorize, google_client
from app.graph.state import RunStatus
from app.models.database import (
    AnalyticsSnapshotRow, AutomationRunRow, DashboardRevisionRequestRow, ModelUsageRow, StrategyRunRow,
    VideoProductionRow, WorkflowRunRow, YouTubeConnectionRow, YouTubePublicationRow, YouTubeUploadRow,
)
from app.schemas.strategy import AnalyticsSnapshot
from app.schemas.youtube import MetadataEdit, PublicationStatus, ReviewDecision, ReviewRequest
from app.services import autonomous_release, dashboard_jobs
from app.services.analytics_reports import performance_report
from app.services.automation import Schedule
from app.services.publishing_controls import AUTONOMOUS, EPOCHBYTE, PUBLIC_ZONE, autonomous_run
from app.services.research_runs import ResearchRunner, model_usage, read_channel_settings, workspace_lock
from app.services.strategies import decide_strategy, propose_strategy, strategy_view
from app.services.video_runs import VideoRunner
from app.services.youtube_analytics import MAX_SNAPSHOT_AGE, YouTubeAnalytics
from app.services.youtube_publications import fingerprint, publication_lock, publication_row, safe_artifact
from app.services.youtube_uploads import direct_package
from app.tools.cloudflare_images import DAILY_LIMIT, RESERVATION
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YOUTUBE_API, YouTubeProblem

router = APIRouter(prefix="/dashboard", tags=["dashboard"], dependencies=[Depends(require_admin)])
Page = Annotated[int, Query(ge=0, le=10000)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]


class Generate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    topic: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None
    strategy_id: UUID | None = None


class RevisionRequest(ReviewRequest):
    note: Note


class Replacement(ReviewRequest):
    replacement_id: UUID


class DailyApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    confirm_public: StrictBool
    certify_community_guidelines: StrictBool


class StrategyDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recommendation_index: int | None = Field(ge=0, strict=True)
    note: Note


def iso(value):
    return value.replace(tzinfo=value.tzinfo or UTC).isoformat()


def workflow(row: WorkflowRunRow) -> dict:
    return {
        "id": row.id, "status": row.status, "stage": row.stage, "topic": row.selected_topic or row.manual_topic,
        "mode": row.research_mode, "created_at": iso(row.created_at), "updated_at": iso(row.updated_at),
        "managed": row.dashboard_managed, "dispatch_error": row.dashboard_error,
    }


def cloudflare_quota(config, day: str) -> tuple[float | None, bool]:
    if not config.cloudflare_account_id or not config.cloudflare_usage_path.is_file():
        return (0 if config.cloudflare_account_id else None), False
    try:
        with closing(sqlite3.connect(f"{config.cloudflare_usage_path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            total, blocked = db.execute(
                """SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0),
                          COALESCE(MAX(status IN (401, 402, 403, 429)
                                       OR (status = 200 AND actual IS NULL)), 0)
                   FROM image_requests WHERE account = ? AND utc_day = ?""",
                (config.cloudflare_account_id.lower(), day),
            ).fetchone()
        return total / 1000, bool(blocked or total + RESERVATION * 1000 > DAILY_LIMIT * 1000)
    except sqlite3.Error:
        return None, False


@router.get("/settings")
def settings(request: Request, session: DatabaseSession, oauth: OAuth):
    config = request.app.state.config
    channel = read_channel_settings(session)
    day = utc_now().date()
    usage = session.get(ModelUsageRow, day)
    neurons, blocked = cloudflare_quota(config, day.isoformat())
    cloudflare_enabled = bool(config.cloudflare_account_id and config.cloudflare_api_token
                              and config.cloudflare_workers_free_confirmed)
    return {
        "database": "ready",
        "providers": {
            **provider_availability(config),
            "cloudflare": ("blocked_today" if blocked else "configured") if cloudflare_enabled else "unavailable",
        },
        "youtube": oauth.status(),
        "quota": {"day": day, "used": usage.requests if usage else 0, "limit": channel.daily_api_request_limit,
                  "neurons": neurons, "neuron_limit": DAILY_LIMIT},
        "channel": {"name": channel.channel_name, "timezone": channel.timezone,
                    "daily_video_count": channel.daily_video_count, "daily_budget_inr": channel.daily_budget_inr,
                    "approval_mode": channel.approval_mode, "visibility": channel.visibility},
    }


class PublishingConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept_youtube_terms: StrictBool
    analytics: StrictBool = False


@router.post("/automation/youtube/connect")
def connect_automation_youtube(body: PublishingConnection, response: Response, oauth: OAuth):
    if oauth.config.youtube_channel_id != EPOCHBYTE:
        raise YouTubeProblem("youtube_channel_mismatch", "Configure the EpochByte channel before connecting.")
    return authorize(response, oauth, accept_youtube_terms=body.accept_youtube_terms,
                     analytics=body.analytics)


@router.get("/automation")
def automation(request: Request, session: DatabaseSession):
    return request.app.state.scheduler.snapshot(session)


@router.put("/automation", status_code=204)
def configure_automation(body: Schedule, request: Request):
    request.app.state.scheduler.configure(body)


@router.post("/automation/run", status_code=202)
def trigger_automation(request: Request):
    return {"id": request.app.state.scheduler.trigger()}


@router.post("/automation/{run_id}/recover", status_code=202)
def recover_automation(run_id: UUID, request: Request):
    request.app.state.scheduler.recover(run_id)
    return {"id": run_id}


class EmergencyControl(BaseModel):
    stop: StrictBool


@router.put("/automation/emergency", status_code=204)
def automation_emergency(body: EmergencyControl, request: Request):
    request.app.state.scheduler.emergency(body.stop)


@router.post("/automation/{run_id}/reconcile", status_code=204)
def reconcile_automation(run_id: UUID, request: Request):
    request.app.state.scheduler.reconcile(run_id)


@router.get("/overview")
def overview(session: DatabaseSession):
    generated = session.scalar(select(func.count()).select_from(VideoProductionRow).where(
        VideoProductionRow.status == RunStatus.SUCCEEDED,
    ))
    uploaded = session.scalar(select(func.count()).select_from(YouTubeUploadRow).where(
        YouTubeUploadRow.youtube_video_id.is_not(None),
    ))
    pending = session.scalar(select(func.count()).select_from(YouTubePublicationRow).where(
        YouTubePublicationRow.status == PublicationStatus.AWAITING_APPROVAL,
    ))
    recent = [workflow(row) for row in session.scalars(select(WorkflowRunRow)
              .order_by(WorkflowRunRow.updated_at.desc(), WorkflowRunRow.id).limit(8))]
    productions = session.scalars(select(VideoProductionRow)
                                  .order_by(VideoProductionRow.updated_at.desc(), VideoProductionRow.id).limit(8))
    activity = [dict(item, kind="research") for item in recent] + [
        {"id": row.id, "research_id": row.research_run_id, "kind": "production", "status": row.status,
         "stage": row.stage, "updated_at": iso(row.updated_at), "topic": row.input_data.get("title")}
        for row in productions
    ]
    return {"generated": generated, "uploaded": uploaded, "pending": pending,
            "latest": max(activity, key=lambda item: item["updated_at"]) if activity else None,
            "activity": sorted(activity, key=lambda item: item["updated_at"], reverse=True)[:8]}


@router.get("/runs")
def runs(session: DatabaseSession, page: Page = 0):
    return [workflow(row) for row in session.scalars(select(WorkflowRunRow)
            .order_by(WorkflowRunRow.created_at.desc(), WorkflowRunRow.id).offset(page * 30).limit(30))]


def checkpoints(path: Path, thread_id: str, *, review: bool = False) -> list[dict]:
    if not path.is_file():
        return []
    with SqliteSaver.from_conn_string(str(path)) as saver:
        records = list(saver.list({"configurable": {"thread_id": thread_id}}, limit=40))
    entries = []
    for record in reversed(records):
        snapshot = record.checkpoint
        values = snapshot["channel_values"]
        state = values.get("data")
        if review and "video_id" in values:
            decision = values.get("decision")
            state = {"stage": "approval", "status": (
                "approved" if decision["approved"] else "rejected"
            ) if decision else "awaiting_approval"}
        if state is not None:
            entries.append({
                "id": snapshot["id"], "timestamp": snapshot["ts"], "step": record.metadata.get("step"),
                "stage": state["stage"], "status": state["status"],
                "next": [key.removeprefix("branch:to:") for key in values if key.startswith("branch:to:")],
            })
    return entries


def view_video(request: Request, row: VideoProductionRow, publication, upload) -> dict:
    state = None
    try:
        state = VideoRunner(request.app.state.engine, request.app.state.config).load(UUID(row.id), require_artifact=False)
    except VideoProblem:
        pass
    has_video = bool(row.video_path and row.status == RunStatus.SUCCEEDED)
    if has_video:
        try:
            safe_artifact(request.app.state.config, UUID(row.id), row.video_path)
        except (OSError, YouTubeProblem):
            has_video = False
    return {
        "id": row.id, "research_id": row.research_run_id,
        "title": publication.metadata_draft["title"] if publication else row.input_data.get("title"),
        "status": row.status, "stage": row.stage, "created_at": iso(row.created_at),
        "preview_url": f"/api/v1/videos/{row.id}/preview" if has_video else None,
        "thumbnail_url": f"/api/v1/dashboard/media/{row.id}/visuals/0" if state and state.media and state.media[0].kind == "still" else None,
        "duration": state.quality.duration_seconds if state and state.quality else None,
        "publication_status": publication.status if publication else None,
        "revision": publication.revision if publication else None,
        "youtube_id": upload.youtube_video_id if upload else None,
        "visibility": upload.actual_visibility if upload else None,
    }


@router.get("/runs/{run_id}")
def run_detail(run_id: UUID, request: Request, session: DatabaseSession):
    row = session.get(WorkflowRunRow, str(run_id))
    if row is None:
        raise YouTubeProblem("unknown_run", "No workflow exists with that ID.", 404)
    config = request.app.state.config
    state = None
    unavailable = None
    try:
        state = ResearchRunner(request.app.state.engine, config).load_state(session, row)
    except ResearchProblem as problem:
        unavailable = str(problem)
    productions = []
    query = (select(VideoProductionRow, YouTubePublicationRow, YouTubeUploadRow)
             .outerjoin(YouTubePublicationRow, YouTubePublicationRow.video_id == VideoProductionRow.id)
             .outerjoin(YouTubeUploadRow, YouTubeUploadRow.video_id == VideoProductionRow.id)
             .where(VideoProductionRow.research_run_id == row.id).order_by(VideoProductionRow.created_at.desc()))
    for video, publication, upload in session.execute(query):
        productions.append(view_video(request, video, publication, upload))
    scheduled = session.get(AutomationRunRow, row.id)
    busy = request.app.state.dashboard_jobs.active(row.id)
    primary_id = str(dashboard_jobs.production_id(run_id))
    primary = next((video for video in productions if video["id"] == primary_id), None)
    handoff_required = row.dashboard_managed and row.status == RunStatus.SUCCEEDED and (
        primary is None or (not primary["publication_status"] and primary["status"] not in {
            RunStatus.FAILED, RunStatus.CANCELLED,
        })
    )
    retryable = row.dashboard_error is None or row.dashboard_error["retryable"]
    return workflow(row) | {
        "busy": busy, "unavailable": unavailable,
        "resumable": bool(not scheduled and not busy and not unavailable and retryable and (
            dashboard_jobs.resumable(row.status) or handoff_required
        )),
        "checkpoints": checkpoints(config.research_checkpoint_path, row.id),
        "retries": state.retries if state else {},
        "errors": state.errors if state else ([row.research_error] if row.research_error else []),
        "decision": state.selected_topic.selection_reason if state and state.selected_topic else None,
        "scripts": state.script_versions if state else [], "notes": state.research_notes if state else [],
        "sources": [{"id": source.source_id, "title": source.title, "url": source.url,
                     "retrieved_at": source.retrieved_at} for source in state.sources] if state else [],
        "strategy": state.strategy if state else None, "videos": productions,
    }


def queue(request: Request, tasks: BackgroundTasks, key: str, function, *args) -> None:
    jobs = request.app.state.dashboard_jobs
    if jobs.reserve(key):
        tasks.add_task(jobs.run, key, function, *args)


@router.post("/runs", status_code=202)
def generate(body: Generate, request: Request, tasks: BackgroundTasks, session: DatabaseSession):
    state = request.app.state
    run_id = dashboard_jobs.start(state.engine, state.config, body.request_id, body.topic, body.strategy_id)
    row = session.get(WorkflowRunRow, str(run_id))
    if row.status == RunStatus.QUEUED:
        queue(request, tasks, str(run_id), dashboard_jobs.execute, state.engine, state.config, state.youtube_transport, run_id)
    return {"id": run_id}


@router.post("/runs/{run_id}/resume", status_code=202)
def resume(run_id: UUID, request: Request, tasks: BackgroundTasks, session: DatabaseSession):
    if session.get(AutomationRunRow, str(run_id)):
        request.app.state.scheduler.recover(run_id)
        return {"id": run_id}
    detail = run_detail(run_id, request, session)
    if not (detail["busy"] or detail["resumable"]):
        raise YouTubeProblem("resume_unavailable", "This workflow cannot resume from its current state.", 409)
    state = request.app.state
    function = dashboard_jobs.execute if detail["managed"] else dashboard_jobs.resume_research
    queue(request, tasks, str(run_id), function, state.engine, state.config, state.youtube_transport, run_id)
    return {"id": run_id}


@router.get("/library")
def library(request: Request, session: DatabaseSession, page: Page = 0, uploaded: bool = False):
    query = select(VideoProductionRow, YouTubePublicationRow, YouTubeUploadRow)
    query = query.outerjoin(YouTubePublicationRow, YouTubePublicationRow.video_id == VideoProductionRow.id).outerjoin(
        YouTubeUploadRow, YouTubeUploadRow.video_id == VideoProductionRow.id,
    )
    if uploaded:
        query = query.where(YouTubeUploadRow.youtube_video_id.is_not(None))
    rows = session.execute(query.order_by(VideoProductionRow.created_at.desc(), VideoProductionRow.id)
                           .offset(page * 24).limit(24))
    return [view_video(request, row, publication, upload) for row, publication, upload in rows]


def media_state(request: Request, video_id: UUID):
    return VideoRunner(request.app.state.engine, request.app.state.config).load(video_id, require_artifact=False)


def local_media(request: Request, path: Path, media_type: str):
    root = request.app.state.config.video_output_dir.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise YouTubeProblem("media_missing", "This media file is unavailable.", 404)
    return FileResponse(resolved, media_type=media_type, headers=NO_STORE | {"X-Content-Type-Options": "nosniff"})


@router.get("/media/{video_id}")
def video_context(video_id: UUID, request: Request, session: DatabaseSession):
    state = media_state(request, video_id)
    row = VideoRunner.row(session, video_id)
    publication = session.get(YouTubePublicationRow, str(video_id))
    upload = session.get(YouTubeUploadRow, str(video_id))
    config = request.app.state.config
    jobs = request.app.state.dashboard_jobs
    review_history = checkpoints(
        config.youtube_checkpoint_path, f"{video_id}:{publication.review_round}", review=True,
    ) if publication else []
    owner = autonomous_run(session, str(video_id))
    return view_video(request, row, publication, upload) | {
        "daily_public": bool(owner and owner.dashboard_public),
        "review_checkpoints": review_history,
        "busy": jobs.active(str(video_id)) or jobs.active(str(state.inputs.research_id)),
        "resumable": dashboard_jobs.resumable(state.status),
        "retries": state.retries,
        "errors": state.errors or ([row.last_error] if row.last_error else []), "next": state.next_stage,
        "checkpoints": checkpoints(request.app.state.config.video_checkpoint_path, str(video_id)),
        "script": state.inputs.script,
        "narration": {"engine": state.narration.engine, "voice": state.narration.voice,
                      "seconds": state.narration.seconds, "url": f"/api/v1/dashboard/media/{video_id}/narration"}
                     if state.narration else None,
        "visuals": [
            {"segment": asset.segment_id, "kind": asset.kind, "provider": asset.credit.provider,
             "title": asset.credit.title, "url": f"/api/v1/dashboard/media/{video_id}/visuals/{index}"}
            for index, asset in enumerate(state.media)
        ],
    }


@router.get("/media/{video_id}/narration")
def narration(video_id: UUID, request: Request):
    state = media_state(request, video_id)
    if not state.narration:
        raise YouTubeProblem("media_missing", "Narration is unavailable.", 404)
    return local_media(request, state.narration.path, "audio/wav")


@router.get("/media/{video_id}/visuals/{index}")
def visual(video_id: UUID, index: int, request: Request):
    assets = media_state(request, video_id).media
    if not 0 <= index < len(assets):
        raise YouTubeProblem("media_missing", "This visual is unavailable.", 404)
    asset = assets[index]
    formats = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".mp4": "video/mp4", ".webm": "video/webm"}
    content_type = formats.get(asset.path.suffix.lower())
    if content_type is None:
        raise YouTubeProblem("media_missing", "This visual format cannot be previewed.", 404)
    return local_media(request, asset.path, content_type)


@router.post("/media/{video_id}/resume", status_code=202)
def resume_video(video_id: UUID, request: Request, tasks: BackgroundTasks, session: DatabaseSession):
    state = media_state(request, video_id)
    if not dashboard_jobs.resumable(state.status):
        raise YouTubeProblem("resume_unavailable", "This production cannot resume from its current state.", 409)
    application = request.app.state
    research_id = state.inputs.research_id
    owner = session.get(AutomationRunRow, str(research_id))
    if owner and (owner.dashboard_public or video_id == dashboard_jobs.production_id(research_id)):
        if owner.dashboard_public and autonomous_release.release_video_id(session, research_id) != video_id:
            raise YouTubeProblem("draft_locked", "A superseded production cannot be restarted.")
        application.scheduler.recover(research_id)
        return {"id": video_id}
    if application.dashboard_jobs.active(str(research_id)):
        raise YouTubeProblem("active_run", "The parent workflow is currently active.", 409)
    if video_id == dashboard_jobs.production_id(research_id):
        queue(request, tasks, str(research_id), dashboard_jobs.execute,
              application.engine, application.config, application.youtube_transport, research_id)
    else:
        queue(request, tasks, str(video_id), dashboard_jobs.resume_video, application.engine, application.config, video_id)
    return {"id": video_id}


@router.get("/approvals")
def approvals(session: DatabaseSession, page: Page = 0):
    rows = session.execute(select(YouTubePublicationRow, DashboardRevisionRequestRow, AutomationRunRow)
        .join(VideoProductionRow, VideoProductionRow.id == YouTubePublicationRow.video_id)
        .outerjoin(AutomationRunRow, AutomationRunRow.id == VideoProductionRow.research_run_id)
        .where(AutomationRunRow.mode.is_(None) | (AutomationRunRow.mode != AUTONOMOUS))
        .outerjoin(DashboardRevisionRequestRow,
                   (DashboardRevisionRequestRow.video_id == YouTubePublicationRow.video_id)
                   & (DashboardRevisionRequestRow.revision == YouTubePublicationRow.revision))
        .order_by((YouTubePublicationRow.status != PublicationStatus.AWAITING_APPROVAL),
                  YouTubePublicationRow.updated_at.desc(), YouTubePublicationRow.video_id).offset(page * 30).limit(30))
    return [{"video_id": row.video_id, "revision": row.revision, "status": review_status(row, run),
             "title": row.metadata_draft["title"], "updated_at": iso(row.updated_at),
             "revision_note": revision.note if revision else None} for row, revision, run in rows]


def review_status(draft, run) -> str:
    if run and run.dashboard_public and draft.status != PublicationStatus.SUPERSEDED:
        if run.published_at:
            return "published"
        if run.status in {"failed", "paused"}:
            return run.status
        if run.stage in {"uploading_publicly", "verifying_public_release"}:
            return "uploading"
    return draft.status


@router.get("/approvals/{video_id}/preview/{revision}")
def approval_preview(video_id: UUID, revision: int, service: PublicationService, session: DatabaseSession):
    with publication_lock(service.config):
        row = publication_row(session, video_id)
        if row.revision != revision or row.status == PublicationStatus.SUPERSEDED:
            raise YouTubeProblem("approval_stale", "Reload the current draft revision.")
        path = service.media_path(video_id)
        if fingerprint(path) != (row.artifact_sha256, row.size_bytes):
            raise YouTubeProblem("artifact_changed", "The video changed after review preparation.")
        return FileResponse(path, media_type="video/mp4", headers=NO_STORE)


@router.get("/approvals/{video_id}/daily")
def daily_review(video_id: UUID, request: Request, session: DatabaseSession):
    run = autonomous_run(session, str(video_id))
    if not run or not run.dashboard_public:
        return None
    application = request.app.state
    draft = publication_row(session, video_id)
    upload = session.get(YouTubeUploadRow, str(video_id))
    video = VideoRunner(application.engine, application.config).load(video_id, require_artifact=False)
    current = autonomous_release.release_video_id(session, UUID(run.id))
    now = application.scheduler.clock()
    active = current == video_id and run.day == now.astimezone(PUBLIC_ZONE).date() and not upload
    reviewable = active and run.status == "awaiting_approval" and draft.status == PublicationStatus.AWAITING_APPROVAL
    safety = run.safety if current == video_id else None
    usage = []
    for run_id in {run.id, draft.video_id, str(dashboard_jobs.production_id(UUID(run.id)))}:
        usage.extend(model_usage(session, run_id).values())
    config = application.config
    neurons = None
    if config.cloudflare_account_id and config.cloudflare_usage_path.is_file():
        try:
            with closing(sqlite3.connect(f"{config.cloudflare_usage_path.resolve().as_uri()}?mode=ro", uri=True)) as ledger:
                total, = ledger.execute(
                    "SELECT COALESCE(SUM(COALESCE(actual, reserved)), 0) FROM image_requests WHERE account = ? AND run_id = ?",
                    (config.cloudflare_account_id.lower(), str(dashboard_jobs.production_id(UUID(run.id)))),
                ).fetchone()
                neurons = total / 1000
        except sqlite3.Error:
            pass
    return direct_package(draft) | {
        "status": review_status(draft, run),
        "reviewable": reviewable,
        "editable": reviewable or (active and run.status == "queued" and draft.status == PublicationStatus.APPROVED),
        "can_regenerate": reviewable and run.correction == 0,
        "replacement_id": str(current) if current != video_id and session.get(YouTubePublicationRow, str(current)) else None,
        "day": run.day, "safety": safety,
        "error": run.error if current == video_id else None,
        "verification": upload.last_error if upload and (upload.last_error or "").endswith("_readback_missing")
                        else "verified" if run.published_at and current == video_id else None,
        "youtube_url": f"https://www.youtube.com/shorts/{upload.youtube_video_id}" if upload and upload.youtube_video_id else None,
        "factual": video.inputs.script.evaluation,
        "quality": video.quality.model_dump() | {"passed": video.quality.passed} if video.quality else None,
        "sources": [{"title": source.title, "url": source.url} for source in video.inputs.sources],
        "usage": {"model_requests": sum(entry.requests for entry in usage),
                  "model_tokens": sum(entry.input_tokens + entry.output_tokens for entry in usage),
                  "cloudflare_neurons": neurons, "estimated_paid_cost_inr": 0},
    }


@router.post("/approvals/{video_id}/daily/approve", status_code=202)
def approve_daily(video_id: UUID, body: DailyApproval, request: Request, session: DatabaseSession):
    run = autonomous_run(session, str(video_id))
    if not run or not run.dashboard_public:
        raise YouTubeProblem("public_short_unavailable", "Open the current daily Short from the Approval Queue.", 404)
    if not body.confirm_public or not body.certify_community_guidelines:
        raise YouTubeProblem("public_confirmation_required", "Confirm the exact public upload and certify compliance.")
    application = request.app.state
    autonomous_release.approve(application.engine, application.config, UUID(run.id), video_id,
                               body.approval_sha256, application.scheduler.clock(), dashboard=True)
    application.scheduler.wake.set()
    return {"status": "approved"}


@router.patch("/approvals/{video_id}/daily/metadata", status_code=204)
def edit_daily(video_id: UUID, body: MetadataEdit, request: Request):
    application = request.app.state
    with google_client(application.youtube_transport) as client:
        autonomous_release.review_draft(application.engine, application.config, client, video_id, body.revision,
                                        application.scheduler.clock(), edit=body)


@router.post("/approvals/{video_id}/daily/{action}", status_code=204)
def decide_daily(video_id: UUID, action: Literal["reject", "regenerate"], body: ReviewRequest, request: Request):
    application = request.app.state
    autonomous_release.review_draft(application.engine, application.config, None, video_id, body.revision,
                                    application.scheduler.clock(), regenerate=action == "regenerate")
    application.scheduler.wake.set()


@router.get("/approvals/{video_id}/revisions")
def revision_requests(video_id: UUID, session: DatabaseSession):
    rows = session.scalars(select(DashboardRevisionRequestRow)
                           .where(DashboardRevisionRequestRow.video_id == str(video_id))
                           .order_by(DashboardRevisionRequestRow.revision.desc()))
    return [{"revision": row.revision, "note": row.note, "created_at": iso(row.created_at)} for row in rows]


@router.post("/approvals/{video_id}/revision")
def request_revision(video_id: UUID, body: RevisionRequest, service: PublicationService):
    return service.decide(video_id, ReviewDecision(revision=body.revision, approved=False), revision_note=body.note)


@router.post("/approvals/{video_id}/rerender", status_code=202)
def rerender(video_id: UUID, body: ReviewRequest, request: Request, tasks: BackgroundTasks,
             service: PublicationService, session: DatabaseSession):
    replacement_id = dashboard_jobs.rerender_id(video_id, body.revision)
    with publication_lock(service.config):
        if autonomous_run(session, str(video_id)):
            raise YouTubeProblem("draft_locked", "Use the daily Approval Queue to regenerate this draft.")
        row = publication_row(session, video_id)
        if row.revision != body.revision or row.status not in {
            PublicationStatus.AWAITING_APPROVAL, PublicationStatus.APPROVED, PublicationStatus.REJECTED,
        } or session.get(YouTubeUploadRow, row.video_id):
            raise YouTubeProblem("draft_locked", "Only the current unreserved revision can be rerendered.")
        runner = VideoRunner(service.engine, service.config)
        if session.get(VideoProductionRow, str(replacement_id)) is None:
            runner.create_visual_rerender(video_id, run_id=replacement_id)
    queue(request, tasks, str(replacement_id), dashboard_jobs.resume_video, service.engine, service.config, replacement_id)
    return {"id": replacement_id}


@router.post("/approvals/{video_id}/replace")
def replace(video_id: UUID, body: Replacement, service: PublicationService):
    return service.supersede(video_id, body.replacement_id, body.revision)


@router.get("/analytics")
def analytics(request: Request, session: DatabaseSession, video_id: UUID | None = None):
    state = request.app.state
    report = performance_report(state.engine, state.config)
    history = []
    connection = session.get(YouTubeConnectionRow, 1)
    if video_id and connection and connection.encrypted_tokens and (
        not state.config.youtube_channel_id or state.config.youtube_channel_id == connection.channel_id
    ):
        rows = session.scalars(select(AnalyticsSnapshotRow)
            .join(YouTubeUploadRow, YouTubeUploadRow.video_id == AnalyticsSnapshotRow.video_id)
            .where(AnalyticsSnapshotRow.channel_id == connection.channel_id,
                   AnalyticsSnapshotRow.video_id == str(video_id),
                   YouTubeUploadRow.channel_id == connection.channel_id,
                   YouTubeUploadRow.youtube_video_id.is_not(None),
                   AnalyticsSnapshotRow.collected_at > utc_now() - MAX_SNAPSHOT_AGE)
            .order_by(AnalyticsSnapshotRow.collected_at.desc()).limit(100))
        history = [AnalyticsSnapshot.model_validate(row.result) for row in rows]
    return {"report": report, "history": list(reversed(history))}


@router.get("/analytics/videos")
def analytics_videos(request: Request, session: DatabaseSession):
    connection = session.get(YouTubeConnectionRow, 1)
    expected = request.app.state.config.youtube_channel_id
    if not connection or not connection.encrypted_tokens or (expected and expected != connection.channel_id):
        return []
    rows = session.execute(select(VideoProductionRow.id, YouTubePublicationRow.metadata_draft)
        .join(YouTubeUploadRow, YouTubeUploadRow.video_id == VideoProductionRow.id)
        .join(YouTubePublicationRow, YouTubePublicationRow.video_id == VideoProductionRow.id)
        .where(YouTubeUploadRow.channel_id == connection.channel_id, YouTubeUploadRow.youtube_video_id.is_not(None))
        .order_by(VideoProductionRow.created_at.desc()).limit(100))
    return [{"id": video_id, "title": metadata["title"]} for video_id, metadata in rows]


@router.post("/analytics/{video_id}/collect")
def collect(video_id: UUID, oauth: OAuth):
    return YouTubeAnalytics(oauth).collect(video_id)


@router.post("/media/{video_id}/processing")
def remote_processing(video_id: UUID, session: DatabaseSession, oauth: OAuth):
    upload = session.get(YouTubeUploadRow, str(video_id))
    if upload is None or not upload.youtube_video_id:
        raise YouTubeProblem("upload_required", "This video has no verified YouTube upload.", 404)
    with publication_lock(oauth.config):
        oauth.connection(session, upload.channel_id)
        body = YouTubeAnalytics(oauth).request(upload.channel_id, f"{YOUTUBE_API}/videos", {
            "part": "snippet,status,processingDetails", "id": upload.youtube_video_id,
        })
    items = body.get("items")
    if not isinstance(items, list):
        raise YouTubeProblem("youtube_invalid_response", "YouTube returned invalid processing details.", 502)
    item = next((item for item in items if isinstance(item, dict) and item.get("id") == upload.youtube_video_id
                 and isinstance(item.get("snippet"), dict) and item["snippet"].get("channelId") == upload.channel_id), {})
    if not item:
        raise YouTubeProblem("youtube_video_unavailable", "YouTube processing details are unavailable for this video.", 404)
    return {"processing": item.get("processingDetails", {}).get("processingStatus"),
            "upload_status": item.get("status", {}).get("uploadStatus"),
            "visibility": item.get("status", {}).get("privacyStatus")}


@router.get("/strategies")
def strategies(session: DatabaseSession, page: Page = 0, approved: bool = False):
    query = select(StrategyRunRow)
    if approved:
        query = query.where(StrategyRunRow.decision["recommendation_index"].as_integer().is_not(None))
    rows = list(session.scalars(query.order_by(StrategyRunRow.created_at.desc(), StrategyRunRow.id)
                               .offset(page * 15).limit(15)))
    applied = {row.id: [] for row in rows}
    if rows:
        referenced_id = WorkflowRunRow.strategy["strategy_id"].as_string()
        for run in session.scalars(select(WorkflowRunRow).where(referenced_id.in_(applied))
                                   .order_by(WorkflowRunRow.created_at.desc())):
            applied[run.strategy["strategy_id"]].append(workflow(run))
    return [strategy_view(session, row).model_dump(mode="json") | {"applied": applied[row.id]} for row in rows]


@router.post("/strategies", status_code=201)
def draft_strategy(request: Request):
    state = request.app.state
    with (
        workspace_lock(dashboard_jobs.dispatch_path(state.config).with_suffix(".dashboard-strategy")),
        google_client(state.youtube_transport) as client,
    ):
        return propose_strategy(state.engine, state.config, client)


@router.post("/strategies/{strategy_id}/decision")
def strategy_decision(strategy_id: UUID, body: StrategyDecision, request: Request):
    return decide_strategy(request.app.state.engine, strategy_id, body.recommendation_index, body.note)
