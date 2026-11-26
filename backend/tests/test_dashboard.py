from datetime import timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.agents.provider import utc_now
from app.core.config import AppConfig
from app.main import create_app
from app.models.database import ChannelConfigRow, WorkflowRunRow
from app.schemas.research import ResearchMode
from app.services.research_runs import ResearchRunner

API = "/api/v1"
DASH = API + "/dashboard"
PASSWORD = "fixture-dashboard-password"
ORIGIN = "http://localhost:8000"
BROWSER = {"Origin": ORIGIN, "X-AutoTube-Dashboard": "1"}


def test_dashboard_password_session_security_and_scope(migrated_database, database_url):
    config = AppConfig(
        _env_file=None, database_url=database_url, dashboard_password=PASSWORD,
        admin_token="test-admin-bearer-only", groq_api_key="mock-provider-secret",
    )
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        assert client.get(DASH + "/overview").status_code == 401
        assert client.post(DASH + "/session", json={"password": PASSWORD}).status_code == 403
        assert client.post(DASH + "/session", headers=BROWSER | {"Origin": "https://other.invalid"},
                           json={"password": PASSWORD}).status_code == 403
        assert client.post(DASH + "/session", headers=BROWSER | {"Origin": "http://[localhost"},
                           json={"password": PASSWORD}).status_code == 403
        signed_in = client.post(DASH + "/session", headers=BROWSER, json={"password": PASSWORD})
        assert signed_in.status_code == 200
        cookie = signed_in.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/api/v1" in cookie
        assert PASSWORD not in signed_in.text
        settings = client.get(DASH + "/settings")
        assert settings.status_code == 200 and settings.headers["Cache-Control"] == "no-store"
        assert "mock-provider-secret" not in settings.text and "test-admin-bearer-only" not in settings.text
        assert settings.json()["providers"] == {"groq": "unavailable", "gemini": "unavailable", "cloudflare": "unavailable"}
        assert settings.json()["quota"]["used"] == 0
        assert settings.json()["youtube"]["uploads_enabled"] is False
        assert settings.json()["youtube"]["nonprivate_enabled"] is False
        assert client.get(API + "/settings").status_code == 401
        assert client.get(API + "/videos").status_code == 200
        assert client.post(DASH + "/runs", json={"request_id": str(uuid4())}).status_code == 403
        analytics = client.get(DASH + "/analytics").json()
        assert analytics["report"]["source"] == "youtube"
        assert analytics["report"]["reason"] == "youtube_reconnect"
        assert analytics["report"]["videos"] == analytics["history"] == []
        assert client.delete(DASH + "/session", headers=BROWSER).status_code == 204
        assert client.get(DASH + "/overview").status_code == 401
    with TestClient(create_app(config), base_url="https://dashboard.example.test") as client:
        response = client.post(DASH + "/session", headers=BROWSER | {"Origin": "https://dashboard.example.test"},
                               json={"password": PASSWORD})
        assert "Secure" in response.headers["set-cookie"]


def test_dashboard_job_is_idempotent_and_uses_daily_guard(migrated_database, database_url, tmp_path, monkeypatch):
    from app.services import dashboard_jobs

    config = AppConfig(_env_file=None, database_url=database_url, admin_token="test-admin",
                       research_checkpoint_path=tmp_path / "research.db", groq_api_key="fixture",
                       groq_free_tier_confirmed=True, llm_primary_provider="groq")
    headers = {"Authorization": "Bearer test-admin"}
    executions = []
    monkeypatch.setattr(dashboard_jobs, "execute", lambda *args: executions.append(args[-1]))
    with TestClient(create_app(config)) as client:
        with Session(client.app.state.engine) as session:
            row = session.get(ChannelConfigRow, 1)
            row.settings = row.settings | {
                "niche": "Astronomy", "daily_api_request_limit": 20,
                "preferred_sources": ["https://www.nasa.gov/feed/"],
            }
            session.commit()
        run_id = uuid4()
        body = {"request_id": str(run_id), "topic": "The lunar far side"}
        assert client.post(DASH + "/runs", headers=headers, json=body).status_code == 202
        with Session(client.app.state.engine) as session:
            row = session.get(WorkflowRunRow, str(run_id))
            row.status = "running"
            session.commit()
        repeated = client.post(DASH + "/runs", headers=headers, json=body)
        assert repeated.status_code == 202 and repeated.json() == {"id": str(run_id)}
        assert executions == [run_id]
        assert client.post(DASH + "/runs", headers=headers, json=body | {"topic": "Sun"}).status_code == 409
        assert client.post(DASH + "/runs", headers=headers, json={"request_id": str(uuid4())}).status_code == 409
        detail = client.get(DASH + f"/runs/{run_id}", headers=headers).json()
        assert detail["topic"] == "The lunar far side" and detail["resumable"]
        assert client.post(DASH + f"/runs/{run_id}/resume", headers=headers).status_code == 202
        assert executions == [run_id, run_id]


