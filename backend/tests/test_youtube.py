import base64
import hashlib
import json
import logging
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import SecretStr
from sqlalchemy.orm import Session
from uvicorn.logging import AccessFormatter

from app.agents.offline import OfflineResearch
from app.agents.provider import utc_now
from app.core.config import AppConfig
from app.core.youtube_logging import RedactYouTubeUrls
from app.graph.state import RunStatus, WorkflowStage
from app.graph.video_state import VideoState
from app.graph.youtube_review import build_review_graph
from app.main import create_app
from app.models.database import (
    ChannelConfigRow, VideoProductionRow, WorkflowRunRow, YouTubeConnectionRow,
    YouTubeOAuthStateRow, YouTubeUploadRow,
)
from app.schemas.research import Evidence, ResearchMode, ScriptDraft, ScriptVersion, SourceDocument
from app.schemas.settings import ChannelSettings
from app.schemas.video import MediaAsset, MediaCredit, VideoInput, VideoQuality
from app.services import youtube_uploads
from app.services.video_runs import VideoRunner
from app.services.youtube_publications import Publications
from app.tools.youtube import SCOPES

CHANNEL = "UC" + "a" * 22
PLAYLIST = "UU" + "a" * 22
VIDEO = "fakevid1234"
SESSION_URL = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=secret-mock-session"
ADMIN = {"Authorization": "Bearer youtube-test-admin"}
AUTH = "/api/v1/youtube"
VIDEOS = "/api/v1/videos"


class MockGoogle:
    def __init__(self):
        self.refreshes = 0
        self.revoke_calls = 0
        self.exchanges = 0
        self.starts = 0
        self.probes = 0
        self.ranges = []
        self.acknowledged = 0
        self.metadata = None
        self.challenge = None
        self.expired_grant = False
        self.invalid_refresh = False
        self.unauthorized_chunk = False
        self.interrupt_after_first = False
        self.interrupt_probe_once = False
        self.ambiguous_final = False
        self.full_range_without_receipt = False
        self.show_missing = False
        self.quota = False
        self.metadata_calls = 0
        self.session_url = SESSION_URL

    def receipt(self):
        proposed = self.metadata["status"]
        status = {"privacyStatus": proposed["privacyStatus"]}
        if "publishAt" in proposed:
            status["publishAt"] = proposed["publishAt"]
        return {"id": VIDEO, "snippet": {"channelId": CHANNEL, "tags": self.metadata["snippet"]["tags"]}, "status": status}

    def __call__(self, request):
        path, host = request.url.path, request.url.host
        if host == "oauth2.googleapis.com":
            data = parse_qs(request.content.decode())
            if path == "/revoke":
                assert "token" in data and not request.url.query
                self.revoke_calls += 1
                return httpx.Response(200)
            assert path == "/token" and data["client_secret"] == ["private-oauth-secret"]
            if data["grant_type"] == ["refresh_token"]:
                self.refreshes += 1
                assert data["refresh_token"] == ["sensitive-refresh"]
                if self.invalid_refresh:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={
                    "access_token": "renewed-access", "expires_in": 3600, "token_type": "Bearer",
                })
            self.exchanges += 1
            assert data["code"] == ["sensitive-code"]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"][0].encode()).digest())
            assert challenge.decode().rstrip("=") == self.challenge
            return httpx.Response(200, json={
                "access_token": "sensitive-access", "refresh_token": "sensitive-refresh",
                "scope": " ".join(SCOPES), "expires_in": 1 if self.expired_grant else 3600, "token_type": "Bearer",
            })
        if host == "generativelanguage.googleapis.com":
            self.metadata_calls += 1
            payload = json.loads(request.content)
            assert "YouTube Shorts" in payload["systemInstruction"]["parts"][0]["text"]
            copy = json.dumps({"title": "Moon phases from Gemini", "description": "A lamp illustrates lunar phases.", "hashtags": ["Moon", "Science"]})
            return httpx.Response(200, json={
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": copy}]}}],
            })
        assert host == "www.googleapis.com"
        if path == "/youtube/v3/channels":
            assert request.url.params["mine"] == "true"
            return httpx.Response(200, json={"items": [{
                "id": CHANNEL, "contentDetails": {"relatedPlaylists": {"uploads": PLAYLIST}},
            }]})
        if path == "/youtube/v3/playlistItems":
            assert request.url.params["playlistId"] == PLAYLIST
            data = [] if self.show_missing else [{"contentDetails": {"videoId": VIDEO}}]
            return httpx.Response(200, json={"items": data})
        if path == "/youtube/v3/videos":
            return httpx.Response(200, json={"items": [self.receipt()]})
        assert path == "/upload/youtube/v3/videos"
        assert request.headers["authorization"] == (
            "Bearer renewed-access" if self.refreshes else "Bearer sensitive-access"
        )
        if request.method == "POST":
            self.starts += 1
            self.metadata = json.loads(request.content)
            if self.quota:
                return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})
            assert request.url.params["uploadType"] == "resumable"
            return httpx.Response(200, headers={"Location": self.session_url})

        content_range = request.headers["content-range"]
        if content_range.startswith("bytes */"):
            self.probes += 1
            if self.ambiguous_final:
                return httpx.Response(404)
            if self.interrupt_probe_once:
                self.interrupt_probe_once = False
                return httpx.Response(503)
            return httpx.Response(308, headers={"Range": f"bytes=0-{self.acknowledged - 1}"} if self.acknowledged else {})
        if self.unauthorized_chunk:
            self.unauthorized_chunk = False
            return httpx.Response(401)
        self.ranges.append(content_range)
        size = int(content_range.rsplit("/", 1)[1])
        self.acknowledged += len(request.content)
        if self.interrupt_after_first:
            self.interrupt_after_first = False
            self.interrupt_probe_once = True
            raise httpx.ReadTimeout("mock response lost")
        if self.acknowledged == size:
            if self.ambiguous_final:
                raise httpx.ReadTimeout("mock final receipt lost")
            if self.full_range_without_receipt:
                return httpx.Response(308, headers={"Range": f"bytes=0-{size - 1}"})
            return httpx.Response(201, json=self.receipt())
        return httpx.Response(308, headers={"Range": f"bytes=0-{self.acknowledged - 1}"})


