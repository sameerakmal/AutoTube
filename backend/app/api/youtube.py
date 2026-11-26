from collections.abc import Iterator
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select

from app.agents.provider import ResearchProblem
from app.api.dependencies import DatabaseSession, require_admin
from app.models.database import VideoProductionRow, YouTubePublicationRow
from app.schemas.youtube import MetadataEdit, PublicationView, PublishRequest, ReviewDecision, ReviewRequest
from app.services.youtube_oauth import BROWSER_COOKIE, CALLBACK_PATH, STATE_LIFETIME, YouTubeOAuth
from app.services.youtube_publications import Publications, publication_lock
from app.services.youtube_uploads import YouTubeUploads
from app.tools.youtube import YouTubeProblem

router = APIRouter(prefix="/youtube", tags=["youtube"])
videos = APIRouter(prefix="/videos", tags=["videos"], dependencies=[Depends(require_admin)])
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
operator = [Depends(require_admin)]
YOUTUBE_TERMS = "https://www.youtube.com/t/terms"
GOOGLE_PRIVACY = "https://policies.google.com/privacy"


def google_client(transport=None) -> httpx.Client:
    return httpx.Client(
        transport=transport, timeout=httpx.Timeout(30, connect=8), trust_env=False, follow_redirects=False,
    )


def http_client(request: Request) -> Iterator[httpx.Client]:
    with google_client(request.app.state.youtube_transport) as client:
        yield client


GoogleClient = Annotated[httpx.Client, Depends(http_client)]


def oauth(request: Request, client: GoogleClient) -> YouTubeOAuth:
    return YouTubeOAuth(request.app.state.engine, request.app.state.config, client)


def publications(request: Request, client: GoogleClient) -> Publications:
    return Publications(request.app.state.engine, request.app.state.config, client)


OAuth = Annotated[YouTubeOAuth, Depends(oauth)]
PublicationService = Annotated[Publications, Depends(publications)]


@router.get("/privacy")
def privacy() -> dict:
    return {
        "terms": "By using AutoTube's YouTube integration you agree to be bound by the YouTube Terms of Service.",
        "youtube_terms": YOUTUBE_TERMS,
        "google_privacy_policy": GOOGLE_PRIVACY,
        "autotube_privacy": (
            "AutoTube uses YouTube API Services for channel identification, approved uploads and reconciliation. "
            "With optional consent, it reads video performance reports and stores the statistics locally. "
            "Analytics statistics stay in the local workspace and support editorial review. "
            "It stores encrypted Google credentials and upload session URLs, channel identifiers, and upload receipts "
            "in your local database. It sends the approved MP4 and metadata to YouTube. "
            "Disconnect revokes access at Google when available and clears local credentials and provider receipts. "
            "Local approval and upload reservations remain to prevent duplicate uploads. "
            "Local deletion does not remove the published video from YouTube."
        ),
        "google_permissions": "https://myaccount.google.com/permissions",
    }


@router.get("/auth", dependencies=operator)
def authorize(
    response: Response, service: OAuth, accept_youtube_terms: Annotated[bool, Query()] = False,
    analytics: Annotated[bool, Query()] = False,
) -> dict:
    if not accept_youtube_terms:
        raise YouTubeProblem("youtube_terms_required", "Review /api/v1/youtube/privacy before authorizing.", 400)
    url, browser = service.begin(analytics=analytics)
    response.headers.update(NO_STORE)
    response.set_cookie(
        BROWSER_COOKIE, browser, httponly=True, secure=service.config.youtube_redirect_uri.startswith("https://"),
        samesite="lax", path=CALLBACK_PATH, max_age=int(STATE_LIFETIME.total_seconds()),
    )
    return {"authorization_url": url}


@router.get("/callback")
def callback(
    request: Request, service: OAuth, state: str | None = None, code: str | None = None, error: str | None = None,
):
    try:
        with publication_lock(service.config):
            channel = service.connect(state=state, browser=request.cookies.get(BROWSER_COOKIE), code=code, error=error)
        response = JSONResponse(
            {"connected": True, "channel_id": channel, "message": "YouTube connected. Return to AutoTube."},
            headers=NO_STORE,
        )
    except YouTubeProblem as problem:
        response = JSONResponse(
            {"detail": {"code": problem.code, "message": str(problem)}}, status_code=problem.status_code,
            headers=NO_STORE,
        )
    response.delete_cookie(BROWSER_COOKIE, path=CALLBACK_PATH, httponly=True, samesite="lax")
    return response


