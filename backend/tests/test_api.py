import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import StringIO
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api import settings
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.main import create_app
from app.models.database import ChannelConfigRow, WorkflowRunRow

API = "/api/v1"
ADMIN = {"Authorization": "Bearer phase-one-test-token"}
SETTINGS = f"{API}/settings"


@pytest.fixture
def app_config(database_url):
    return AppConfig(database_url=database_url, admin_token=SecretStr("phase-one-test-token"))


@pytest.fixture
def client(migrated_database, app_config):
    with TestClient(create_app(app_config)) as client:
        yield client


def test_system_endpoints_after_migration(client):
    assert client.get(f"{API}/health").json() == {"status": "ok"}
    response = client.get(f"{API}/readiness")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_sqlite_rejects_production_without_parent_workflow(migrated_database, database_url):
    engine = create_database_engine(database_url)
    try:
        with engine.begin() as connection, pytest.raises(IntegrityError, match="FOREIGN KEY"):
            connection.execute(text(
                "INSERT INTO video_productions (id, research_run_id, status, stage, input_data) "
                "VALUES ('fixture-production', 'missing-research', 'queued', 'select_media', '{}')"
            ))
    finally:
        engine.dispose()


@pytest.mark.parametrize("database_name", ["autotube.db", "missing-directory/autotube.db"])
def test_unavailable_database_does_not_fail_liveness(tmp_path, database_name):
    config = AppConfig(database_url=f"sqlite:///{tmp_path / database_name}")
    with TestClient(create_app(config)) as client:
        assert client.get(f"{API}/health").status_code == 200
        response = client.get(f"{API}/readiness")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable"}


def test_settings_require_admin_authorization(client):
    missing = client.get(SETTINGS)
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    wrong = client.patch(SETTINGS, headers={"Authorization": "Bearer wrong"}, json={"niche": "Space"})
    assert wrong.status_code == 401


def test_settings_are_disabled_without_an_admin_token(database_url):
    config = AppConfig(database_url=database_url, admin_token=None)
    with TestClient(create_app(config)) as client:
        assert client.get(SETTINGS, headers=ADMIN).status_code == 503


def test_migration_seeds_prd_defaults(client):
    response = client.get(SETTINGS, headers=ADMIN)
    assert response.status_code == 200
    data = response.json()
    assert (data["width"], data["height"], data["frames_per_second"]) == (1080, 1920, 30)
    assert (data["min_duration_seconds"], data["max_duration_seconds"]) == (30, 60)
    assert (data["publishing_time"], data["timezone"], data["daily_video_count"]) == (
        "08:00", "Asia/Kolkata", 1
    )
    assert data["approval_mode"] == "manual"
    assert data["visibility"] == "private"
    assert data["daily_budget_inr"] == 0.0
    assert data["narration_voice"] == "af_heart"


def test_patch_persists_on_restart_and_preserves_omitted_fields(migrated_database, app_config):
    changes = {
        "niche": "Space education",
        "preferred_sources": ["https://example.org/feed"],
        "publishing_time": "09:15",
        "min_duration_seconds": 65,
        "max_duration_seconds": 90,
    }
    with TestClient(create_app(app_config)) as client:
        original = client.get(SETTINGS, headers=ADMIN).json()
        response = client.patch(SETTINGS, headers=ADMIN, json=changes)
        assert response.status_code == 200
        assert response.json() == original | changes

    with TestClient(create_app(app_config)) as restarted:
        assert restarted.get(SETTINGS, headers=ADMIN).json() == original | changes
        response = restarted.patch(SETTINGS, headers=ADMIN, json={"niche": None})
        assert response.status_code == 200
        assert response.json() == original | changes | {"niche": None}


@pytest.mark.parametrize(
    "patch",
    [
        {"timezone": "Mars/Olympus"},
        {"publishing_time": "25:00"},
        {"min_duration_seconds": 61},
        {"niche": "  "},
        {"visibility": None},
        {"unknown": True},
        {"preferred_sources": ["file:///private/feed"]},
        {"preferred_sources": ["https://example-user:example-password@example.org/feed"]},
        {"daily_video_count": -1},
    ],
)
def test_invalid_patch_does_not_modify_settings(client, patch):
    original = client.get(SETTINGS, headers=ADMIN).json()
    response = client.patch(SETTINGS, headers=ADMIN, json=patch)
    assert response.status_code == 422
    assert "example-password" not in response.text
    assert client.get(SETTINGS, headers=ADMIN).json() == original


def test_simultaneous_updates_cannot_silently_overwrite_each_other(client, monkeypatch):
    both_read = Barrier(2, timeout=5)
    read_settings = settings.read_settings

    def synchronized_read(session):
        result = read_settings(session)
        both_read.wait()
        return result

    def patch_niche(niche):
        return client.patch(SETTINGS, headers=ADMIN, json={"niche": niche})

    with monkeypatch.context() as patcher:
        patcher.setattr(settings, "read_settings", synchronized_read)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(patch_niche, ["Geology", "Marine ecology"]))

    assert sorted(result.status_code for result in results) == [200, 409]
    accepted = next(result for result in results if result.status_code == 200)
    assert client.get(SETTINGS, headers=ADMIN).json() == accepted.json()


def test_migration_downgrade_and_reupgrade(client, migrated_database):
    command.downgrade(migrated_database, "base")
    assert client.get(f"{API}/readiness").status_code == 503
    command.upgrade(migrated_database, "head")
    assert client.get(f"{API}/readiness").status_code == 200


def test_offline_migration_sql_creates_a_ready_database(database_url, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOTUBE_DATABASE_URL", database_url)
    sql = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=sql)
    command.upgrade(config, "head", sql=True)
    with closing(sqlite3.connect(tmp_path / "autotube.db")) as connection:
        connection.executescript(sql.getvalue())

    with TestClient(create_app(AppConfig(database_url=database_url))) as client:
        assert client.get(f"{API}/readiness").json() == {"status": "ready"}


def test_research_migration_preserves_existing_settings_and_runs(migrated_database, database_url):
    command.downgrade(migrated_database, "0001_foundation")
    engine = create_database_engine(database_url)
    run_id = "12345678-1234-1234-1234-123456789abc"
    try:
        with Session(engine) as session:
            settings = session.get(ChannelConfigRow, 1)
            settings.settings = settings.settings | {"niche": "Geology"}
            session.execute(text(
                "INSERT INTO workflow_runs (id, status, stage) VALUES (:id, 'queued', 'load_context')"
            ), {"id": run_id})
            session.commit()

        command.upgrade(migrated_database, "head")

        with Session(engine) as session:
            assert session.get(ChannelConfigRow, 1).settings["niche"] == "Geology"
            run = session.get(WorkflowRunRow, run_id)
            assert run.status == "queued"
            assert run.research_mode is None
            assert run.model_requests == 0
    finally:
        engine.dispose()
