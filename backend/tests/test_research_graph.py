import json
from contextlib import contextmanager
from email.utils import format_datetime
from hashlib import sha256
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.agents.gemini import ENDPOINT, MODEL
from app.agents.offline import OfflineResearch
from app.agents.provider import ModelTask, ResearchProblem, utc_now, validate_output
from app.agents.research import rank_topics
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.graph.research import build_research_graph
from app.graph.state import ApiUsage, RunStatus, WorkflowStage, WorkflowState
from app.models.database import ChannelConfigRow
from app.schemas.research import (
    EvidenceProposals, ResearchMode, RevisionTarget, ScriptDraft, ScriptReview, TopicProposals,
)
from app.schemas.settings import ChannelSettings
from app.services import research_runs
from app.services.research_runs import ResearchRunner, reserve_model_request, workspace_lock


def execute(model, **settings):
    state = WorkflowState(
        run_id=uuid4(), channel_config=ChannelSettings(niche="Space education", **settings)
    )
    graph = build_research_graph(model, OfflineResearch()).compile()
    return WorkflowState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])


def test_offline_revises_unsupported_hook_before_accepting_script():
    state = execute(OfflineResearch())
    assert state.status is RunStatus.SUCCEEDED
    first, second = state.script_versions
    assert not first.evaluation.passed
    assert first.evaluation.revision_target is RevisionTarget.SCRIPT
    assert second.evaluation.passed
    assert 30 <= second.evaluation.estimated_duration_seconds <= 60
    assert state.retries == {WorkflowStage.GENERATE_SCRIPT: 1}
    assert state.api_usage["offline_fixture"].requests == 0


def test_critic_revision_limit_is_enforced():
    state = execute(OfflineResearch(), retry_limit=0)
    assert state.status is RunStatus.FAILED
    assert state.errors[-1].code == "revision_limit"
    assert len(state.script_versions) == 1


