import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from app.agents import visual_director
from app.agents.gemini import ENDPOINT as GEMINI_ENDPOINT
from app.agents.groq import ENDPOINT as GROQ_ENDPOINT
from app.agents.provider import utc_now
from app.agents.visual_director import direct_visuals, shot_targets
from app.core.config import AppConfig
from app.graph.video_state import VideoState
from app.schemas.research import ResearchMode
from app.schemas.video import Cue, MediaAsset, MediaCredit, Narration
from app.services.video_pipeline import VideoPipeline
from app.services.video_render import shot_lengths
from app.tools import cloudflare_images
from app.tools.cloudflare_images import CloudflareImages, ImageLedger
from test_video_pipeline import offline_inputs

ACCOUNT = "ab" * 16


def config(tmp_path, **kwargs):
    return AppConfig(
        _env_file=None, cloudflare_account_id=ACCOUNT, cloudflare_api_token="test-token",
        cloudflare_usage_path=tmp_path / "neurons.db", video_output_dir=tmp_path, **kwargs,
    )


def png(width=720, height=1280):
    buffer = BytesIO()
    Image.new("RGB", (width, height), "#33667a").save(buffer, "PNG")
    return buffer.getvalue()


def test_cloudflare_multipart_usage_and_disk_cache(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path.endswith(cloudflare_images.MODEL)
        assert request.headers["authorization"] == "Bearer test-token"
        for field in (b'name="prompt"', b'name="seed"', b'720', b'1280'):
            assert field in request.read()
        return httpx.Response(200, headers={"cf-ai-neurons": "104.2"}, json={
            "result": {"image": base64.b64encode(png()).decode()},
        })

    settings = config(tmp_path, cloudflare_workers_free_confirmed=True)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = CloudflareImages(settings, client).generate(uuid4(), "hook-1", "a portrait")
        assert result and Image.open(result[0]).size == (720, 1280)
        assert CloudflareImages(settings, client).generate(uuid4(), "scene_1-1", "a portrait") == result
    with sqlite3.connect(settings.cloudflare_usage_path) as ledger:
        assert ledger.execute("SELECT reserved, actual, status FROM image_requests").fetchall() == [(200000, 104200, 200)]
    assert len(requests) == 1


@pytest.mark.parametrize("missing_header", [True, False])
def test_cloudflare_preserves_uncertain_usage_and_rejects_invalid_portrait(tmp_path, monkeypatch, missing_header):
    monkeypatch.setattr(cloudflare_images, "sleep", lambda seconds: None)
    requests = []

    def handle(request):
        requests.append(request)
        headers = {} if missing_header else {"cf-ai-neurons": "104.2"}
        return httpx.Response(200, headers=headers, content=png(512, 512))

    settings = config(tmp_path, cloudflare_workers_free_confirmed=True)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = CloudflareImages(settings, client)
        run_id = uuid4()
        assert provider.generate(run_id, "hook-1", "bad size") is None
        assert provider.generate(run_id, "hook-1", "changed prompt") is None
        if missing_header:
            assert provider.generate(run_id, "closing-1", "new image") is None
    with sqlite3.connect(settings.cloudflare_usage_path) as ledger:
        assert ledger.execute("SELECT SUM(COALESCE(actual, reserved)) FROM image_requests").fetchone() == (
            200000 if missing_header else 208400,
        )
    assert len(requests) == (1 if missing_header else 2)


def test_ledger_utc_daily_budget_and_single_production_survive_reopen(tmp_path, monkeypatch):
    now = datetime(2026, 11, 26, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(cloudflare_images, "utc_now", lambda: now)
    path = tmp_path / "neurons.db"
    ledger = ImageLedger(path, ACCOUNT)
    runs = [uuid4(), uuid4()]
    with ThreadPoolExecutor(2) as workers:
        attempts = list(workers.map(lambda run: ledger.reserve(run, "hook-1"), runs))
    assert sum(value is not None for value in attempts) == 1
    owner = runs[next(i for i, value in enumerate(attempts) if value is not None)]
    other = runs[1 - runs.index(owner)]
    request_id = next(value for value in attempts if value is not None)
    ledger.settle(request_id, httpx.Response(200, headers={"cf-ai-neurons": "8800.1"}))
    reopened = ImageLedger(path, ACCOUNT.upper())
    assert reopened.reserve(owner, "scene_1-1") is None
    assert reopened.reserve(other, "hook-1") is None
    now += timedelta(minutes=2)
    assert reopened.reserve(other, "hook-1") is not None


def test_ledger_limits_four_additional_attempts_across_restarts(tmp_path):
    path = tmp_path / "neurons.db"
    ledger = ImageLedger(path, ACCOUNT)
    run = uuid4()
    for i in range(8):
        assert ledger.reserve(run, str(i)) is not None
    assert ledger.reserve(run, "ninth") is None
    for i in range(4):
        assert ImageLedger(path, ACCOUNT).reserve(run, str(i)) is not None
    assert ledger.reserve(run, "4") is None


def test_provider_quota_blocks_further_requests_for_the_utc_day(tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(429)

    settings = config(tmp_path, cloudflare_workers_free_confirmed=True)
    run = uuid4()
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert CloudflareImages(settings, client).generate(run, "hook-1", "Lunar crescent") is None
        assert CloudflareImages(settings, client).generate(run, "closing-1", "Moon at dusk") is None
    assert len(requests) == 1


def test_visual_director_falls_back_to_gemini_and_restores_plan(tmp_path):
    inputs = offline_inputs()
    targets = shot_targets(inputs)
    assert len(targets) == 5
    assert {target.segment for target in targets} == set(inputs.script.draft.segments())

    def shot(i):
        return {"prompt": f"Illustration of lunar phase {i}", "motion": "pan_left", "transition": "fade"}

    calls = []

    def handle(request):
        calls.append(str(request.url))
        if str(request.url) == GROQ_ENDPOINT:
            text = json.dumps({"shots": [shot(0)] * 5})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": text}}]})
        assert str(request.url) == GEMINI_ENDPOINT
        text = json.dumps({"shots": [shot(i) for i in range(5)]})
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]})

    settings = config(
        tmp_path, llm_primary_provider="gemini", groq_api_key="groq", groq_free_tier_confirmed=True,
        gemini_api_key="gemini", gemini_free_tier_confirmed=True,
    )
    reserve, record = Mock(), Mock()
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        plan = direct_visuals(settings, client, inputs, targets, tmp_path, reserve, record)
        assert plan.shots[4].prompt == shot(4)["prompt"]
        assert direct_visuals(settings, client, inputs, targets, tmp_path, reserve, record) == plan
    assert calls == [GROQ_ENDPOINT, GEMINI_ENDPOINT]
    assert reserve.call_count == record.call_count == 2