@pytest.fixture
def setup(migrated_database, database_url, tmp_path, monkeypatch):
    configs = AppConfig(
        _env_file=None, database_url=database_url, admin_token=SecretStr("youtube-test-admin"),
        youtube_client_id="mock-client-id", youtube_client_secret=SecretStr("private-oauth-secret"),
        youtube_token_key=SecretStr(Fernet.generate_key().decode()), youtube_uploads_enabled=True,
        youtube_checkpoint_path=tmp_path / "youtube.db", video_output_dir=tmp_path / "videos",
        gemini_api_key=SecretStr("fake-gemini"), gemini_free_tier_confirmed=True,
    )
    google = MockGoogle()
    transport = httpx.MockTransport(google)
    checkpoint_states = {}
    monkeypatch.setattr(VideoRunner, "load", lambda self, video_id, require_artifact=True: checkpoint_states[video_id])
    app = create_app(configs, youtube_transport=transport)
    with TestClient(app, base_url="http://localhost:8000") as client:
        def make_video(contents=b"mock MP4 bytes", mode=ResearchMode.OFFLINE, *, replaces=None, generated=False):
            video_id = uuid4()
            research_id = checkpoint_states[replaces].inputs.research_id if replaces else uuid4()
            directory = configs.video_output_dir / str(video_id)
            directory.mkdir(parents=True)
            path = directory / "autotube.mp4"
            path.write_bytes(contents)
            fixture = OfflineResearch().data
            draft = ScriptDraft.model_validate(fixture["script"])
            evidence = [
                Evidence(**item, evidence_id=f"E{index}")
                for index, item in enumerate(fixture["evidence"]["excerpts"], 1)
            ]
            sources = [SourceDocument.model_validate(item | {
                "url": f"https://science.nasa.gov/moon/{item['source_id']}/",
            }) for item in fixture["sources"]]
            inputs = VideoInput(
                research_id=research_id, mode=mode, title="Lunar phases explained",
                settings=ChannelSettings(niche="Astronomy"), script=ScriptVersion(draft=draft, evidence=evidence),
                sources=sources,
            )
            checkpoint_states[video_id] = VideoState(
                run_id=video_id, inputs=inputs, created_at=utc_now(),
                status=RunStatus.SUCCEEDED, stage=WorkflowStage.CHECK_QUALITY, video_path=path,
                quality=VideoQuality(decoded=True),
                media=[MediaAsset(
                    segment_id="hook", path=path, kind="still", query="moon",
                    credit=MediaCredit(
                        provider="cloudflare" if generated else "nasa",
                        creator="AutoTube" if generated else "NASA SVS",
                        asset_id="test", license_name="AI illustration" if generated else "NASA media guidelines",
                        source_url=None if generated else "https://svs.gsfc.nasa.gov/4720/",
                    ),
                )],
            )
            with Session(app.state.engine) as session:
                channel = session.get(ChannelConfigRow, 1)
                channel.settings = channel.settings | {"daily_api_request_limit": 10}
                if not replaces:
                    session.add(WorkflowRunRow(
                        id=str(research_id), status="succeeded", stage="evaluate_script", research_mode=mode,
                        research_input=inputs.settings.model_dump(mode="json"),
                    ))
                    session.flush()
                session.add(VideoProductionRow(
                    id=str(video_id), research_run_id=str(research_id), status="succeeded", stage="check_quality",
                    input_data=inputs.model_dump(mode="json"), video_path=str(path),
                ))
                session.commit()
            return video_id

        yield client, google, configs, make_video


