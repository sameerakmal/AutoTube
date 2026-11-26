import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents.analytics import analyze, assess_video
from app.agents.provider import ResearchProblem
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.models.database import (
    AnalyticsSnapshotRow, ChannelConfigRow, ModelUsageRow, VideoProductionRow, WorkflowRunRow,
    YouTubeConnectionRow, YouTubePublicationRow, YouTubeUploadRow,
)
from app.schemas.research import ResearchMode
from app.schemas.settings import ChannelSettings
from app.schemas.strategy import AnalyticsSnapshot, EditorialDirection
from app.services.research_runs import ResearchRunner
from app.services.strategies import decide_strategy, propose_strategy, recommendations
from app.services.youtube_analytics import METRICS, REPORTS_API, YouTubeAnalytics
from app.services.youtube_oauth import Grant, YouTubeOAuth
from app.tools.youtube import ANALYTICS_SCOPE, SCOPES

CHANNEL = "UC" + "c" * 22
REMOTE = "sample12345"
NOW = datetime(2026, 11, 26, 9, tzinfo=UTC)


@pytest.fixture
def synthetic():
    path = Path(__file__).resolve().parents[2] / "fixtures" / "analytics_synthetic.json"
    fixture = json.loads(path.read_text())
    assert fixture["source"] == "synthetic"
    videos = []
    for row in fixture["videos"]:
        metrics = {name: row[name] for name in METRICS if name in row}
        snapshot = AnalyticsSnapshot(
            id=uuid4(), video_id=uuid4(), collected_at=NOW, visibility="public", first_week=True,
            status="partial", metrics=metrics, missing_metrics=[name for name in METRICS if name not in metrics],
        )
        videos.append(assess_video(snapshot, **{name: value for name, value in row.items() if name not in metrics}))
    return videos