def test_checkpoint_history_and_terminal_failure(migrated_database, database_url, tmp_path):
    config = AppConfig(_env_file=None, database_url=database_url, admin_token="test-admin",
                       research_checkpoint_path=tmp_path / "research.db")
    with TestClient(create_app(config)) as client:
        engine = client.app.state.engine
        runner = ResearchRunner(engine, config)
        run = runner.create(ResearchMode.OFFLINE)
        runner.resume(run)
        headers = {"Authorization": "Bearer test-admin"}
        result = client.get(DASH + f"/runs/{run}", headers=headers)
        assert result.status_code == 200
        detail = result.json()
        assert detail["checkpoints"] and detail["retries"]
        assert any("generate_script" in checkpoint["next"] for checkpoint in detail["checkpoints"])
        assert detail["scripts"][0]["evaluation"]["passed"] is False
        assert detail["scripts"][-1]["evaluation"]["passed"] is True
        assert detail["resumable"] is False
        with Session(engine) as session:
            session.add(WorkflowRunRow(id=str(uuid4()), status="failed", stage="select_topic", research_mode="live",
                                       updated_at=utc_now() + timedelta(seconds=5),
                                       research_error={"message": "Provider unavailable"}))
            session.commit()
        failed = client.get(DASH + "/overview", headers=headers).json()["latest"]
        assert failed["status"] == "failed"
        detail = client.get(DASH + "/runs/" + failed["id"], headers=headers).json()
        assert not detail["resumable"] and detail["unavailable"]


def test_approved_strategy_history_only_lists_applied_workflows(migrated_database, database_url):
    from app.models.database import StrategyRunRow

    config = AppConfig(_env_file=None, database_url=database_url, admin_token="test-admin")
    strategy_id, run_id = uuid4(), uuid4()
    headers = {"Authorization": "Bearer test-admin"}
    recommendation = {
        "topic": "Lunar phases", "topic_family": "Astronomy", "intent": "explore",
        "hook": "Why does the Moon change shape?", "duration_seconds": 45, "pacing": "Slow reveal",
        "visual_style": "editorial 3D", "confidence": 0.25, "rationale": "An exploratory direction without analytics.",
    }
    with TestClient(create_app(config)) as client:
        with Session(client.app.state.engine) as session:
            session.add(StrategyRunRow(id=str(strategy_id), provider="local", reason="cold_start",
                                       recommendations=[recommendation], evidence={}))
            session.add(WorkflowRunRow(id=str(run_id), status="queued", stage="load_context", research_mode="live",
                                       strategy={"strategy_id": str(strategy_id)}))
            session.commit()
        assert client.get(DASH + "/strategies?approved=true", headers=headers).json() == []
        decision = client.post(DASH + f"/strategies/{strategy_id}/decision", headers=headers,
                               json={"recommendation_index": 0, "note": "Try this topic."})
        assert decision.status_code == 200
        items = client.get(DASH + "/strategies?approved=true", headers=headers).json()
        assert len(items) == 1 and items[0]["applied"][0]["id"] == str(run_id)
        assert items[0]["evidence"] == {}