def authorize(client, google):
    response = client.get(f"{AUTH}/auth", headers=ADMIN, params={"accept_youtube_terms": "true"})
    assert response.status_code == 200, response.text
    assert "HttpOnly" in response.headers["set-cookie"]
    params = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert params["scope"] == [" ".join(SCOPES)]
    assert params["access_type"] == ["offline"]
    assert params["code_challenge_method"] == ["S256"]
    google.challenge = params["code_challenge"][0]
    return {"state": params["state"][0], "code": "sensitive-code"}


def connect(client, google):
    response = client.get(f"{AUTH}/callback", params=authorize(client, google))
    assert response.status_code == 200, response.text
    assert response.json()["channel_id"] == CHANNEL
    assert response.headers["Cache-Control"] == "no-store"


def prepare(client, video_id):
    response = client.post(f"{VIDEOS}/{video_id}/metadata", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def edit(client, video_id, revision, **kwargs):
    return client.patch(f"{VIDEOS}/{video_id}/metadata", headers=ADMIN, json={"revision": revision, **kwargs})


def approve(client, video_id, revision):
    return client.post(f"{VIDEOS}/{video_id}/approve", headers=ADMIN, json={"revision": revision})


def ready_for_upload(client, video_id):
    draft = prepare(client, video_id)
    response = edit(client, video_id, draft["revision"], made_for_kids=False, contains_synthetic_media=False)
    assert response.status_code == 200, response.text
    revision = response.json()["revision"]
    assert approve(client, video_id, revision).status_code == 200
    return revision


def publish(client, video_id, revision, **overrides):
    return client.post(f"{VIDEOS}/{video_id}/publish", headers=ADMIN, json={
        "revision": revision, "channel_id": CHANNEL, "confirm_upload": True, "certify_community_guidelines": True,
        **overrides,
    })


def publication(client, video_id):
    response = client.get(f"{VIDEOS}/{video_id}", headers=ADMIN)
    assert response.status_code == 200
    return response.json()["publication"]


def test_oauth_state_browser_binding_encryption_and_revocation(setup, caplog):
    client, google, config, _ = setup
    caplog.set_level(logging.INFO, logger="httpx")
    assert client.get(f"{AUTH}/auth").status_code == 401
    assert client.get(f"{AUTH}/auth", headers=ADMIN).json()["detail"]["code"] == "youtube_terms_required"
    assert client.get(f"{AUTH}/privacy").json()["youtube_terms"].startswith("https://")
    params = authorize(client, google)
    with Session(client.app.state.engine) as session:
        nonce = session.query(YouTubeOAuthStateRow).one()
        assert nonce.digest != params["state"]
        assert nonce.encrypted_verifier.startswith("gAAAA")

    assert client.get(f"{AUTH}/callback", params=params | {"state": "wrong"}).status_code == 400
    assert google.exchanges == 0
    connect(client, google)
    # A consumed authorization request cannot be replayed.
    assert client.get(f"{AUTH}/callback", params=params).status_code == 400
    with Session(client.app.state.engine) as session:
        encrypted = session.get(YouTubeConnectionRow, 1).encrypted_tokens
        assert "sensitive-access" not in encrypted and "sensitive-refresh" not in encrypted
        payload = Fernet(config.youtube_token_key.get_secret_value()).decrypt(encrypted)
        assert b"sensitive-refresh" in payload
    result = client.post(f"{AUTH}/disconnect", headers=ADMIN)
    assert result.json() == {"connected": False, "revoked_at_google": True}
    assert google.revoke_calls == 1
    assert not client.get(f"{AUTH}/status", headers=ADMIN).json()["connected"]
    assert "sensitive-code" not in caplog.text


def test_approval_interrupt_resumes_and_editing_revokes_approval(setup):
    client, google, config, make_video = setup
    video_id = make_video()
    assert client.get(f"{VIDEOS}/{video_id}/preview").status_code == 401
    preview = client.get(f"{VIDEOS}/{video_id}/preview", headers={**ADMIN, "Range": "bytes=0-3"})
    assert preview.status_code == 206 and preview.content == b"mock"
    draft = prepare(client, video_id)
    assert draft["status"] == "awaiting_approval" and draft["metadata"]["visibility"] == "private"
    assert "NASA SVS" in draft["description_preview"] and "fixture research" in draft["disclosure"]
    assert draft["references"] == []
    assert approve(client, video_id, 1).status_code == 422
    assert publish(client, video_id, 1).json()["detail"]["code"] == "youtube_approval_required"
    with SqliteSaver.from_conn_string(str(config.youtube_checkpoint_path)) as saver:
        graph = build_review_graph().compile(checkpointer=saver)
        configuration = {"configurable": {"thread_id": f"{video_id}:1"}}
        assert graph.get_state(configuration).tasks[0].interrupts[0].value["action"] == "review_youtube_metadata"
    revision = ready_for_upload(client, video_id)
    assert publication(client, video_id)["status"] == "approved"
    with SqliteSaver.from_conn_string(str(config.youtube_checkpoint_path)) as saver:
        assert build_review_graph().compile(checkpointer=saver).get_state(configuration).values["decision"]["approved"]
    updated = edit(client, video_id, revision, title="Updated title")
    assert updated.json()["status"] == "awaiting_approval"
    assert approve(client, video_id, revision).status_code == 409
    rejected = client.post(
        f"{VIDEOS}/{video_id}/reject", headers=ADMIN, json={"revision": updated.json()["revision"]},
    )
    assert rejected.json()["status"] == "rejected"
    assert google.starts == 0


def test_replacement_preserves_editorial_copy_and_invalidates_old_approval(setup):
    client, google, config, make_video = setup
    old_id = make_video(mode=ResearchMode.LIVE)
    draft = prepare(client, old_id)
    revised = edit(
        client, old_id, draft["revision"], title="Reviewed title",
        description="Reviewed description", hashtags=["Reviewed"],
        made_for_kids=False, contains_synthetic_media=False,
    ).json()
    old_revision = revised["revision"]
    assert approve(client, old_id, old_revision).status_code == 200
    new_id = make_video(b"reviewed replacement", ResearchMode.LIVE, replaces=old_id, generated=True)
    with httpx.Client(transport=httpx.MockTransport(google)) as provider:
        service = Publications(client.app.state.engine, config, provider)
        current = service.supersede(old_id, new_id, old_revision)
    assert current.status == "awaiting_approval" and current.revision == old_revision + 1
    assert current.metadata.title == "Reviewed title"
    assert current.metadata.description == "Reviewed description"
    assert current.metadata.hashtags == ["Reviewed"]
    assert current.references == draft["references"]
    assert current.metadata.visibility == "private" and current.metadata.publish_at is None
    assert current.metadata.contains_synthetic_media is True
    assert "FLUX.2 Klein 4B" in current.disclosure
    assert all("NASA SVS" not in credit for credit in current.credits)
    assert publication(client, old_id)["status"] == "superseded"
    assert approve(client, old_id, old_revision).status_code == 409
    for video_id, revision in ((old_id, old_revision), (new_id, current.revision)):
        assert publish(client, video_id, revision).json()["detail"]["code"] == "youtube_approval_required"
    assert google.starts == 0 and google.metadata_calls == 1


def test_private_upload_is_explicit_and_deduplicated_across_productions(setup):
    client, google, _, make_video = setup
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision, confirm_upload=False).status_code == 422
    assert publish(client, video_id, revision, channel_id="UC" + "B" * 22).status_code == 409
    assert google.starts == 0
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["youtube_video_id"] == VIDEO
    assert google.metadata["status"]["privacyStatus"] == "private"
    assert publish(client, video_id, revision).status_code == 200
    same_video = make_video()
    duplicate = publish(client, same_video, ready_for_upload(client, same_video))
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "youtube_duplicate"
    assert google.starts == 1 and len(google.ranges) == 1


