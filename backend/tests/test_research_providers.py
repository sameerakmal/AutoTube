import json
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from app.agents import gemini
from app.agents.gemini import ENDPOINT, GeminiModel
from app.agents.provider import ModelTask, ResearchProblem
from app.schemas.research import TopicProposals
from app.schemas.settings import ChannelSettings
from app.tools.research_sources import ApprovedRssSources, parse_feed

FEED = "https://www.nasa.gov/feed/"
SAMPLE_FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>Sample article</title>
    <link>https://www.nasa.gov/sample/</link>
    <description><![CDATA[<p>A &amp; B.</p> <p>Another sentence.</p>]]></description>
    <pubDate>Wed, 25 Nov 2026 00:00:00 +0000</pubDate>
  </item>
  <item><title>Offsite</title><link>https://source.example/entry</link>
  <description>External entry.</description></item>
</channel></rss>"""


def test_feed_parser_retains_approved_source_attribution():
    documents = parse_feed(SAMPLE_FEED, {"www.nasa.gov"})
    assert len(documents) == 1
    source = documents[0]
    assert str(source.url) == "https://www.nasa.gov/sample/"
    assert source.text == "A & B. Another sentence."
    assert source.published_at.isoformat() == "2026-11-25T00:00:00+00:00"


def test_feed_parser_rejects_dtd():
    with pytest.raises(ResearchProblem, match="invalid or unsafe"):
        parse_feed(b"<!DOCTYPE rss><rss/>", {"www.nasa.gov"})


def test_rss_never_follows_redirects_or_fetches_unapproved_urls():
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://unapproved.example/"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        loader = ApprovedRssSources(client)
        with pytest.raises(ResearchProblem, match="supported RSS feed"):
            loader.discover(ChannelSettings(preferred_sources=["https://unknown.example/rss"]))
        assert requests == []
        with pytest.raises(ResearchProblem, match="No usable entries"):
            loader.discover(ChannelSettings(preferred_sources=[FEED]))
        assert requests == [FEED]


def test_gemini_posts_a_tool_free_schema_and_accounts_for_transient_attempts(monkeypatch):
    reserve = Mock()
    wait = Mock()
    monkeypatch.setattr(gemini, "sleep", wait)
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == ENDPOINT
        assert request.headers["x-goog-api-key"] == "fixture-key"
        data = json.loads(request.content)
        assert "tools" not in data
        schema = data["generationConfig"]["responseJsonSchema"]
        assert "title" in schema["$defs"]["TopicProposal"]["properties"]
        if len(requests) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"text": "private model thought", "thought": True},
                {"text": '{"candidates":[]}'},
            ]}}],
            "usageMetadata": {"promptTokenCount": 21, "candidatesTokenCount": 9, "thoughtsTokenCount": 2},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        model = GeminiModel(client, SecretStr("fixture-key"), reserve, retry_limit=2)
        result, usage = model.generate(ModelTask.TOPICS, {"sources": []}, TopicProposals)
    assert result.candidates == []
    assert (usage.requests, usage.input_tokens, usage.output_tokens) == (2, 21, 11)
    assert reserve.call_count == 2
    wait.assert_called_once_with(0.5)


def test_gemini_pauses_on_429_without_exposing_provider_body_or_retrying():
    reserve = Mock()
    transport = httpx.MockTransport(lambda request: httpx.Response(429, text="sensitive response"))
    with httpx.Client(transport=transport) as client:
        model = GeminiModel(client, SecretStr("fixture-key"), reserve, retry_limit=2)
        with pytest.raises(ResearchProblem, match="quota") as caught:
            model.generate(ModelTask.TOPICS, {}, TopicProposals)
    assert caught.value.pause
    assert caught.value.code == "provider_quota"
    assert reserve.call_count == 1
    assert "sensitive response" not in str(caught.value)


def test_groq_uses_strict_structured_output_and_counts_tokens():
    from app.agents.groq import ENDPOINT as GROQ_ENDPOINT, GroqModel
    from app.schemas.research import ScriptReview

    reserve, record = Mock(), Mock()

    def handler(request):
        assert str(request.url) == GROQ_ENDPOINT
        assert request.headers["Authorization"] == "Bearer fixture-key"
        payload = json.loads(request.content)
        assert payload["model"] == "openai/gpt-oss-120b"
        assert "tools" not in payload
        output = payload["response_format"]["json_schema"]
        assert output["strict"] is True
        assert output["schema"]["additionalProperties"] is False
        assert output["schema"]["required"] == list(output["schema"]["properties"])
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 6},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        model = GroqModel(client, SecretStr("fixture-key"), reserve, 0, record)
        with pytest.raises(ResearchProblem) as caught:
            model.generate(ModelTask.REVIEW, {}, ScriptReview)
    assert caught.value.code == "invalid_model_output"
    assert caught.value.usage.input_tokens == 25
    assert caught.value.usage.output_tokens == 6
    reserve.assert_called_once()
    record.assert_called_once_with(caught.value.usage)


def test_router_falls_back_and_honors_circuit_and_retry_after(monkeypatch):
    from app.agents import routing
    from app.graph.state import ApiUsage

    time = 10.0
    monkeypatch.setattr(routing, "monotonic", lambda: time)
    primary = Mock(name="groq")
    primary.name = "primary-model"
    fallback = Mock(name="gemini")
    fallback.name = "fallback-model"
    result = TopicProposals(candidates=[])
    primary.generate.side_effect = [
        ResearchProblem("provider_quota", "quota", pause=True, retry_after=4, usage=ApiUsage(requests=1)),
        (result, ApiUsage(requests=1)),
    ]
    fallback.generate.return_value = result, ApiUsage(requests=1, input_tokens=10)
    model = routing.RoutedModel([
        ("groq", primary, routing.Circuit()), ("gemini", fallback, routing.Circuit()),
    ])
    assert model.generate(ModelTask.TOPICS, {}, TopicProposals)[0] == result
    assert model.provider == "gemini"
    assert set(model.last_usage) == {"primary-model", "fallback-model"}
    model.generate(ModelTask.TOPICS, {}, TopicProposals)
    primary.generate.assert_called_once()
    time += 4
    model.generate(ModelTask.TOPICS, {}, TopicProposals)
    assert model.provider == "groq"
    assert primary.generate.call_count == 2


def test_router_does_not_fallback_on_shared_budget():
    from app.agents.routing import Circuit, RoutedModel

    primary, fallback = Mock(), Mock()
    primary.name = "primary-model"
    fallback.name = "fallback-model"
    primary.generate.side_effect = ResearchProblem("daily_request_limit", "budget exhausted", pause=True)
    model = RoutedModel([("groq", primary, Circuit()), ("gemini", fallback, Circuit())])
    with pytest.raises(ResearchProblem, match="budget exhausted"):
        model.generate(ModelTask.TOPICS, {}, TopicProposals)
    fallback.generate.assert_not_called()


def test_groq_waits_for_token_headroom_from_response_headers(monkeypatch):
    from app.agents import groq

    wait = Mock()
    monkeypatch.setattr(groq, "sleep", wait)
    monkeypatch.setattr(groq, "monotonic", lambda: 15.0)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers={
        "x-ratelimit-limit-tokens": "8000",
        "x-ratelimit-remaining-tokens": "400",
        "x-ratelimit-reset-tokens": "57s",
    }, json={}))
    with httpx.Client(transport=transport) as client:
        model = groq.GroqModel(client, SecretStr("fixture-key"), Mock(), 0)
        model.send({})
        wait.assert_not_called()
        model.send({})
    wait.assert_called_once()
    assert 11 < wait.call_args.args[0] < 13
