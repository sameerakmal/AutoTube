import os
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents.offline import OfflineResearch
from app.agents.provider import ModelTask, ResearchProblem
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.graph.state import RunStatus
from app.main import create_app
from app.models.database import (
    AutomationRunRow, ChannelConfigRow, StrategyRunRow, VideoProductionRow, WorkflowRunRow,
    YouTubePublicationRow, YouTubeUploadRow,
)
from app.schemas.video import VideoQuality
from app.services import automation, dashboard_jobs
from app.services.automation import Schedule, Scheduler, wall_time
from app.services.maintenance import backup, database_paths, prune_temporary_artifacts, restore
from app.services.research_runs import ResearchRunner, reserve_model_request
from app.services.video_pipeline import VideoPipeline
from app.services.video_runs import VideoRunner
from app.tools.youtube import YouTubeProblem


class Clock:
    now = datetime(2026, 11, 26, 3, 29, 50, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def workspace(migrated_database, database_url, tmp_path):
    config = AppConfig(
        _env_file=None, database_url=database_url, research_checkpoint_path=tmp_path / "research.db",
        video_checkpoint_path=tmp_path / "video.db", youtube_checkpoint_path=tmp_path / "review.db",
        cloudflare_usage_path=tmp_path / "neurons.db", video_output_dir=tmp_path / "videos",
        dashboard_password="sample-operator-password", minimum_free_disk_mib=0, automation_poll_seconds=1,
        groq_api_key="fixture", groq_free_tier_confirmed=True, llm_primary_provider="groq",
    )
    engine = create_database_engine(database_url)
    with Session(engine) as session:
        channel = session.get(ChannelConfigRow, 1)
        channel.settings = channel.settings | {
            "niche": "Astronomy", "preferred_sources": ["https://www.nasa.gov/feed/"],
            "daily_api_request_limit": 20,
        }
        session.commit()
    try:
        yield config, engine, Clock()
    finally:
        engine.dispose()


def journal(engine):
    with Session(engine) as session:
        return list(session.scalars(select(AutomationRunRow).order_by(AutomationRunRow.created_at)))


def enable(scheduler, timezone="Asia/Kolkata"):
    scheduler.configure(Schedule(enabled=True, local_time="09:00", timezone=timezone))


def test_latest_missed_slot_and_same_day_manual_deduplication(workspace, monkeypatch):
    config, engine, clock = workspace
    scheduler = Scheduler(engine, config, clock=clock)
    enable(scheduler)
    monkeypatch.setattr(scheduler, "research", lambda _: None)
    monkeypatch.setattr(dashboard_jobs, "advance", lambda *_, **__: SimpleNamespace(status=RunStatus.SUCCEEDED))
    scheduler.tick()
    assert journal(engine) == []
    due = datetime(2026, 11, 29, 3, 30, tzinfo=UTC)
    clock.now = due + timedelta(hours=23)
    scheduler.tick()
    row, = journal(engine)
    assert row.day.isoformat() == "2026-11-30"
    assert row.scheduled_for.replace(tzinfo=UTC) == due
    assert row.status == "succeeded" and row.attempts == 1
    assert scheduler.trigger() == row.id
    clock.now += timedelta(hours=2)
    scheduler.tick()
    assert len(journal(engine)) == 1
    clock.now += timedelta(days=1)
    scheduler.tick()
    assert len(journal(engine)) == 2


def test_disabled_schedule_can_run_manually_and_can_be_reconfigured(workspace, monkeypatch):
    config, engine, clock = workspace
    scheduler = Scheduler(engine, config, clock=clock)
    monkeypatch.setattr(scheduler, "research", lambda _: None)
    monkeypatch.setattr(dashboard_jobs, "advance", lambda *_, **__: SimpleNamespace(status=RunStatus.SUCCEEDED))
    run = scheduler.trigger()
    assert scheduler.trigger() == run
    with pytest.raises(YouTubeProblem, match="outside its recovery"):
        scheduler.recover(UUID(run))
    scheduler.tick()
    assert journal(engine)[0].trigger == "manual"
    enable(scheduler)
    scheduler.configure(Schedule(enabled=False, local_time="09:00", timezone="Asia/Kolkata"))
    clock.now += timedelta(days=3)
    scheduler.tick()
    assert len(journal(engine)) == 1
    enable(scheduler)
    scheduler.tick()
    assert len(journal(engine)) == 1
    clock.now += timedelta(seconds=10)
    scheduler.tick()
    assert len(journal(engine)) == 2


def test_concurrent_workers_and_abandoned_process_lock(workspace, monkeypatch):
    config, engine, clock = workspace
    entered, release = Event(), Event()
    leader = Scheduler(engine, config, clock=clock)
    follower = Scheduler(engine, config, clock=clock)
    enable(leader)
    clock.now += timedelta(seconds=10)
    lock = config.video_checkpoint_path.with_suffix(".media.db.lock")
    child = subprocess.Popen([sys.executable, "-c",
                              "import fcntl, sys; f=open(sys.argv[1], 'a'); "
                              "fcntl.flock(f, fcntl.LOCK_EX); print('locked', flush=True); sys.stdin.read()",
                              str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        follower.tick()
        assert not journal(engine)
    finally:
        child.kill()
        child.communicate(timeout=3)

    def work(run_id):
        entered.set()
        assert release.wait(5)
        with Session(engine) as session:
            row = session.get(AutomationRunRow, str(run_id))
            row.status = "succeeded"
            session.commit()

    monkeypatch.setattr(leader, "execute", work)
    running = Thread(target=leader.tick)
    running.start()
    try:
        assert entered.wait(3)
        follower.tick()
        row, = journal(engine)
        assert row.status == "running" and row.attempts == 1
        with pytest.raises(ResearchProblem, match="Another operation"):
            VideoRunner(engine, config).resume(uuid4())
        with pytest.raises(ResearchProblem, match="Another operation"):
            follower.recover(UUID(row.id))
    finally:
        release.set()
        running.join(5)
    assert journal(engine)[0].status == "succeeded"


def test_retry_and_restart_resume_real_checkpoints_and_stage_private(workspace, monkeypatch):
    config, engine, clock = workspace
    tasks, media = [], []
    failures = {"research": True, "render": True}
    approved = str(uuid4())
    draft = {
        "topic": "Why the Moon changes shape in the sky", "topic_family": "Lunar cycles",
        "hook": "Why does the Moon change shape?", "duration_seconds": 40,
        "pacing": "Steady", "visual_style": "editorial 3D",
    }
    with Session(engine) as session:
        session.add(StrategyRunRow(id=approved, provider="local", recommendations=[
            draft | {"intent": "explore", "rationale": "A different opening to evaluate.", "confidence": 0.35},
        ], evidence={}, decision={"recommendation_index": 0, "note": "Approved editorial trial."}))
        session.commit()

    class Fixture(OfflineResearch):
        def generate(self, task, payload, schema):
            tasks.append(task)
            if task is ModelTask.EVIDENCE and failures.pop("research", False):
                raise ResearchProblem("provider_unavailable", "Mock transport failure.", pause=True, retry_after=90)
            return super().generate(task, payload, schema)

    @contextmanager
    def providers(self, state):
        fixture = Fixture()
        yield fixture, fixture

    def render(self, state):
        media.append("render")
        if failures.pop("render", False):
            raise ResearchProblem("provider_quota", "Mock cooldown.", pause=True, retry_after=150)

    def quality(self, state):
        media.append("qa")
        output = self.folder / "autotube.mp4"
        output.write_bytes(b"mocked video")
        state.video_path = output
        state.quality = VideoQuality(decoded=True)
        state.status = RunStatus.SUCCEEDED

    def no_outbound(request):
        pytest.fail(f"An automation run made an unexpected Google request: {request.method}")

    def unexpected_strategy(*args, **kwargs):
        pytest.fail("The approved strategy should be reused.")

    monkeypatch.setattr(ResearchRunner, "providers", providers)
    monkeypatch.setattr(automation, "propose_strategy", unexpected_strategy)
    for method in ("select_media", "synthesize", "subtitles"):
        monkeypatch.setattr(VideoPipeline, method, lambda self, state, name=method: media.append(name))
    monkeypatch.setattr(VideoPipeline, "render", render)
    monkeypatch.setattr(VideoPipeline, "quality", quality)
    transport = httpx.MockTransport(no_outbound)
    initial = Scheduler(engine, config, transport, clock=clock)
    enable(initial)
    clock.now += timedelta(seconds=10)
    initial.tick()
    row, = journal(engine)
    assert row.status == "retry_wait" and row.error["code"] == "provider_unavailable"
    assert row.retry_at.replace(tzinfo=UTC) == clock.now + timedelta(seconds=90)

    restarted_engine = create_database_engine(config.database_url)
    try:
        restarted = Scheduler(restarted_engine, config, transport, clock=clock)
        clock.now += timedelta(seconds=89)
        restarted.tick()
        assert journal(engine)[0].attempts == 1
        clock.now += timedelta(seconds=1)
        restarted.tick()
        row, = journal(engine)
        assert row.status == "retry_wait" and row.error["code"] == "provider_quota"
        assert row.retry_at.replace(tzinfo=UTC) == clock.now + timedelta(seconds=150)
        clock.now += timedelta(seconds=150)
        restarted.tick()
    finally:
        restarted_engine.dispose()

    row, = journal(engine)
    assert row.attempts == 3 and row.status == "succeeded" and row.stage == "approval_queue"
    assert row.resources["artifact_bytes"] == len(b"mocked video")
    assert tasks.count(ModelTask.TOPICS) == 1
    assert media == ["select_media", "synthesize", "subtitles", "render", "render", "qa"]
    with Session(engine) as session:
        research = session.get(WorkflowRunRow, row.id)
        assert research.strategy["strategy_id"] == approved
        video_id = str(dashboard_jobs.production_id(UUID(row.id)))
        assert session.scalar(select(func.count()).select_from(VideoProductionRow)) == 1
        publication = session.get(YouTubePublicationRow, video_id)
        assert publication.status == "awaiting_approval" and publication.revision == 1
        assert publication.metadata_draft["visibility"] == "private"
        assert session.scalar(select(func.count()).select_from(YouTubeUploadRow)) == 0


def test_shared_quota_waits_for_utc_reset_and_retry_cap(workspace, monkeypatch):
    config, engine, clock = workspace
    scheduler = Scheduler(engine, config, clock=clock)
    monkeypatch.setattr("app.services.research_runs.utc_now", clock)

    def exhaust(run_id):
        with Session(engine) as session:
            if session.get(WorkflowRunRow, str(run_id)) is None:
                session.add(WorkflowRunRow(id=str(run_id), status="queued", stage="load_context", research_mode="live"))
                session.commit()
        for _ in range(21):
            reserve_model_request(engine, run_id)

    monkeypatch.setattr(scheduler, "research", exhaust)
    enable(scheduler)
    clock.now += timedelta(seconds=10)
    scheduler.tick()
    for attempt in (1, 2):
        row, = journal(engine)
        assert row.attempts == attempt and row.status == "retry_wait"
        assert row.error["code"] == "daily_request_limit"
        assert row.retry_at.replace(tzinfo=UTC) == datetime.combine(clock.now.date() + timedelta(days=1), datetime.min.time(), UTC)
        with pytest.raises(YouTubeProblem, match="outside its recovery"):
            scheduler.recover(UUID(row.id))
        clock.now = row.retry_at.replace(tzinfo=UTC)
        scheduler.tick()
    row, = journal(engine)
    assert row.attempts == 3 and row.status == "failed" and row.retry_at is None
    scheduler.tick()
    assert len(journal(engine)) == 1


def test_dst_wall_time_uses_one_fold_and_moves_through_spring_gap():
    from datetime import date, time

    zone = ZoneInfo("America/New_York")
    assert wall_time(date(2026, 3, 8), time(2, 30), zone).hour == 7
    assert wall_time(date(2026, 11, 1), time(1, 30), zone).hour == 5


def test_dashboard_schedule_configuration_survives_restart(workspace, monkeypatch):
    config, _, clock = workspace
    monkeypatch.setattr("app.main.Scheduler", lambda db, cfg, transport: Scheduler(db, cfg, transport, clock=clock))
    monkeypatch.setattr(Scheduler, "tick", lambda self: None)
    path = "/api/v1/dashboard"
    origin = "http://localhost:8000"
    headers = {"Origin": origin, "X-AutoTube-Dashboard": "1"}
    schedule = {"enabled": True, "local_time": "13:15", "timezone": "Europe/London"}
    with TestClient(create_app(config), base_url=origin) as client:
        assert client.get(path + "/automation").status_code == 401
        assert client.post(path + "/session", headers=headers, json={"password": "sample-operator-password"}).is_success
        assert client.put(path + "/automation", json=schedule).status_code == 403
        assert client.put(path + "/automation", headers=headers, json=schedule | {"timezone": "Mars/Olympus"}).status_code == 422
        assert client.put(path + "/automation", headers=headers, json=schedule).status_code == 204
        run_id = client.post(path + "/automation/run", headers=headers).json()["id"]
        assert client.post(path + "/automation/run", headers=headers).json()["id"] == run_id
    with TestClient(create_app(config), base_url=origin) as client:
        assert client.post(path + "/session", headers=headers, json={"password": "sample-operator-password"}).is_success
        view = client.get(path + "/automation").json()
        assert all(view[key] == value for key, value in schedule.items())
        assert view["history"][0]["id"] == run_id and view["history"][0]["status"] == "queued"


def test_backup_restores_wal_and_every_database_without_overwriting(workspace, tmp_path):
    config, _, clock = workspace
    paths = database_paths(config)
    for path in paths.values():
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE restore_marker (value TEXT)")
            db.execute("INSERT INTO restore_marker VALUES ('saved')")
    with closing(sqlite3.connect(paths["application"])) as db, db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("INSERT INTO restore_marker VALUES ('wal')")
        db.commit()
        bundle = tmp_path / "backup"
        backup(config, bundle)
    with pytest.raises(ValueError, match="Move existing"):
        restore(config, bundle)
    for name, path in paths.items():
        path.rename(path.with_name(f"{name}.previous"))
    restore(config, bundle)
    for name, path in paths.items():
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert db.execute("SELECT value FROM restore_marker").fetchall() == (
                [("saved",), ("wal",)] if name == "application" else [("saved",)]
            )

    folder = config.video_output_dir / str(uuid4())
    folder.mkdir(parents=True)
    for name in (".render.mp4", "autotube.mp4", "captions.srt"):
        path = folder / name
        path.touch()
        epoch = (clock.now - timedelta(days=8)).timestamp()
        os.utime(path, (epoch, epoch))
    (folder / ".licenses.json").symlink_to(Path(folder / "captions.srt"))
    assert prune_temporary_artifacts(config, clock.now) == 1
    assert {path.name for path in folder.iterdir()} == {"autotube.mp4", "captions.srt", ".licenses.json"}


def test_worker_drains_a_persisted_manual_request_on_app_start(workspace, monkeypatch):
    config, engine, clock = workspace
    accepted = Scheduler(engine, config, clock=clock).trigger()
    started = Event()

    def complete(*args, **kwargs):
        started.set()
        return SimpleNamespace(status=RunStatus.SUCCEEDED)

    monkeypatch.setattr(Scheduler, "research", lambda *_: None)
    monkeypatch.setattr(dashboard_jobs, "advance", complete)
    with TestClient(create_app(config)):
        assert started.wait(3)
    row, = journal(engine)
    assert row.id == accepted and row.status == "succeeded" and row.attempts == 1


def test_scheduled_id_cannot_bypass_automation_from_studio(workspace):
    config, engine, clock = workspace
    accepted = Scheduler(engine, config, clock=clock).trigger()
    with pytest.raises(YouTubeProblem, match="Use Automation"):
        dashboard_jobs.start(engine, config, UUID(accepted), None, None)


def test_zero_channel_target_pauses_new_production(workspace):
    config, engine, clock = workspace
    scheduler = Scheduler(engine, config, clock=clock)
    enable(scheduler)
    with Session(engine) as session:
        channel = session.get(ChannelConfigRow, 1)
        channel.settings = channel.settings | {"daily_video_count": 0}
        session.commit()
        clock.now += timedelta(seconds=10)
        assert scheduler.snapshot(session)["next_execution"] is None
    scheduler.tick()
    assert journal(engine) == []
    with pytest.raises(YouTubeProblem, match="target is zero"):
        scheduler.trigger()


@pytest.mark.parametrize("scenario", [
    "success", "interrupted_release", "processing_failed", "processing_pending", "visibility_mismatch", "safety_failed", "emergency_stop",
    "missing_receipt", "publishing_time", "same_day_public_limit", "metadata_correction",
    "failed_evidence", "failed_critic", "failed_quality", "quota_exhausted", "narration_failure", "render_failure",
    "catch_up", "suspended", "failed_illustration", "one_off", "studio_synthetic",
    "daily_edit", "daily_sleep", "daily_expired", "daily_reject", "daily_regenerate",
    "daily_emergency", "daily_refresh", "daily_revoked", "daily_missing_disclosure", "daily_tamper", "daily_generation_test",
])
def test_epochbyte_autonomous_release(workspace, monkeypatch, scenario):
    from cryptography.fernet import Fernet
    from PIL import Image
    from app.graph.state import ApiUsage
    from app.schemas.research import ClaimVerdict
    from app.models.database import AutomationSettingsRow, YouTubeConnectionRow
    from app.schemas.video import Cue, MediaAsset, MediaCredit, MusicInput, Narration
    from app.services.publishing_controls import AUTONOMOUS, EPOCHBYTE, PUBLIC_TEST
    from app.services.youtube_oauth import Grant, YouTubeOAuth
    from app.tools.youtube import SCOPES

    config, engine, clock = workspace
    daily = scenario.startswith("daily_")
    config = config.model_copy(update={
        "youtube_token_key": Fernet.generate_key().decode(),
        "youtube_channel_id": EPOCHBYTE, "youtube_uploads_enabled": True,
        "youtube_nonprivate_enabled": True,
        "daily_public_review_enabled": daily,
        "youtube_client_id": "mock-client", "youtube_client_secret": "mock-secret",
    })
    config = AppConfig.model_validate(config.model_dump())
    generation_test = scenario == "daily_generation_test"
    due = datetime(2026, 11, 26, 9 if generation_test else 11, 30, tzinfo=UTC)
    clock.now = due + (timedelta(minutes=5) if scenario == "catch_up" else -timedelta(seconds=1))
    marker = None
    approved_snippet = {}
    remote_visibility = "private" if scenario == "visibility_mismatch" else "public"
    calls = []
    reviewed = []
    remote_id = "Release1234"

    def readback():
        item = {
            "id": remote_id, "snippet": approved_snippet | {"channelId": EPOCHBYTE, "tags": approved_snippet.get("tags", [marker])},
            "status": {"privacyStatus": remote_visibility, "uploadStatus": "processed",
                       "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True},
            "processingDetails": {"processingStatus": {
                "processing_failed": "failed", "processing_pending": "processing",
            }.get(scenario, "succeeded")},
        }
        if scenario in {"studio_synthetic", "daily_missing_disclosure"}:
            del item["status"]["containsSyntheticMedia"]
        return item

    def google(request):
        nonlocal marker
        method, path = request.method, request.url.path
        calls.append((method, path))
        if path == "/token":
            if scenario == "daily_revoked":
                return httpx.Response(400, json={"error": "invalid_grant"})
            assert scenario == "daily_refresh"
            return httpx.Response(200, json={"access_token": "mock-access", "token_type": "Bearer", "expires_in": 3600})
        if request.headers.get("Authorization") != "Bearer mock-access":
            pytest.fail("YouTube authorization was missing")
        if daily and method == "GET" and path == "/youtube/v3/channels":
            assert request.url.params["mine"] == "true"
            return httpx.Response(200, json={"items": [{"id": EPOCHBYTE}]})
        if method == "POST" and path == "/upload/youtube/v3/videos":
            import json
            body = json.loads(request.content)
            assert body["status"] == {
                "privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True,
            }
            assert body["paidProductPlacementDetails"] == {"hasPaidProductPlacement": False}
            assert "paidProductPlacementDetails" in request.url.params["part"]
            marker = body["snippet"]["tags"][-1]
            approved_snippet.update(body["snippet"])
            return httpx.Response(200, headers={"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=mock"})
        if method == "PUT" and path == "/upload/youtube/v3/videos":
            if scenario == "missing_receipt":
                if request.headers["Content-Range"].startswith("bytes */"):
                    return httpx.Response(410)
                return httpx.Response(200, json={})
            if scenario == "interrupted_release" and not request.headers["Content-Range"].startswith("bytes */"):
                raise httpx.ReadTimeout("mock interruption after accepting the final chunk")
            return httpx.Response(200, json=readback())
        if method == "GET" and path.endswith("/playlistItems"):
            if scenario == "missing_receipt" and calls.count((method, path)) == 1:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": remote_id}}]})
        if method == "GET" and path == "/youtube/v3/videos":
            return httpx.Response(200, json={"items": [readback()]})
        pytest.fail(f"Unexpected API operation {method} {path}")

    transport = httpx.MockTransport(google)
    with httpx.Client(transport=transport) as client, Session(engine) as session:
        oauth = YouTubeOAuth(engine, config, client)
        row = YouTubeConnectionRow(id=1, channel_id=EPOCHBYTE, uploads_playlist_id="UUMockUploads")
        expiry = -1 if scenario in {"daily_refresh", "daily_revoked"} else 2
        oauth.save_grant(row, Grant("mock-access", "mock-refresh", datetime.now(UTC) + timedelta(days=expiry),
                                   SCOPES))
        session.add(row)
        session.commit()

    class Fixture(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.EVIDENCE and scenario == "failed_evidence":
                return schema(excerpts=[]), ApiUsage()
            if task is ModelTask.SELECT_PASSAGES and scenario == "failed_evidence":
                return schema(passage_ids=[]), ApiUsage()

            result, usage = super().generate(task, payload, schema)
            if task is ModelTask.REVIEW and scenario == "failed_critic":
                for segment in result.segments:
                    segment.verdict = ClaimVerdict.UNSUPPORTED
            return result, usage

        def discover(self, settings):
            sources, notes = super().discover(settings)
            return [
                source.model_copy(update={"url": type(source.url)(f"https://source{i}.test/story")})
                for i, source in enumerate(sources)
            ], notes

    @contextmanager
    def research_providers(_self, _state):
        fixture = Fixture()
        yield fixture, fixture

    def media(self, state):
        if scenario == "quota_exhausted":
            raise ResearchProblem("cloudflare_quota", "Mock free quota exhausted.")
        state.media = []
        for index, key in enumerate(state.inputs.script.draft.segments()):
            path = self.folder / f"{key}.png"
            image = Image.new("RGB", (64, 64), (10 + index * 20, 0, 0))
            image.paste((255, 200, 0), (12, 12, 52, 52))
            image.save(path)
            state.media.append(MediaAsset(segment_id=key, path=path, kind="still", query="Lunar phase illustration",
                                          credit=MediaCredit(provider="original", asset_id=key, creator="AutoTube",
                                                            title=key, license_name="Original illustration")))

    def narration(self, state):
        if scenario == "narration_failure":
            raise automation.VideoProblem("narration_failed", "Mock narration failure.")
        state.narration = Narration(path=self.folder / "narration.wav", engine="kokoro", voice="af_heart",
                                    speed=1, sample_rate=1000, total_samples=40000,
                                    cues=[Cue(segment_id="hook", text="Look at the Moon",
                                              start_sample=1000, end_sample=3000)])
        state.narration.path.write_bytes(b"mock narration")

    def subtitles(self, state):
        state.captions_srt, state.captions_ass = self.folder / "captions.srt", self.folder / "captions.ass"
        state.captions_srt.touch()
        state.captions_ass.touch()

    def render(self, state):
        if scenario == "render_failure":
            raise automation.VideoProblem("render_failed", "Mock FFmpeg failure.")

    def quality(self, state):
        if scenario == "failed_quality":
            raise automation.VideoProblem("quality_failed", "Mock video quality failure.")
        output = self.folder / "autotube.mp4"
        output.write_bytes(b"mock-verified-short" + (b"-correction" if state.inputs.reviewed_audio else b""))
        state.video_path = output
        state.music = MusicInput(path=self.folder / "music.wav", credit=MediaCredit(
            provider="original", asset_id="music", creator="AutoTube", title="Music", license_name="Original music",
        ))
        state.quality = VideoQuality(decoded=True, width=1080, height=1920, fps=30, duration_seconds=40,
                                     audio_peak_dbfs=-1, audio_rms_dbfs=-20, longest_silence_seconds=0.5,
                                     longest_black_seconds=0, max_caption_delta_ms=0, max_cue_onset_delay_ms=10,
                                     caption_count=1)
        state.status = RunStatus.SUCCEEDED

    class Reviewer:
        provider = "groq"

        def generate(self, task, payload, schema, **kwargs):
            if task is ModelTask.METADATA:
                return schema(title="Lunar phases", description="A quick look at lunar phases", hashtags=["Shorts"]), ApiUsage()
            reviewed.append(payload)
            return schema(
                factual=scenario != "safety_failed", metadata=scenario != "metadata_correction" or len(reviewed) > 1,
                visual_relevance=True, community_guidelines=True, original_value=True, audience="general", issues=[],
            ), ApiUsage()

    monkeypatch.setattr(ResearchRunner, "providers", research_providers)
    monkeypatch.setattr(automation, "propose_strategy", lambda *args, **kwargs: SimpleNamespace(recommendations=[]))
    monkeypatch.setattr(VideoPipeline, "select_media", media)
    monkeypatch.setattr(VideoPipeline, "synthesize", narration)
    monkeypatch.setattr(VideoPipeline, "subtitles", subtitles)
    monkeypatch.setattr(VideoPipeline, "render", render)
    monkeypatch.setattr(VideoPipeline, "quality", quality)
    monkeypatch.setattr("app.services.publishing_gate.build_model", lambda *_: Reviewer())
    monkeypatch.setattr("app.services.publishing_gate.review_images", lambda *_: SimpleNamespace(
        passed=scenario != "failed_illustration", issues=["Mock misleading illustration"] if scenario == "failed_illustration" else [],
    ))
    monkeypatch.setattr("app.services.youtube_publications.build_model", lambda *_: Reviewer())

    scheduler = Scheduler(engine, config, transport, clock=clock)
    schedule = dict(enabled=True, local_time="15:00" if generation_test else "17:00",
                    timezone="Asia/Kolkata", mode=AUTONOMOUS, public_enabled=True,
                    publish_time="17:15" if scenario == "publishing_time" else None)
    with pytest.raises(YouTubeProblem) as missing_approval:
        scheduler.configure(Schedule(**schedule))
    assert missing_approval.value.code == ("invalid_automation_mode" if daily else "autonomous_authorization_required")
    schedule = (schedule | {"mode": "semi_autonomous", "public_enabled": False}) if daily else schedule
    if generation_test:
        earlier = clock.now - timedelta(hours=1)
        with Session(engine) as session:
            session.add(AutomationRunRow(
                id=str(uuid4()), day=clock.now.date(), timezone="Asia/Kolkata", trigger=PUBLIC_TEST,
                scheduled_for=earlier, created_at=earlier, mode=AUTONOMOUS, status="succeeded", stage="published",
                release_started_at=earlier, published_at=earlier, youtube_video_id="Another1234",
            ))
            session.add(WorkflowRunRow(id=str(uuid4()), created_at=earlier, status=RunStatus.FAILED,
                                       stage="load_context", research_mode="live"))
            session.commit()
        scheduler.configure(Schedule(**schedule))
        with Session(engine) as session:
            assert scheduler.snapshot(session)["next_execution"] == due + timedelta(days=1)
        schedule["generation_test_day"] = clock.now.date()
    scheduler.configure(Schedule(**schedule, authorize_public=not daily))
    if scenario != "catch_up":
        scheduler.tick()
        assert len(journal(engine)) == int(generation_test)
        clock.now += timedelta(seconds=1)
    if generation_test:
        with Session(engine) as session:
            assert scheduler.snapshot(session)["next_execution"] == due
        # A sleeping Mac should still pick up today's test when it wakes.
        clock.now += timedelta(minutes=5)
    if scenario == "daily_sleep":
        clock.now += timedelta(hours=3)
        scheduler = Scheduler(engine, config, transport, clock=clock)

    if scenario == "suspended":
        with Session(engine) as session:
            for delta in (2, 3):
                yesterday = clock.now - timedelta(days=delta)
                session.add(AutomationRunRow(
                    id=str(uuid4()), day=yesterday.date(), timezone="Asia/Kolkata", trigger="scheduled",
                    scheduled_for=yesterday, created_at=yesterday, mode=AUTONOMOUS, status="failed", stage="research",
                ))
            session.commit()
        def reject_safety(*_):
            raise YouTubeProblem("publishing_safety_failed", "Mock safety failure.")

        monkeypatch.setattr(automation, "review_release", reject_safety)

    if scenario == "same_day_public_limit":
        with Session(engine) as session:
            yesterday = clock.now - timedelta(days=1)
            session.add(AutomationRunRow(
                id=str(uuid4()), day=yesterday.date(), timezone="Asia/Kolkata", trigger="scheduled",
                scheduled_for=yesterday, created_at=yesterday, mode=AUTONOMOUS, status="succeeded", stage="published",
                release_started_at=clock.now, published_at=clock.now, youtube_video_id="Another1234",
            ))
            session.commit()

    scheduler.tick()
    current = journal(engine)[-1]
    if daily:
        from app.services.autonomous_release import release_video_id
        origin = "http://localhost:8000"
        headers = {"Origin": origin, "X-AutoTube-Dashboard": "1"}
        api = "/api/v1/dashboard"
        video_id = dashboard_jobs.production_id(UUID(current.id))
        path = f"{api}/approvals/{video_id}/daily"
        assert current.status == "awaiting_approval", current.error
        assert not calls
        monkeypatch.setattr("app.main.Scheduler", lambda db, cfg, tx: Scheduler(db, cfg, tx, clock=clock))
        monkeypatch.setattr(Scheduler, "serve", lambda self: None)
        with TestClient(create_app(config, youtube_transport=transport), base_url=origin) as client:
            assert client.get(path).status_code == 401
            assert client.post(api + "/session", headers=headers, json={"password": "sample-operator-password"}).is_success
            assert client.get(api + "/approvals").json()[0]["video_id"] == str(video_id)
            view = client.get(path).json()
            assert view["status"] == "awaiting_approval" and view["quality"]["passed"] and view["factual"]["passed"]
            preview = client.get(f"{api}/approvals/{video_id}/preview/1", headers={"Range": "bytes=0-3"})
            assert preview.status_code == 206 and preview.content == b"mock"
            approval = {"approval_sha256": view["approval_sha256"], "confirm_public": True,
                        "certify_community_guidelines": True}
            assert client.post(path + "/approve", headers=headers,
                               json=approval | {"certify_community_guidelines": False}).status_code == 409
            assert client.post(f"/api/v1/videos/{video_id}/approve", headers=headers, json={"revision": 1}).status_code == 409
            if scenario == "daily_edit":
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 202
                assert client.patch(path + "/metadata", headers=headers, json={"revision": 1, "title": "Verified lunar phases"}).status_code == 204
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 409
                view = client.get(path).json()
                assert view["revision"] == 2 and view["youtube_metadata"]["snippet"]["title"] == "Verified lunar phases"
                approval["approval_sha256"] = view["approval_sha256"]
                assert client.get(f"{api}/approvals/{video_id}/preview/1").status_code == 409
            if scenario in {"daily_reject", "daily_regenerate"}:
                action = "reject" if scenario == "daily_reject" else "regenerate"
                assert client.post(path + "/" + action, headers=headers, json={"revision": 1}).status_code == 204
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 409
            elif scenario == "daily_expired":
                clock.now += timedelta(hours=8)
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 409
            else:
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 202
                assert client.post(path + "/approve", headers=headers, json=approval).status_code == 202
        assert not calls
        if scenario == "daily_emergency":
            scheduler.emergency(True)
        if scenario == "daily_tamper":
            output = config.video_output_dir / str(video_id) / "autotube.mp4"
            output.write_bytes(b"x" * output.stat().st_size)
        Scheduler(engine, config, transport, clock=clock).tick()
        current = journal(engine)[-1]
        if generation_test:
            assert current.generation_test and current.trigger == "scheduled"
            assert current.scheduled_for.replace(tzinfo=UTC) == due
            assert current.status == "failed" and current.error["code"] == "daily_public_limit"
            assert not calls
            scheduler.tick()
            assert scheduler.trigger() == current.id
            assert len(journal(engine)) == 2
            with Session(engine) as session:
                assert scheduler.snapshot(session)["daily_public_used"] == 1
                assert scheduler.snapshot(session)["next_execution"] == due + timedelta(days=1)
            clock.now += timedelta(days=1)
            next_id = scheduler.claim(clock.now)
            with Session(engine) as session:
                next_run = session.get(AutomationRunRow, next_id)
                assert not next_run.generation_test
                assert next_run.scheduled_for.replace(tzinfo=UTC) == due + timedelta(days=1)
            return
        if scenario in {"daily_reject", "daily_regenerate", "daily_emergency", "daily_expired", "daily_revoked", "daily_tamper"}:
            assert current.status == {
                "daily_reject": "rejected", "daily_regenerate": "awaiting_approval",
                "daily_emergency": "queued", "daily_expired": "failed", "daily_revoked": "paused", "daily_tamper": "failed",
            }[scenario], current.error
            assert not any(path == "/upload/youtube/v3/videos" for _, path in calls)
            if scenario == "daily_regenerate":
                with Session(engine) as session:
                    replacement = release_video_id(session, UUID(current.id))
                    assert replacement != video_id
                    assert session.get(YouTubePublicationRow, str(video_id)).status == "superseded"
                    assert session.get(YouTubePublicationRow, str(replacement)).decision is None
                with pytest.raises(YouTubeProblem, match="already been used"):
                    automation.autonomous_release.review_draft(engine, config, None, replacement, 1, clock.now, regenerate=True)
            if scenario == "daily_tamper":
                assert current.error["code"] == "artifact_changed"
            if scenario == "daily_expired":
                scheduler.tick()
                assert len(journal(engine)) == 1
                with Session(engine) as session:
                    assert scheduler.snapshot(session)["next_generation"].astimezone(ZoneInfo("Asia/Kolkata")).hour == 17
            if scenario == "daily_revoked":
                assert not any(method == "PUT" for method, _ in calls)
                scheduler.tick()
                assert calls == [("POST", "/token")]
                with httpx.Client(transport=transport) as client, Session(engine) as session:
                    row = session.get(YouTubeConnectionRow, 1)
                    assert not row.encrypted_tokens
                    YouTubeOAuth(engine, config, client).save_grant(
                        row, Grant("mock-access", "mock-refresh", datetime.now(UTC) + timedelta(hours=1), SCOPES),
                    )
                    session.commit()
                Scheduler(engine, config, transport, clock=clock).tick()
                assert journal(engine)[-1].status == "succeeded"
                assert calls.count(("POST", "/upload/youtube/v3/videos")) == 1
        else:
            assert current.status == "succeeded" and current.youtube_video_id == remote_id, current.error
            assert calls.count(("POST", "/upload/youtube/v3/videos")) == 1
            assert scheduler.trigger() == current.id
            scheduler.tick()
            assert calls.count(("POST", "/upload/youtube/v3/videos")) == 1
            with Session(engine) as session:
                stored = session.get(YouTubeUploadRow, str(video_id))
                assert stored.last_error == ("youtube_synthetic_readback_missing" if scenario == "daily_missing_disclosure" else None)
        return
    if current.status == "awaiting_approval":
        from app.services.autonomous_release import approve, release, release_video_id
        from app.services.youtube_uploads import direct_package

        assert not calls
        run_id = UUID(current.id)
        video_id = dashboard_jobs.production_id(run_id)
        with Session(engine) as session:
            package = direct_package(session.get(YouTubePublicationRow, str(video_id)))
        with pytest.raises(YouTubeProblem, match="current Short"):
            approve(engine, config, run_id, video_id, "incorrect", clock.now)
        if scenario == "one_off":
            with Session(engine) as session:
                run = session.get(AutomationRunRow, current.id)
                run.trigger = PUBLIC_TEST
                settings = session.get(AutomationSettingsRow, 1)
                settings.mode, settings.enabled, settings.public_enabled = "manual", False, False
                assert release_video_id(session, run_id) == video_id
                session.commit()
            assert approve(engine, config, run_id, video_id, package["approval_sha256"], clock.now)
            scheduler.tick()
            assert not calls
            with httpx.Client(transport=transport) as client:
                release(engine, config, client, run_id, video_id, clock, lambda _: None)
            with Session(engine) as session:
                settings = session.get(AutomationSettingsRow, 1)
                assert not settings.enabled and not settings.public_enabled
        else:
            approve(engine, config, run_id, video_id, package["approval_sha256"], clock.now)
            if scenario == "emergency_stop":
                scheduler.emergency(True)
            scheduler.tick()
        current = journal(engine)[-1]
    if scenario == "publishing_time":
        assert current.status == "release_wait"
        assert current.stage == "waiting_to_publish"
        assert not calls
        clock.now += timedelta(minutes=15)
        Scheduler(engine, config, transport, clock=clock).tick()
    elif scenario == "studio_synthetic":
        assert current.status == "failed" and current.error["code"] == "youtube_synthetic_studio_required"
        with pytest.raises(YouTubeProblem, match="Confirm the AI disclosure"):
            scheduler.reconcile(run_id, studio_synthetic_video="Wrong123456")
        scheduler.reconcile(run_id, studio_synthetic_video=remote_id)
    elif scenario == "missing_receipt":
        assert current.status == "retry_wait"
        clock.now += timedelta(minutes=2)
        Scheduler(engine, config, transport, clock=clock).tick()
    current = journal(engine)[-1]
    before_upload = {"safety_failed", "failed_illustration", "failed_evidence", "failed_critic", "failed_quality", "quota_exhausted",
                     "narration_failure", "render_failure", "suspended"}
    if scenario in {"safety_failed", "failed_illustration", "same_day_public_limit", "quota_exhausted", "suspended"}:
        assert current.status == "skipped"
        assert not current.published_at
    elif scenario in before_upload:
        assert current.status == "failed", current.error
    elif scenario == "processing_failed":
        assert current.status == "failed" and current.error["code"] == "youtube_processing_failed"
    elif scenario in {"processing_pending", "visibility_mismatch"}:
        assert current.status == "release_wait" and not current.published_at
    elif scenario == "emergency_stop":
        assert current.status == "queued" and not current.published_at
        with Session(engine) as session:
            assert session.get(AutomationSettingsRow, 1).emergency_stop
    else:
        assert current.status == "succeeded", current.error
        assert current.youtube_video_id == remote_id and current.published_at and current.safety["passed"]
        assert ("PUT", "/youtube/v3/videos") not in calls
        assert scheduler.trigger() == current.id
    assert calls.count(("POST", "/upload/youtube/v3/videos")) == (0 if scenario in before_upload | {"same_day_public_limit", "emergency_stop"} else 1)
    if scenario in before_upload | {"same_day_public_limit", "processing_failed", "emergency_stop"}:
        assert ("PUT", "/youtube/v3/videos") not in calls
    if scenario == "suspended":
        with Session(engine) as session:
            settings = session.get(AutomationSettingsRow, 1)
            assert settings.suspended and not settings.enabled and not settings.public_enabled
    if scenario == "metadata_correction":
        assert len(reviewed) == 2 and current.safety["review_attempt"] == 2


def test_failed_generation_test_requeues_existing_slot_once(workspace):
    from app.services.publishing_controls import AUTONOMOUS, PUBLIC_TEST
    from app.services.youtube_uploads import check_direct_slot

    config, engine, clock = workspace
    config = config.model_copy(update={"daily_public_review_enabled": True})
    clock.now = datetime(2026, 11, 26, 9, 29, 59, tzinfo=UTC)
    scheduler = Scheduler(engine, config, clock=clock)
    earlier = clock.now - timedelta(hours=1)
    receipt_id = str(uuid4())
    with Session(engine) as session:
        session.add(AutomationRunRow(
            id=receipt_id, day=clock.now.date(), timezone="Asia/Kolkata", trigger=PUBLIC_TEST,
            scheduled_for=earlier, created_at=earlier, mode=AUTONOMOUS, status="succeeded", stage="published",
            release_started_at=earlier, published_at=earlier,
        ))
        session.commit()
    scheduler.configure(Schedule(enabled=True, local_time="15:00", timezone="Asia/Kolkata",
                                 mode="semi_autonomous", generation_test_day=clock.now.date()))
    assert scheduler.claim(clock.now) is None
    clock.now += timedelta(seconds=1)
    run_id = scheduler.claim(clock.now)
    assert run_id and run_id != receipt_id

    def fail_existing():
        with Session(engine) as session:
            run = session.get(AutomationRunRow, run_id)
            run.status, run.stage, run.error = "failed", "collect_evidence", {"code": "insufficient_evidence"}
            if (research := session.get(WorkflowRunRow, run_id)) is None:
                research = WorkflowRunRow(id=run_id, research_mode="live", research_input={}, model_requests=5)
                session.add(research)
            research.status, research.stage = RunStatus.FAILED, "collect_evidence"
            session.commit()

    fail_existing()
    scheduler.recover(UUID(run_id))
    with Session(engine) as session:
        research = session.get(WorkflowRunRow, run_id)
        assert research.status == RunStatus.QUEUED and research.model_requests == 5
    assert scheduler.claim(clock.now) == run_id
    fail_existing()
    with pytest.raises(YouTubeProblem, match="outside its recovery"):
        scheduler.recover(UUID(run_id))
    assert len(journal(engine)) == 2 and scheduler.trigger() == run_id
    with Session(engine) as session:
        run = session.get(AutomationRunRow, run_id)
        assert run.attempts == 2 and run.generation_test
        with pytest.raises(YouTubeProblem) as blocked:
            check_direct_slot(session, run, None, clock.now)
        assert blocked.value.code == "daily_public_limit"
        assert scheduler.snapshot(session)["next_execution"] == clock.now + timedelta(days=1)


def test_production_test_resume_scopes_higher_budget_to_one_scheduled_attempt(workspace):
    from app.graph.state import WorkflowStage
    from app.services.publishing_controls import AUTONOMOUS, PUBLIC_TEST, test_production_budget

    config, engine, clock = workspace
    config = config.model_copy(update={"daily_public_review_enabled": True})
    scheduler = Scheduler(engine, config, clock=clock)
    clock.now = datetime(2026, 11, 26, 10, 30, tzinfo=UTC)
    receipt_id, run_id = str(uuid4()), uuid4()
    video_id = str(dashboard_jobs.production_id(run_id))
    earlier = clock.now - timedelta(hours=2)
    with Session(engine) as session:
        session.add(AutomationRunRow(
            id=receipt_id, day=clock.now.date(), timezone="Asia/Kolkata", trigger=PUBLIC_TEST,
            scheduled_for=earlier, created_at=earlier, mode=AUTONOMOUS, status="succeeded", stage="published",
            release_started_at=earlier, published_at=earlier,
        ))
        session.commit()
    scheduler.configure(Schedule(enabled=True, local_time="15:00", timezone="Asia/Kolkata",
                                 mode="semi_autonomous", generation_test_day=clock.now.date()))
    with Session(engine) as session:
        session.add(WorkflowRunRow(id=str(run_id), status=RunStatus.SUCCEEDED, stage=WorkflowStage.EVALUATE_SCRIPT, research_mode="live"))
        session.flush()
        session.add_all([
            AutomationRunRow(
                id=str(run_id), day=clock.now.date(), timezone="Asia/Kolkata", trigger="scheduled",
                scheduled_for=earlier, created_at=earlier + timedelta(minutes=1), mode="semi_autonomous", status="failed",
                stage=WorkflowStage.SELECT_MEDIA, attempts=3, dashboard_public=True, generation_test=True,
                error={"code": "cloudflare_quota"},
            ),
            VideoProductionRow(id=video_id, research_run_id=str(run_id), status=RunStatus.FAILED,
                               stage=WorkflowStage.SELECT_MEDIA, input_data={}, last_error={"code": "cloudflare_quota"}),
        ])
        session.commit()
    scheduler.schedule_test_production_resume(run_id, 30)
    with Session(engine) as session:
        assert test_production_budget(session, video_id, clock.now) is None
    assert scheduler.claim(clock.now) == str(run_id)
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        assert run.attempts == 4
        assert test_production_budget(session, video_id, clock.now) == 30
        assert test_production_budget(session, str(uuid4()), clock.now) is None
        assert test_production_budget(session, video_id, clock.now + timedelta(days=1)) is None
        assert session.get(ChannelConfigRow, 1).settings["daily_api_request_limit"] == 20
        run.status = "awaiting_approval"
        session.commit()
        assert test_production_budget(session, video_id, clock.now) is None
        assert scheduler.snapshot(session)["daily_public_used"] == 1
    assert scheduler.trigger() == str(run_id)
    assert len(journal(engine)) == 2
    with pytest.raises(YouTubeProblem, match="outside its production"):
        scheduler.schedule_test_production_resume(run_id, 30)
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        run.status, run.stage = "failed", "publishing_safety_gate"
        run.error = {"code": "publishing_safety_failed"}
        run.safety = {
            "passed": False, "checks": {"factual": True, "illustration_review": False},
            "issues": ["Image 1 is misleading.", "Image 4 is misleading."],
        }
        session.get(VideoProductionRow, video_id).status = RunStatus.SUCCEEDED
        session.commit()
    with pytest.raises(YouTubeProblem, match="No eligible saved"):
        scheduler.schedule_test_production_resume(run_id, 30, {1: "Correct only one shot"})
    repairs = {1: "Correct the telescope", 4: "Correct the dust cloud"}
    scheduler.schedule_test_production_resume(run_id, 30, repairs)
    assert scheduler.claim(clock.now) == str(run_id)
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        assert run.attempts == 5 and test_production_budget(session, video_id, clock.now) == 30
        assert session.get(ChannelConfigRow, 1).settings["daily_api_request_limit"] == 20
        run.status = "failed"
        run.error = {"code": "publishing_safety_failed"}
        session.commit()
    with pytest.raises(YouTubeProblem, match="No eligible saved"):
        scheduler.schedule_test_production_resume(run_id, 30, repairs)
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        run.safety = {"checks": {"illustration_review": False}, "issues": ["Image 1 is misleading."]}
        session.get(VideoProductionRow, video_id).status = RunStatus.SUCCEEDED
        session.commit()
    references = {"1": {"sha256": "a" * 64, "source_url": "https://esawebb.org/images/example/"}}
    scheduler.schedule_test_production_resume(run_id, 30, reference_shots=references)
    assert scheduler.claim(clock.now) == str(run_id)
    with Session(engine) as session:
        run = session.get(AutomationRunRow, str(run_id))
        assert run.attempts == 6 and test_production_budget(session, video_id, clock.now) == 30
        assert scheduler.test_production_resume(session, str(run_id))["reference_shots"] == references
        assert run.published_at is None