def test_expired_access_token_and_interrupted_upload_resume_from_server_range(setup, monkeypatch, caplog):
    client, google, config, make_video = setup
    google.expired_grant = True
    google.interrupt_after_first = True
    monkeypatch.setattr(youtube_uploads, "CHUNK_BYTES", 256 * 1024)
    caplog.set_level(logging.INFO, logger="httpx")
    connect(client, google)
    size = 600_000
    video_id = make_video(b"x" * size)
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "paused"
    with Session(client.app.state.engine) as session:
        row = session.get(YouTubeUploadRow, str(video_id))
        assert row.encrypted_session and "secret-mock-session" not in row.encrypted_session
        assert row.acknowledged_bytes == 0
    app = create_app(config, youtube_transport=httpx.MockTransport(google))
    with TestClient(app, base_url="http://localhost:8000") as reopened:
        assert publish(reopened, video_id, revision).status_code == 202
        outcome = publication(reopened, video_id)
    assert outcome["status"] == "uploaded" and outcome["upload"]["acknowledged_bytes"] == size
    assert google.ranges == [f"bytes 0-262143/{size}", f"bytes 262144-524287/{size}", f"bytes 524288-599999/{size}"]
    assert google.refreshes == google.starts == 1
    assert "secret-mock-session" not in caplog.text