@router.get("/status", dependencies=operator)
def status(service: OAuth):
    return service.status()


@router.post("/disconnect", dependencies=operator)
def disconnect(service: OAuth):
    with publication_lock(service.config):
        revoked = service.disconnect()
    return {"connected": False, "revoked_at_google": revoked}


@videos.get("")
def list_videos(session: DatabaseSession, limit: Annotated[int, Query(ge=1, le=100)] = 30):
    rows = session.execute(
        select(VideoProductionRow, YouTubePublicationRow.status)
        .outerjoin(YouTubePublicationRow, YouTubePublicationRow.video_id == VideoProductionRow.id)
        .order_by(VideoProductionRow.created_at.desc(), VideoProductionRow.id).limit(limit)
    )
    return [
        {
            "id": row.id, "research_id": row.research_run_id, "title": row.input_data.get("title"),
            "production_status": row.status, "publication_status": status, "created_at": row.created_at,
        }
        for row, status in rows
    ]


@videos.get("/{video_id}")
def video_detail(video_id: UUID, session: DatabaseSession, service: PublicationService):
    row = session.get(VideoProductionRow, str(video_id))
    if row is None:
        raise YouTubeProblem("video_not_found", "No production video exists with this ID.", 404)
    return {
        "id": row.id, "research_id": row.research_run_id, "title": row.input_data.get("title"),
        "production_status": row.status, "publication": service.read(video_id),
        "preview_url": f"/api/v1/videos/{video_id}/preview" if row.video_path else None,
    }


@videos.get("/{video_id}/preview")
def preview(video_id: UUID, service: PublicationService):
    return FileResponse(service.media_path(video_id), media_type="video/mp4", headers=NO_STORE)


@videos.post("/{video_id}/metadata", response_model=PublicationView)
def prepare(video_id: UUID, service: PublicationService) -> PublicationView:
    try:
        return service.prepare(video_id)
    except ResearchProblem as problem:
        raise YouTubeProblem(problem.code, str(problem), 503 if problem.pause else 422) from None


@videos.patch("/{video_id}/metadata", response_model=PublicationView)
def edit(video_id: UUID, edit: MetadataEdit, service: PublicationService) -> PublicationView:
    return service.edit(video_id, edit)


@videos.post("/{video_id}/approve", response_model=PublicationView)
def approve(video_id: UUID, review: ReviewRequest, service: PublicationService) -> PublicationView:
    return service.decide(video_id, ReviewDecision(revision=review.revision, approved=True))


@videos.post("/{video_id}/reject", response_model=PublicationView)
def reject(video_id: UUID, review: ReviewRequest, service: PublicationService) -> PublicationView:
    return service.decide(video_id, ReviewDecision(revision=review.revision, approved=False))


def upload_in_background(engine, config, transport, video_id: UUID) -> None:
    with google_client(transport) as client:
        YouTubeUploads(engine, config, client).process(video_id)


@videos.post(
    "/{video_id}/publish", response_model=PublicationView, status_code=202,
    description=(
        "Uploads the approved revision. Certify that the video follows the "
        "[YouTube Community Guidelines](https://www.youtube.com/howyoutubeworks/policies/community-guidelines/)."
    ),
)
def publish(
    video_id: UUID, authorization: PublishRequest, request: Request, response: Response,
    tasks: BackgroundTasks, client: GoogleClient,
) -> PublicationView:
    engine, config = request.app.state.engine, request.app.state.config
    result, pending = YouTubeUploads(engine, config, client).queue(
        video_id, authorization, private_only=getattr(request.state, "dashboard_authenticated", False),
    )
    if pending:
        tasks.add_task(upload_in_background, engine, config, request.app.state.youtube_transport, video_id)
    else:
        response.status_code = 200
    return result
