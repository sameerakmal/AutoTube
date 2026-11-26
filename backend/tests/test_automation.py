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