def test_ambiguous_final_upload_reconciles_without_a_second_insert(setup):
    client, google, _, make_video = setup
    google.ambiguous_final = True
    google.show_missing = True
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "needs_reconciliation"
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "needs_reconciliation"
    google.show_missing = False
    assert publish(client, video_id, revision).status_code == 202
    outcome = publication(client, video_id)
    assert outcome["upload"]["youtube_video_id"] == VIDEO
    assert outcome["history"][-1]["event"] == "upload_reconciled"
    assert google.starts == 1 and len(google.ranges) == 1


@pytest.mark.parametrize("resume", [False, True])
def test_full_308_range_without_receipt_reconciles_without_resending(setup, resume):
    client, google, _, make_video = setup
    google.full_range_without_receipt = True
    google.interrupt_after_first = resume
    google.show_missing = True
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    if resume:
        assert publication(client, video_id)["status"] == "paused"
        assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "needs_reconciliation"
    google.show_missing = False
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["youtube_video_id"] == VIDEO
    assert google.starts == 1 and len(google.ranges) == 1


def test_quota_pauses_and_retries_private_upload(setup):
    client, google, _, make_video = setup
    connect(client, google)
    google.quota = True
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["last_error"] == "youtube_quota"
    assert google.ranges == []
    google.quota = False
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "uploaded"


def test_public_and_scheduled_uploads_require_config_and_explicit_permission(setup):
    client, google, _, make_video = setup
    connect(client, google)
    video_id = make_video()
    prepare(client, video_id)
    scheduled = (utc_now() + timedelta(hours=1)).isoformat()
    assert edit(client, video_id, 1, publish_at=scheduled, visibility="public").status_code == 422
    changed = edit(client, video_id, 1, publish_at=scheduled, made_for_kids=False, contains_synthetic_media=True)
    revision = changed.json()["revision"]
    assert approve(client, video_id, revision).status_code == 200
    assert publish(client, video_id, revision, confirm_public=True).json()["detail"]["code"] == "nonprivate_disabled"
    client.app.state.config.youtube_nonprivate_enabled = True
    assert publish(client, video_id, revision).json()["detail"]["code"] == "public_confirmation_required"
    assert google.starts == 0
    assert publish(client, video_id, revision, confirm_public=True).status_code == 202
    assert publication(client, video_id)["status"] == "scheduled"
    assert google.metadata["status"]["containsSyntheticMedia"] is True
    assert google.metadata["status"]["privacyStatus"] == "private"