def test_research_rejects_fabricated_quotes_and_expands_evidence_search():
    class OneBadEvidenceResponse(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.EVIDENCE and not payload["retry"]:
                return schema.model_validate({
                    "excerpts": [{"source_id": "demo_moon", "excerpt": "This is absent from the source."}]
                }), ApiUsage()
            return super().generate(task, payload, schema)

    state = execute(OneBadEvidenceResponse())
    assert state.status is RunStatus.SUCCEEDED
    assert WorkflowStage.COLLECT_EVIDENCE not in state.retries
    assert any("fewer than two verified excerpts" in note for note in state.research_notes)
    assert any("Recovered" in note for note in state.research_notes)
    by_id = {source.source_id: source.text for source in state.sources}
    assert all(item.excerpt in by_id[item.source_id] for item in state.evidence)


def test_insufficient_sources_produce_a_terminal_failure():
    class NoEvidence(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.EVIDENCE:
                return schema.model_validate({"excerpts": []}), ApiUsage()
            return super().generate(task, payload, schema)

    state = execute(NoEvidence(), retry_limit=100)
    assert state.status is RunStatus.FAILED
    assert state.retries == {}
    assert len(state.topic_attempts) == len(state.topic_candidates)
    assert any("Switched to" in note for note in state.research_notes)
    assert state.errors[-1].code == "insufficient_evidence"
    assert not state.script_versions


def test_critic_contradiction_returns_to_research():
    class Contradiction(OfflineResearch):
        def generate(self, task, payload, schema):
            result, usage = super().generate(task, payload, schema)
            if task is ModelTask.REVIEW and "green cheese" in payload["script"]["hook"]["narration"]:
                data = result.model_dump()
                data["segments"][0]["verdict"] = "contradicted"
                return schema.model_validate(data), usage
            return result, usage

    state = execute(Contradiction())
    assert state.status is RunStatus.SUCCEEDED
    assert state.retries == {WorkflowStage.COLLECT_EVIDENCE: 1}
    assert state.script_versions[0].evaluation.revision_target is RevisionTarget.RESEARCH
    assert state.script_versions[-1].evaluation.passed


def test_critic_cannot_pass_script_with_missing_reviews_or_unknown_citations():
    class IncompleteReview(OfflineResearch):
        def generate(self, task, payload, schema):
            result, usage = super().generate(task, payload, schema)
            if task is ModelTask.SCRIPT:
                data = result.model_dump()
                data["scenes"][0]["evidence_ids"] = ["invented"]
                return schema.model_validate(data), usage
            if task is ModelTask.REVIEW:
                data = result.model_dump()
                data["segments"].pop()
                return schema.model_validate(data), usage
            return result, usage

    state = execute(IncompleteReview(), retry_limit=0)
    evaluation = state.script_versions[0].evaluation
    assert evaluation.score >= 80
    assert any("exactly once" in issue for issue in evaluation.issues)
    assert any("unknown evidence IDs" in issue for issue in evaluation.issues)
    assert not evaluation.passed


def test_invalid_structured_output_is_recorded_and_fails_at_its_stage():
    class InvalidModel(OfflineResearch):
        def generate(self, task, payload, schema):
            return validate_output(schema, {"candidates": "bad"}, ApiUsage(requests=1)), ApiUsage()

    state = execute(InvalidModel())
    assert state.status is RunStatus.FAILED
    assert state.errors[-1].stage is WorkflowStage.SELECT_TOPIC
    assert state.errors[-1].code == "invalid_model_output"
    assert state.api_usage["offline_fixture"].requests == 1


def test_rank_discards_duplicates_restricted_topics_and_unknown_sources():
    fixture = OfflineResearch()
    proposals = TopicProposals.model_validate(fixture.data["topics"]).candidates
    invalid = proposals[0].model_copy(update={"source_ids": ["absent"]})
    sources, _ = fixture.discover(ChannelSettings())
    retained = rank_topics(
        [invalid, *proposals], sources, ["WHY THE MOON CHANGES SHAPE IN THE SKY!"], []
    )
    assert [topic.title for topic in retained] == [proposals[1].title]
    assert rank_topics(proposals, sources, [], ["moon", "lunar face"]) == []


@pytest.fixture
def runner(migrated_database, database_url, tmp_path):
    app_config = AppConfig(
        _env_file=None, database_url=database_url, research_checkpoint_path=tmp_path / "research.db",
        video_checkpoint_path=tmp_path / "video.db",
    )
    engine = create_database_engine(database_url)
    try:
        yield ResearchRunner(engine, app_config)
    finally:
        engine.dispose()


def test_completed_checkpoint_can_be_reopened_without_running_agents(runner, monkeypatch):
    run_id = runner.create(ResearchMode.OFFLINE)
    completed = runner.resume(run_id)
    restarted = ResearchRunner(runner.engine, runner.config)

    def unexpected_call(_):
        pytest.fail("A completed run should require no provider calls")

    monkeypatch.setattr(restarted, "providers", unexpected_call)
    assert restarted.resume(run_id) == completed
    assert restarted.load(run_id) == completed


def test_paused_run_resumes_at_failed_stage_after_reopening_database(runner, monkeypatch):
    tasks = []

    class PausedEvidence(OfflineResearch):
        paused = True

        def generate(self, task, payload, schema):
            tasks.append(task)
            if self.paused and task is ModelTask.EVIDENCE:
                raise ResearchProblem("provider_quota", "Try again later", pause=True)
            return super().generate(task, payload, schema)

    @contextmanager
    def paused_providers(_):
        fixture = PausedEvidence()
        yield fixture, fixture

    @contextmanager
    def resumed_providers(_):
        fixture = PausedEvidence()
        fixture.paused = False
        yield fixture, fixture

    monkeypatch.setattr(runner, "providers", paused_providers)
    run_id = runner.create(ResearchMode.OFFLINE)
    paused = runner.resume(run_id)
    assert paused.status is RunStatus.PAUSED
    assert paused.stage is WorkflowStage.COLLECT_EVIDENCE
    assert paused.errors[-1].retryable
    assert tasks == [ModelTask.TOPICS, ModelTask.EVIDENCE]

    restarted = ResearchRunner(runner.engine, runner.config)
    paused_from_db = restarted.load(run_id)
    assert paused_from_db == paused
    monkeypatch.setattr(restarted, "providers", resumed_providers)
    finished = restarted.resume(run_id)
    assert finished.status is RunStatus.SUCCEEDED
    assert tasks.count(ModelTask.TOPICS) == 1
    assert tasks.count(ModelTask.EVIDENCE) == 2


def test_daily_budget_is_durable_and_counts_before_the_model_call(runner):
    run_id = runner.create(ResearchMode.OFFLINE)
    with Session(runner.engine) as session:
        config = session.get(ChannelConfigRow, 1)
        config.settings = config.settings | {"daily_api_request_limit": 2}
        session.commit()
    reserve_model_request(runner.engine, run_id)
    reserve_model_request(runner.engine, run_id)
    other_engine = create_database_engine(runner.config.database_url)
    try:
        with pytest.raises(ResearchProblem, match="daily model request limit") as caught:
            reserve_model_request(other_engine, run_id)
        assert caught.value.pause
    finally:
        other_engine.dispose()


def test_overlapping_research_runs_are_rejected(runner):
    run_id = runner.create(ResearchMode.OFFLINE)
    with workspace_lock(runner.checkpoint_path):
        with pytest.raises(ResearchProblem, match="Another research run"):
            runner.resume(run_id)
    assert runner.load(run_id).status is RunStatus.QUEUED


def test_live_run_uses_durable_budget_and_resumes_through_mocked_http(runner, monkeypatch):
    fixture = OfflineResearch()
    rss = ET.Element("rss")
    channel = ET.SubElement(rss, "channel")
    mapped_ids = {}
    for entry in fixture.data["sources"]:
        url = f"https://www.nasa.gov/{entry['source_id']}/"
        mapped_ids[entry["source_id"]] = sha256(url.encode()).hexdigest()[:16]
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = entry["title"]
        ET.SubElement(item, "link").text = url
        ET.SubElement(item, "description").text = entry["text"]
        ET.SubElement(item, "pubDate").text = format_datetime(utc_now())
    feed_calls = 0
    model_calls = []
    feed_url = "https://www.nasa.gov/feed/"

    def handler(request):
        nonlocal feed_calls
        if request.method == "GET":
            if str(request.url) != feed_url:
                return httpx.Response(404)
            feed_calls += 1
            return httpx.Response(200, content=ET.tostring(rss))
        assert str(request.url) == ENDPOINT
        body = json.loads(request.content)
        payload = json.loads(body["contents"][0]["parts"][0]["text"])
        fields = body["generationConfig"]["responseJsonSchema"]["properties"]
        if "candidates" in fields:
            task, schema = ModelTask.TOPICS, TopicProposals
        elif "excerpts" in fields:
            task, schema = ModelTask.EVIDENCE, EvidenceProposals
        elif "hook" in fields:
            task, schema = ModelTask.SCRIPT, ScriptDraft
        else:
            task, schema = ModelTask.REVIEW, ScriptReview
        model_calls.append(task)
        response, _ = fixture.generate(task, payload, schema)
        data = response.model_dump(mode="json")
        if task is ModelTask.TOPICS:
            for candidate in data["candidates"]:
                candidate["source_ids"] = [mapped_ids[source_id] for source_id in candidate["source_ids"]]
        if task is ModelTask.EVIDENCE:
            for entry in data["excerpts"]:
                entry["source_id"] = mapped_ids[entry["source_id"]]
        return httpx.Response(200, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(data)}]}}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
        })

    original_client = httpx.Client
    monkeypatch.setattr(
        research_runs.httpx, "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    runner.config = runner.config.model_copy(update={
        "gemini_api_key": SecretStr("fixture-key"), "gemini_free_tier_confirmed": True,
        "llm_primary_provider": "gemini", "llm_fallback_provider": "none",
    })

    with Session(runner.engine) as session:
        config = session.get(ChannelConfigRow, 1)
        config.settings = config.settings | {
            "niche": "Space education", "daily_api_request_limit": 2, "preferred_sources": [feed_url],
        }
        session.commit()

    run_id = runner.create(ResearchMode.LIVE)
    paused = runner.resume(run_id)
    assert paused.status is RunStatus.PAUSED
    assert paused.errors[-1].code == "daily_request_limit"
    assert paused.api_usage[MODEL].requests == 2
    assert model_calls == [ModelTask.TOPICS, ModelTask.EVIDENCE]

    with Session(runner.engine) as session:
        config = session.get(ChannelConfigRow, 1)
        config.settings = config.settings | {"daily_api_request_limit": 6}
        session.commit()
    restarted = ResearchRunner(runner.engine, runner.config)
    completed = restarted.resume(run_id)
    assert completed.status is RunStatus.SUCCEEDED
    assert completed.api_usage[MODEL].requests == 6
    assert completed.api_usage[MODEL].input_tokens == 60
    assert feed_calls == 1
    assert model_calls.count(ModelTask.EVIDENCE) == 1
    assert restarted.load(run_id) == completed