@pytest.fixture
def environment(migrated_database, database_url, tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.youtube_analytics.utc_now", lambda: NOW)
    monkeypatch.setattr("app.services.youtube_oauth.utc_now", lambda: NOW)
    config = AppConfig(
        _env_file=None, database_url=database_url, youtube_client_id="fixture-client",
        youtube_client_secret="fixture-secret", youtube_token_key=Fernet.generate_key().decode(),
        youtube_checkpoint_path=tmp_path / "youtube.db", research_checkpoint_path=tmp_path / "research.db",
    )
    engine = create_database_engine(database_url)
    video_id = uuid4()
    research_id = str(uuid4())
    with Session(engine) as session, httpx.Client() as client:
        row = YouTubeConnectionRow(id=1, channel_id=CHANNEL, uploads_playlist_id="uploads")
        YouTubeOAuth(engine, config, client).save_grant(row, Grant("fixture", "refresh", NOW + timedelta(hours=1)))
        session.add(row)
        session.add(WorkflowRunRow(id=research_id, status="succeeded", stage="evaluate_script", research_mode="live"))
        session.flush()
        session.add(VideoProductionRow(
            id=str(video_id), research_run_id=research_id, status="succeeded", stage="check_quality", input_data={},
        ))
        session.flush()
        session.add(YouTubePublicationRow(
            video_id=str(video_id), status="uploaded", revision=1, review_round=1, artifact_sha256="0" * 64,
            size_bytes=1, metadata_draft={}, metadata_source="fixture", credits=[], references=[], disclosure="",
        ))
        session.flush()
        session.add(YouTubeUploadRow(
            video_id=str(video_id), channel_id=CHANNEL, artifact_sha256="0" * 64, marker="fixture",
            youtube_video_id=REMOTE, actual_visibility="private",
        ))
        settings = session.get(ChannelConfigRow, 1)
        settings.settings = settings.settings | {
            "daily_api_request_limit": 10, "niche": "Space science", "preferred_sources": ["https://www.nasa.gov/feed/"],
        }
        session.commit()
    yield engine, config, video_id
    engine.dispose()


def mock_video():
    return httpx.Response(200, json={"items": [{
        "id": REMOTE, "snippet": {"channelId": CHANNEL, "publishedAt": "2026-11-25T10:00:00Z"},
        "status": {"privacyStatus": "private"},
    }]})


def test_metrics_are_mapped_by_header_and_legacy_grant_is_tried(environment):
    engine, config, video_id = environment
    calls = []

    def handle(request):
        assert request.method == "GET"
        calls.append(request.url.path)
        if request.url.host == "www.googleapis.com":
            return mock_video()
        assert str(request.url.copy_with(query=None)) == REPORTS_API
        assert request.url.params["filters"] == f"video=={REMOTE}"
        assert request.url.params["ids"] == f"channel=={CHANNEL}"
        assert request.url.params["metrics"].split(",") == list(METRICS)
        assert "dimensions" not in request.url.params
        return httpx.Response(200, json={
            "columnHeaders": [{"name": item} for item in ("likes", "views", "shares", "averageViewPercentage")],
            "rows": [[0, 12, None, 106.4]],
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        service = YouTubeAnalytics(YouTubeOAuth(engine, config, client))
        snapshot = service.collect(video_id)
        assert snapshot.status == "partial"
        assert snapshot.visibility == "private" and not snapshot.first_week
        assert snapshot.metrics == {"views": 12, "likes": 0, "averageViewPercentage": 106.4}
        assert "shares" in snapshot.missing_metrics and "likes" not in snapshot.missing_metrics
        assert service.collect(video_id) == snapshot
    assert calls == ["/youtube/v3/videos", "/v2/reports"]
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(AnalyticsSnapshotRow)) == 1


def test_expired_access_token_refreshes_once_for_analytics(environment):
    engine, config, video_id = environment
    with Session(engine) as session, httpx.Client() as client:
        YouTubeOAuth(engine, config, client).save_grant(
            session.get(YouTubeConnectionRow, 1),
            Grant("expired", "refresh", NOW - timedelta(seconds=1), (*SCOPES, ANALYTICS_SCOPE)),
        )
        session.commit()
    calls = []

    def handle(request):
        calls.append(request.method)
        if request.method == "POST":
            assert request.url.host == "oauth2.googleapis.com"
            return httpx.Response(200, json={"access_token": "new", "expires_in": 3600, "token_type": "Bearer"})
        assert request.headers["authorization"] == "Bearer new"
        return mock_video() if request.url.host == "www.googleapis.com" else httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = YouTubeAnalytics(YouTubeOAuth(engine, config, client)).collect(video_id)
    assert result.status == "delayed" and result.reason == "no_report_rows_yet"
    assert result.metrics == {}
    assert calls == ["POST", "GET", "GET"]


def test_transient_retry_then_quota_defer_survives_restart(environment, monkeypatch):
    engine, config, video_id = environment
    wait = Mock()
    monkeypatch.setattr("app.services.youtube_analytics.sleep", wait)
    calls = []

    def handle(request):
        calls.append(request.url.host)
        if request.url.host == "www.googleapis.com":
            return mock_video()
        if len(calls) == 2:
            return httpx.Response(503, headers={"Retry-After": "1"})
        return httpx.Response(429, headers={"Retry-After": "42"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = YouTubeAnalytics(YouTubeOAuth(engine, config, client)).collect(video_id)
        assert result.reason == "analytics_quota" and result.retry_at == NOW + timedelta(seconds=42)
        restarted = YouTubeAnalytics(YouTubeOAuth(engine, config, client))
        assert restarted.collect(video_id).reason == "analytics_quota"
    assert len(calls) == 3
    wait.assert_called_once_with(1.0)


def test_scope_is_added_only_on_requested_oauth_flow(environment):
    engine, config, _ = environment
    with httpx.Client() as client:
        oauth = YouTubeOAuth(engine, config, client)
        everyday, _ = oauth.begin()
        upgraded, browser = oauth.begin(analytics=True)
        default = parse_qs(urlsplit(everyday).query)
        additional = parse_qs(urlsplit(upgraded).query)
        assert default["scope"] == [" ".join(SCOPES)]
        assert additional["scope"] == [" ".join((*SCOPES, ANALYTICS_SCOPE))]
        assert additional["include_granted_scopes"] == ["true"]
        assert oauth.consume(additional["state"][0], browser).endswith(":analytics")


def test_missing_permission_is_distinct_from_empty_rows(environment):
    engine, config, video_id = environment

    def handle(request):
        if request.url.host == "www.googleapis.com":
            return mock_video()
        return httpx.Response(403, json={"error": {"details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = YouTubeAnalytics(YouTubeOAuth(engine, config, client)).collect(video_id)
    assert result.reason == "analytics_scope_required" and result.status == "unavailable"


def test_synthetic_cohorts_support_hypotheses_and_small_samples_do_not(synthetic):
    report = analyze(synthetic, source="synthetic")
    assert report.source == "synthetic"
    for dimension in ("topic_family", "hook_style", "duration", "visual_style"):
        assert any(
            item.status == "observed" and item.metric == "averageViewPercentage" and item.dimension == dimension
            for item in report.comparisons
        )
    assert all(item.status == "insufficient" for item in analyze(synthetic[:5], source="synthetic").comparisons)

    ideas = [
        EditorialDirection(
            topic="A rock sample in a wind tunnel", topic_family="Planetary geology", hook="How could it move?",
            duration_seconds=35, pacing="Use a short reveal.", visual_style="macro still life",
        ),
        EditorialDirection(
            topic="Mapping a fictional star chart", topic_family="Chart reading", hook="Could you navigate it?",
            duration_seconds=52, pacing="Pause after the reveal.", visual_style="editorial 3D",
        ),
    ]
    chosen, evidence = recommendations(
        ideas, report, {"planetary geology": "Planetary geology"}, ChannelSettings(),
    )
    assert [item.intent for item in chosen] == ["explore", "revisit"]
    assert chosen[1].confidence > chosen[0].confidence
    assert set(map(str, chosen[1].evidence_ids)) == set(evidence)
    assert len(evidence) == 6
    assert chosen[1].duration_seconds == 32


@pytest.mark.parametrize("second_succeeds", [True, False])
def test_strategy_groq_quota_uses_gemini_or_local_and_requires_approval(environment, second_succeeds):
    engine, base, _ = environment
    config = AppConfig.model_validate(base.model_dump() | {
        "groq_api_key": uuid4().hex, "groq_free_tier_confirmed": True,
        "gemini_api_key": uuid4().hex, "gemini_free_tier_confirmed": True,
    })
    calls = []
    ideas = {"directions": [
        {
            "topic": topic, "topic_family": family, "hook": "What could it show?", "duration_seconds": 40,
            "pacing": "Reveal the object, then explain one detail.", "visual_style": "editorial 3D",
        }
        for topic, family in [("A model for eclipses", "Orbits"), ("How mirrors make a telescope", "Optics")]
    ]}

    def handle(request):
        calls.append(request.url.host)
        assert b"engagedViews" not in request.content
        if request.url.host == "api.groq.com" or not second_succeeds:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json={"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(ideas)}]},
        }]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = propose_strategy(engine, config, client)
    assert calls == ["api.groq.com", "generativelanguage.googleapis.com"]
    assert result.provider == ("gemini" if second_succeeds else "local")
    assert result.evidence == {} and all(item.confidence == 0.25 for item in result.recommendations)
    runner = ResearchRunner(engine, config)
    with pytest.raises(ResearchProblem, match="Approve"):
        runner.create(ResearchMode.LIVE, strategy_id=result.id)
    approved = decide_strategy(engine, result.id, 0, "Synthetic test approval.")
    assert approved.decision.recommendation_index == 0
    with pytest.raises(ResearchProblem, match="recorded decision"):
        decide_strategy(engine, result.id, None, "Duplicate decision.")
    run_id = runner.create(ResearchMode.LIVE, strategy_id=result.id)
    assert runner.load(run_id).strategy.topic == result.recommendations[0].topic
    with Session(engine) as session:
        assert session.get(WorkflowRunRow, str(run_id)).strategy["strategy_id"] == str(result.id)
        assert session.scalar(select(func.sum(ModelUsageRow.requests))) == 2


def test_approved_direction_reaches_agents_and_survives_checkpoint(environment, monkeypatch, tmp_path):
    from contextlib import contextmanager

    from app.agents.offline import OfflineResearch
    from app.agents.provider import ModelTask
    from app.agents.visual_director import direct_visuals, shot_targets
    from app.graph.state import RunStatus
    from app.services.video_runs import VideoRunner

    engine, config, _ = environment

    class FixtureAgents(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.TOPICS:
                assert payload["approved_editorial_direction"]["topic"] == guidance.topic
            if task is ModelTask.SCRIPT:
                assert payload["approved_editorial_direction"] == guidance.model_dump(
                    include={"hook", "pacing", "duration_seconds"},
                )
            return super().generate(task, payload, schema)

    @contextmanager
    def providers(self, state):
        agents = FixtureAgents()
        yield agents, agents

    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("Cold start must be local"))) as client:
        draft = propose_strategy(engine, config, client)
    decide_strategy(engine, draft.id, 0, "Synthetic strategy feedback fixture.")
    guidance = draft.recommendations[0]

    monkeypatch.setattr(ResearchRunner, "providers", providers)
    monkeypatch.setattr(ResearchRunner, "require_live_credentials", lambda self: None)
    research = ResearchRunner(engine, config)
    run_id = research.create(ResearchMode.LIVE, strategy_id=draft.id)
    assert research.resume(run_id).status is RunStatus.SUCCEEDED
    assert ResearchRunner(engine, config).load(run_id).strategy.strategy_id == draft.id
    video = VideoRunner(engine, config)
    inputs = video.load(video.create(run_id)).inputs
    assert inputs.strategy.strategy_id == draft.id
    targets = shot_targets(inputs)

    def visual_response(request):
        payload = json.loads(request.content)
        visual_payload = json.loads(payload["messages"][-1]["content"])
        assert guidance.visual_style == "macro still life"
        assert "Macro still-life illustration" in visual_payload["style"]
        assert str(draft.id) not in json.dumps(visual_payload)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"shots": [
                {"prompt": f"Fixture view {index}", "motion": "push_in", "transition": "cut"}
                for index in range(len(targets))
            ]}),
        }}]})

    model_config = AppConfig.model_validate(config.model_dump() | {
        "groq_api_key": uuid4().hex, "groq_free_tier_confirmed": True,
    })
    with httpx.Client(transport=httpx.MockTransport(visual_response)) as client:
        plan = direct_visuals(model_config, client, inputs, targets, tmp_path, Mock(), Mock())
    assert plan and len(plan.shots) == len(targets)


def test_revoked_oauth_removes_cached_analytics(environment, monkeypatch):
    engine, config, video_id = environment
    calls = []

    def handle(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return mock_video() if request.url.host == "www.googleapis.com" else httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        service = YouTubeAnalytics(YouTubeOAuth(engine, config, client))
        assert service.collect(video_id).reason == "no_report_rows_yet"
        later = NOW + timedelta(hours=13)
        monkeypatch.setattr("app.services.youtube_analytics.utc_now", lambda: later)
        monkeypatch.setattr("app.services.youtube_oauth.utc_now", lambda: later)
        assert service.collect(video_id).reason == "youtube_reconnect"
    assert calls == ["GET", "GET", "POST"]
    with Session(engine) as session:
        assert session.get(YouTubeConnectionRow, 1).encrypted_tokens is None
        assert session.scalar(select(func.count()).select_from(AnalyticsSnapshotRow)) == 0