def test_live_draft_uses_gemini_and_protects_required_provenance(setup):
    client, google, _, make_video = setup
    video_id = make_video(mode=ResearchMode.LIVE)
    draft = prepare(client, video_id)
    assert draft["metadata_source"] == "gemini" and google.metadata_calls == 1
    assert draft["metadata"]["title"] == "Moon phases from Gemini" and len(draft["references"]) == 2
    assert all("science.nasa.gov" in url for url in draft["references"])
    response = edit(client, video_id, 1, description="月" * 2000)
    assert response.status_code == 422 and response.json()["detail"]["code"] == "description_length"
    assert edit(client, video_id, 1, title="<surprise>").status_code == 422


def test_upload_401_refreshes_and_probes_before_retrying_final_chunk(setup):
    client, google, _, make_video = setup
    google.unauthorized_chunk = True
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["status"] == "uploaded"
    assert google.refreshes == google.probes == google.starts == 1
    assert len(google.ranges) == 1


def test_revoked_refresh_token_requires_reconnect_before_resuming(setup):
    client, google, _, make_video = setup
    google.expired_grant = True
    google.invalid_refresh = True
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    report = publication(client, video_id)
    assert report["status"] == "paused" and report["upload"]["last_error"] == "youtube_reconnect"
    assert client.get(f"{AUTH}/status", headers=ADMIN).json()["reauthorization_required"]
    assert publish(client, video_id, revision).status_code == 409
    assert google.starts == 0


@pytest.mark.parametrize("visibility", ["public", "unlisted"])
def test_selected_nonprivate_visibility_is_sent_only_when_enabled(setup, visibility):
    client, google, config, make_video = setup
    connect(client, google)
    video_id = make_video()
    prepare(client, video_id)
    change = edit(client, video_id, 1, visibility=visibility, made_for_kids=False, contains_synthetic_media=False)
    revision = change.json()["revision"]
    assert approve(client, video_id, revision).status_code == 200
    assert publish(client, video_id, revision, confirm_public=True).status_code == 409
    config.youtube_nonprivate_enabled = True
    if visibility == "public":
        assert publish(client, video_id, revision).status_code == 409
    assert google.starts == 0
    assert publish(client, video_id, revision, confirm_public=visibility == "public").status_code == 202
    assert publication(client, video_id)["upload"]["actual_visibility"] == visibility


def test_disabling_uploads_blocks_an_approved_video_before_any_api_transfer(setup):
    client, google, config, make_video = setup
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    config.youtube_uploads_enabled = False
    blocked = publish(client, video_id, revision)
    assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "youtube_uploads_disabled"
    assert google.starts == 0


def test_changed_mp4_cannot_be_uploaded_under_previous_approval(setup):
    client, google, config, make_video = setup
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    (config.video_output_dir / str(video_id) / "autotube.mp4").write_bytes(b"changed since approval")
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["last_error"] == "artifact_changed"
    assert google.starts == 0


def test_disconnect_clears_provider_data_but_keeps_duplicate_reservation(setup):
    client, google, _, make_video = setup
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["youtube_video_id"] == VIDEO
    assert client.post(f"{AUTH}/disconnect", headers=ADMIN).status_code == 200
    wiped = publication(client, video_id)
    assert wiped["status"] == "needs_reconciliation" and wiped["upload"]["youtube_video_id"] is None
    assert VIDEO not in json.dumps(wiped["history"])
    connect(client, google)
    assert publish(client, video_id, revision).status_code == 202
    assert publication(client, video_id)["upload"]["youtube_video_id"] == VIDEO
    assert google.starts == 1


def test_schedule_near_its_release_time_does_not_send_upload_bytes(setup):
    client, google, config, make_video = setup
    config.youtube_nonprivate_enabled = True
    connect(client, google)
    video_id = make_video()
    prepare(client, video_id)
    change = edit(
        client, video_id, 1, publish_at=(utc_now() + timedelta(minutes=3)).isoformat(),
        made_for_kids=False, contains_synthetic_media=False,
    )
    revision = change.json()["revision"]
    assert approve(client, video_id, revision).status_code == 200
    blocked = publish(client, video_id, revision, confirm_public=True)
    assert blocked.json()["detail"]["code"] == "schedule_expired"
    assert google.starts == 0


def test_untrusted_upload_session_location_is_rejected_before_sending_mp4(setup):
    client, google, _, make_video = setup
    google.session_url = "https://untrusted.example/upload/youtube/v3/videos?upload_id=unsafe"
    connect(client, google)
    video_id = make_video()
    revision = ready_for_upload(client, video_id)
    assert publish(client, video_id, revision).status_code == 202
    outcome = publication(client, video_id)
    assert outcome["status"] == "paused" and outcome["upload"]["last_error"] == "youtube_session_invalid"
    assert not google.ranges