def test_existing_gemini_usage_is_preserved_when_groq_resumes(runner):
    from app.agents.groq import MODEL as GROQ_MODEL
    from app.models.database import WorkflowRunRow
    from app.services.research_runs import adopt_legacy_usage, record_model_tokens

    run_id = runner.create(ResearchMode.OFFLINE)
    with Session(runner.engine) as session:
        settings = session.get(ChannelConfigRow, 1)
        settings.settings = settings.settings | {"daily_api_request_limit": 2}
        session.get(WorkflowRunRow, str(run_id)).research_mode = ResearchMode.LIVE
        session.commit()
    reserve_model_request(runner.engine, run_id)
    previous = runner.load(run_id)
    previous.api_usage[MODEL] = ApiUsage(requests=1, input_tokens=20, output_tokens=4)
    adopt_legacy_usage(runner.engine, previous)
    reserve_model_request(runner.engine, run_id, GROQ_MODEL)
    record_model_tokens(runner.engine, run_id, GROQ_MODEL, ApiUsage(requests=1, input_tokens=16, output_tokens=8))
    restarted = ResearchRunner(runner.engine, runner.config)
    assert restarted.load(run_id).api_usage == {
        MODEL: ApiUsage(requests=1, input_tokens=20, output_tokens=4),
        GROQ_MODEL: ApiUsage(requests=1, input_tokens=16, output_tokens=8),
    }
    with pytest.raises(ResearchProblem, match="daily model request limit"):
        reserve_model_request(runner.engine, run_id, GROQ_MODEL)