def test_live_visuals_use_local_pillow_when_free_tier_is_unconfirmed(tmp_path, monkeypatch):
    inputs = offline_inputs().model_copy(update={"mode": ResearchMode.LIVE})
    state = VideoState(run_id=uuid4(), inputs=inputs, created_at=utc_now())
    monkeypatch.setattr(visual_director, "configured_providers", lambda config: [])

    def deny_network(request):
        pytest.fail(f"Unexpected external request to {request.url.host}")

    reserve = Mock()
    with httpx.Client(transport=httpx.MockTransport(deny_network)) as client:
        VideoPipeline(config(tmp_path), tmp_path, client, reserve).select_media(state)
    assert len(state.media) == 5
    assert all(asset.credit.provider == "original" and asset.path.is_file() for asset in state.media)
    assert len({asset.credit.asset_id for asset in state.media}) == 5
    assert not (tmp_path / "neurons.db").exists()
    reserve.assert_not_called()


def test_secondary_shots_snap_to_narration_cues(tmp_path):
    narration = Narration(
        path=tmp_path / "audio.wav", engine="fixture", voice="fixture", speed=1,
        sample_rate=3000, total_samples=12000,
        cues=[
            Cue(segment_id="hook", text="a", start_sample=10, end_sample=2900),
            Cue(segment_id="scene_1", text="b", start_sample=3000, end_sample=6700),
            Cue(segment_id="scene_1", text="c", start_sample=6900, end_sample=8800),
            Cue(segment_id="closing", text="d", start_sample=9000, end_sample=11700),
        ],
    )
    credit = MediaCredit(provider="test", asset_id="test", creator="test", license_name="test")
    assets = [
        MediaAsset(segment_id=segment, path=tmp_path / "shot.png", kind="still", query="test",
                   credit=credit, start_fraction=fraction)
        for segment, fraction in [("hook", 0), ("scene_1", 0), ("scene_1", 0.5), ("closing", 0)]
    ]
    assert shot_lengths(narration, assets) == [30, 39, 21, 30]


def test_extra_production_keeps_free_neuron_ceiling_and_original_daily_owner(tmp_path):
    ledger = ImageLedger(tmp_path / "neurons.db", ACCOUNT)
    owner, authorized_test, unrelated = uuid4(), uuid4(), uuid4()
    request = ledger.reserve(owner, "hook")
    ledger.settle(request, httpx.Response(200, headers={"cf-ai-neurons": "8750"}))
    assert ledger.reserve(authorized_test, "hook") is None
    assert ledger.reserve(authorized_test, "hook", allow_additional_run=True) is not None
    assert ledger.reserve(unrelated, "hook") is None
    assert ledger.reserve(authorized_test, "closing", allow_additional_run=True) is None
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT run_id FROM image_runs").fetchone() == (str(owner),)