def test_access_log_redacts_callback_query_without_breaking_uvicorn_formatter():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "GET", "/api/v1/youtube/callback?code=secret&state=private", "1.1", 200), None,
    )
    assert RedactYouTubeUrls().filter(record)
    output = AccessFormatter("%(client_addr)s %(request_line)s %(status_code)s", use_colors=False).format(record)
    assert "[redacted]" in output and "secret" not in output and "private" not in output


def test_dashboard_preview_binds_bytes_and_revision_and_rejects_superseded_drafts(setup):
    client, _, _, make_video = setup
    source = make_video(b"original approved bytes")
    replacement = make_video(b"replacement reviewed bytes", replaces=source)
    root = "/api/v1/dashboard/approvals"
    assert client.post(f"{VIDEOS}/{source}/metadata", headers=ADMIN).status_code == 200
    path = f"{root}/{source}/preview"
    assert client.get(f"{path}/1").status_code == 401
    context = client.get(f"/api/v1/dashboard/media/{source}", headers=ADMIN)
    assert context.status_code == 200
    assert any(item["status"] == "awaiting_approval" for item in context.json()["review_checkpoints"])
    response = client.get(f"{path}/1", headers=ADMIN | {"Range": "bytes=0-7"})
    assert response.status_code == 206 and response.content == b"original"
    assert client.get(f"{path}/2", headers=ADMIN).status_code == 409
    revised = client.post(f"{root}/{source}/revision", headers=ADMIN, json={
        "revision": 1, "note": "Revise the visuals while preserving the narration.",
    })
    assert revised.status_code == 200 and revised.json()["status"] == "rejected"
    listing = client.get(root, headers=ADMIN).json()
    assert listing[0]["revision_note"] == "Revise the visuals while preserving the narration."
    staged = client.post(f"{root}/{source}/replace", headers=ADMIN, json={
        "revision": 1, "replacement_id": str(replacement),
    })
    assert staged.status_code == 200 and staged.json()["revision"] == 2
    assert client.get(f"{path}/1", headers=ADMIN).status_code == 409
    assert approve(client, source, 1).status_code == 409
    assert client.get(f"{root}/{replacement}/preview/2", headers=ADMIN).content == b"replacement reviewed bytes"
    export = client.app.state.config.video_output_dir / str(replacement) / "autotube.mp4"
    export.write_bytes(b"other bytes")
    assert client.get(f"{root}/{replacement}/preview/2", headers=ADMIN).json()["detail"]["code"] == "artifact_changed"


def test_dashboard_analytics_returns_verified_history_with_zero_and_missing_metrics(setup):
    from app.models.database import AnalyticsSnapshotRow
    from app.schemas.strategy import AnalyticsSnapshot

    client, google, _, make_video = setup
    video = make_video()
    prepare(client, video)
    connect(client, google)
    snapshot = AnalyticsSnapshot(
        id=uuid4(), video_id=video, status="partial", collected_at=utc_now(), visibility="private",
        metrics={"views": 14, "likes": 0}, missing_metrics=["shares"],
    )
    with Session(client.app.state.engine) as session:
        session.add(YouTubeUploadRow(video_id=str(video), channel_id=CHANNEL, artifact_sha256="0" * 64,
                                     marker="mock-receipt", youtube_video_id=VIDEO, actual_visibility="private"))
        session.flush()
        session.add(AnalyticsSnapshotRow(
            id=str(snapshot.id), video_id=str(video), channel_id=CHANNEL,
            collected_at=snapshot.collected_at, result=snapshot.model_dump(mode="json"),
        ))
        session.commit()
    endpoint = "/api/v1/dashboard/analytics"
    assert client.get(endpoint + "/videos", headers=ADMIN).json()[0]["id"] == str(video)
    result = client.get(endpoint, headers=ADMIN, params={"video_id": str(video)}).json()
    assert result["report"]["source"] == "youtube"
    assert result["history"][0]["metrics"] == {"views": 14, "likes": 0}
    assert result["history"][0]["missing_metrics"] == ["shares"]
    assert client.get(endpoint, headers=ADMIN, params={"video_id": str(uuid4())}).json()["history"] == []