def test_recovery_reserves_one_of_five_candidates_for_evergreen():
    fixture = OfflineResearch()
    documents, _ = fixture.discover(ChannelSettings())
    evidence_tasks = []

    class RecoverySources:
        def discover(self, settings):
            return [doc.model_copy(update={"published_at": utc_now()}) for doc in documents], []

        def alternatives(self, topic, sources):
            return [], ["Official article returned HTTP 404."]

        def evergreen(self, urls):
            return documents, []

    class Unverified(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.TOPICS:
                return schema.model_validate({"candidates": [
                    {"title": title, "angle": title, "source_ids": [documents[0].source_id],
                     "relevance": 80, "visual_potential": 80, "educational_value": 80}
                    for title in ["Milky Way", "Ice Giants", "Solar Flares", "Planetary Rings", "Magnetic Fields"]
                ]}), ApiUsage()
            assert task is ModelTask.EVIDENCE
            evidence_tasks.append(payload["topic"]["title"])
            return schema.model_validate({"excerpts": []}), ApiUsage()

    state = WorkflowState(run_id=uuid4(), channel_config=ChannelSettings(niche="Space education"))
    graph = build_research_graph(Unverified(), RecoverySources()).compile()
    result = WorkflowState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.FAILED
    assert result.errors[-1].code == "insufficient_evidence"
    assert result.topic_attempts == evidence_tasks
    assert len(evidence_tasks) == 5 and evidence_tasks[-1] == "How Astronomers Find Exoplanets"
    assert len(result.script_versions) == 0


def test_evergreen_skips_topic_model_when_all_feeds_are_unavailable():
    fixture = OfflineResearch()
    documents, _ = fixture.discover(ChannelSettings())

    class NoFeeds:
        def discover(self, settings):
            return [], ["Approved feed returned HTTP 404."]

        def evergreen(self, urls):
            return documents, []

    class EvergreenModel(OfflineResearch):
        def generate(self, task, payload, schema):
            assert task is not ModelTask.TOPICS
            return super().generate(task, payload, schema)

    state = WorkflowState(run_id=uuid4(), channel_config=ChannelSettings(niche="Space education"))
    graph = build_research_graph(EvergreenModel(), NoFeeds()).compile()
    result = WorkflowState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.SUCCEEDED
    assert any("No recent entries" in note for note in result.research_notes)
    assert any("Evergreen fallback" in note for note in result.research_notes)


def test_requeued_run_keeps_prior_checkpoints_and_daily_identity(runner):
    from langgraph.checkpoint.sqlite import SqliteSaver
    from app.models.database import WorkflowRunRow

    class NoEvidence(OfflineResearch):
        def generate(self, task, payload, schema):
            if task is ModelTask.EVIDENCE:
                return schema.model_validate({"excerpts": []}), ApiUsage()
            response, usage = super().generate(task, payload, schema)
            if task is ModelTask.TOPICS:
                response.candidates = response.candidates[:1]
            return response, usage

    run_id = runner.create(ResearchMode.OFFLINE)
    with SqliteSaver.from_conn_string(str(runner.checkpoint_path)) as saver:
        failed = runner.execute(runner.load(run_id), saver, NoEvidence(), OfflineResearch())
        previous = saver.get({"configurable": {"thread_id": str(run_id)}})
    assert failed.status is RunStatus.FAILED
    with Session(runner.engine) as session:
        row = session.get(WorkflowRunRow, str(run_id))
        row.status, row.stage = RunStatus.QUEUED, WorkflowStage.LOAD_CONTEXT
        session.commit()
    complete = runner.resume(run_id)
    assert complete.run_id == run_id
    assert complete.topic_attempts[:1] == failed.topic_attempts
    assert len(complete.topic_attempts) == 2
    assert complete.selected_topic.title != failed.selected_topic.title
    with SqliteSaver.from_conn_string(str(runner.checkpoint_path)) as saver:
        assert any(item.checkpoint["id"] == previous["id"] for item in saver.list(
            {"configurable": {"thread_id": str(run_id)}},
        ))


def test_live_recovery_selects_only_real_numbered_passages_after_invalid_model_output():
    fixture = OfflineResearch()
    documents, _ = fixture.discover(ChannelSettings())
    real_id = documents[0].source_id
    alternate = documents[1].model_copy(update={"text": (
        "The Moon reflects sunlight as it travels around Earth. "
        "The visible portion of its illuminated side changes over the lunar orbit. "
        "This restricted passage mentions a forbidden subject."
    )})
    tasks = []

    class Sources:
        def discover(self, settings):
            return [documents[0]], []

        def alternatives(self, topic, sources):
            return [alternate], []

    class Model(OfflineResearch):
        def generate(self, task, payload, schema):
            tasks.append(task)
            if task is ModelTask.TOPICS:
                return schema.model_validate({"candidates": [{
                    "title": "Why we see lunar phases", "angle": "Reflected sunlight and the Moon's orbit",
                    "source_ids": [real_id], "relevance": 95, "educational_value": 95, "visual_potential": 90,
                }]}), ApiUsage()
            if task is ModelTask.EVIDENCE:
                raise ResearchProblem("invalid_model_output", "An invalid evidence response")
            if task is ModelTask.SELECT_PASSAGES:
                assert not any("forbidden subject" in item["text"] for item in payload["passages"])
                allowed = [item["id"] for item in payload["passages"] if item["source"] == alternate.title]
                return schema(passage_ids=[0, 999, allowed[0], allowed[0], allowed[1]]), ApiUsage()
            return super().generate(task, payload, schema)

    state = WorkflowState(
        run_id=uuid4(), research_mode=ResearchMode.LIVE,
        channel_config=ChannelSettings(niche="Space education", restricted_topics=["forbidden subject"]),
    )
    result = WorkflowState.model_validate(
        build_research_graph(Model(), Sources()).compile().invoke({"data": state.model_dump(mode="json")})["data"]
    )
    assert tasks[:3] == [ModelTask.TOPICS, ModelTask.EVIDENCE, ModelTask.SELECT_PASSAGES]
    assert len(result.evidence) == 2
    assert all(item.source_id == alternate.source_id and item.excerpt in alternate.text for item in result.evidence)
    assert any("invalid evidence output" in note for note in result.research_notes)
    assert any("Recovered 2 verified excerpts" in note for note in result.research_notes)
