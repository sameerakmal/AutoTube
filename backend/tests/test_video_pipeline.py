import shutil
from unittest.mock import Mock
from uuid import uuid4

import httpx
import numpy as np
import pytest
from PIL import Image

from app.agents.offline import OfflineResearch
from app.agents.provider import ResearchProblem, utc_now
from app.core.config import AppConfig
from app.database.session import create_database_engine
from app.graph.state import RunStatus, WorkflowStage
from app.graph.video import build_video_graph
from app.graph.video_state import VideoState
from app.schemas.research import ResearchMode, ScriptDraft, ScriptVersion
from app.schemas.settings import ChannelSettings
from app.schemas.video import VideoInput, VideoQuality
from app.services import video_pipeline, video_runs
from app.services.narration import SAMPLE_RATE, narrate
from app.services.research_runs import ResearchRunner
from app.services.subtitles import write_subtitles
from app.services.video_pipeline import VideoPipeline
from app.services.video_qa import subtitle_metrics
from app.services.video_runs import VideoRunner
from app.tools.video_tools import VideoProblem


class TimedFixtureSpeech:
    name = "test-waveform"

    def synthesize(self, text, voice, speed):
        frames = round(SAMPLE_RATE * (0.14 * len(text.split()) + 0.35))
        t = np.arange(frames) / SAMPLE_RATE
        audio = (0.2 * np.sin(2 * np.pi * (120 + 20 * t) * t)).astype(np.float32)
        return np.pad(audio, (2400, 2400))


def offline_inputs(**settings):
    script = ScriptDraft.model_validate(OfflineResearch().data["script"])
    return VideoInput(
        research_id=uuid4(), mode=ResearchMode.OFFLINE, title="Lunar phases",
        settings=ChannelSettings(niche="Astronomy", **settings),
        script=ScriptVersion(draft=script, evidence=[]), sources=[],
    )


def test_narration_and_subtitles_use_actual_sample_offsets(tmp_path):
    narration = narrate(offline_inputs().script.draft, TimedFixtureSpeech(), "af_heart", 1, tmp_path / "speech.wav")
    srt, ass = write_subtitles(narration, tmp_path, "standard")
    count, drift, issues = subtitle_metrics(narration, srt, ass)
    assert count == len(narration.cues)
    assert drift <= 5
    assert issues == []
    assert all(a.end_sample < b.start_sample for a, b in zip(narration.cues, narration.cues[1:]))
    srt.write_text(srt.read_text().replace(" --> ", " => ", 1))
    assert subtitle_metrics(narration, srt, ass)[2]


class RecoveryFixture:
    def __init__(self, failure_count):
        self.calls = []
        self.failure_count = failure_count

    def select_media(self, state):
        self.calls.append("media")
        if "render" in self.calls:
            state.next_stage = WorkflowStage.RENDER_VIDEO

    def synthesize(self, state):
        self.calls.append("voice")

    def revise_script(self, state):
        self.calls.append("script")

    def subtitles(self, state):
        self.calls.append("captions")

    def render(self, state):
        self.calls.append("render")
        if self.calls.count("render") <= self.failure_count:
            raise VideoProblem("media_lost", "Simulated missing footage", WorkflowStage.SELECT_MEDIA)

    def quality(self, state):
        self.calls.append("qa")
        state.status = RunStatus.SUCCEEDED


@pytest.mark.parametrize("failures,expected", [(1, RunStatus.SUCCEEDED), (4, RunStatus.FAILED)])
def test_recovery_preserves_sound_and_caps_media_retries(failures, expected):
    pipeline = RecoveryFixture(failure_count=failures)
    state = VideoState(run_id=uuid4(), inputs=offline_inputs(), created_at=utc_now())
    graph = build_video_graph(pipeline).compile()
    result = VideoState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is expected
    assert pipeline.calls.count("voice") == pipeline.calls.count("captions") == 1
    assert result.retries == {WorkflowStage.SELECT_MEDIA: min(failures, 3)}


def test_narration_recovery_uses_reason_code_and_can_reach_script_revision(tmp_path, monkeypatch):
    state = VideoState(run_id=uuid4(), inputs=offline_inputs(retry_limit=1), created_at=utc_now())
    with httpx.Client() as client:
        pipeline = VideoPipeline(AppConfig(), tmp_path, client, lambda: None)
        pipeline.kokoro = TimedFixtureSpeech()
        monkeypatch.setattr(pipeline, "select_media", lambda state: None)
        graph = build_video_graph(pipeline).compile()
        result = VideoState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.FAILED
    assert result.errors[0].code == "script_duration_revision"
    assert result.errors[-1].code == "script_revision_required"


def test_transient_kokoro_failure_retries_only_narration(tmp_path, monkeypatch):
    inputs = offline_inputs(min_duration_seconds=1)
    state = VideoState(run_id=uuid4(), inputs=inputs, created_at=utc_now())
    voice_attempts = []

    def voice(draft, speech, voice, speed, output):
        voice_attempts.append(speech)
        if len(voice_attempts) == 1:
            raise VideoProblem("kokoro_failed", "Simulated Kokoro failure")
        return narrate(draft, TimedFixtureSpeech(), voice, speed, output)

    with httpx.Client() as client:
        pipeline = VideoPipeline(AppConfig(), tmp_path, client, lambda: None)
        monkeypatch.setattr(video_pipeline, "narrate", voice)
        select = Mock()
        monkeypatch.setattr(pipeline, "select_media", select)
        monkeypatch.setattr(pipeline, "render", lambda state: None)
        monkeypatch.setattr(pipeline, "quality", lambda state: setattr(state, "status", RunStatus.SUCCEEDED))
        graph = build_video_graph(pipeline).compile()
        result = VideoState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.SUCCEEDED
    select.assert_called_once()
    assert len(voice_attempts) == 2 and voice_attempts[0] is not voice_attempts[1]
    assert result.errors[0].code == "kokoro_failed"
    assert result.retries == {WorkflowStage.GENERATE_NARRATION: 1}


def test_ffmpeg_failure_uses_cut_fallback_and_retains_captions(tmp_path, monkeypatch):
    inputs = offline_inputs(min_duration_seconds=1)
    state = VideoState(run_id=uuid4(), inputs=inputs, created_at=utc_now())
    crossfades = []

    def render_fixture(tools, folder, assets, narration, music, *, crossfade):
        crossfades.append(crossfade)
        if crossfade:
            raise VideoProblem("media_tool_failed", "Simulated transition failure")
        assert (folder / "captions.ass").is_file()
        output = folder / "candidate.mp4"
        output.touch()
        return output

    with httpx.Client() as client:
        pipeline = VideoPipeline(AppConfig(), tmp_path, client, lambda: None)
        pipeline.kokoro = TimedFixtureSpeech()
        monkeypatch.setattr(pipeline, "select_media", lambda state: None)
        monkeypatch.setattr(video_pipeline, "render", render_fixture)
        monkeypatch.setattr(video_pipeline, "quality_check", lambda *args: VideoQuality(decoded=True))
        graph = build_video_graph(pipeline).compile()
        result = VideoState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.SUCCEEDED
    assert crossfades == [True, False]
    assert result.retries == {WorkflowStage.RENDER_VIDEO: 1}
    assert result.candidate is None


def test_video_reservations_share_the_research_api_limit(migrated_database, database_url, tmp_path):
    from sqlalchemy.orm import Session

    from app.models.database import ChannelConfigRow
    from app.services.research_runs import reserve_model_request

    config = AppConfig(
        database_url=database_url, research_checkpoint_path=tmp_path / "research.db",
        video_checkpoint_path=tmp_path / "video.db",
    )
    engine = create_database_engine(database_url)
    try:
        research = ResearchRunner(engine, config)
        research_id = research.create(ResearchMode.OFFLINE)
        research.resume(research_id)
        production = VideoRunner(engine, config)
        video_id = production.create(research_id)
        with Session(engine) as session:
            source = session.get(ChannelConfigRow, 1)
            source.settings = source.settings | {"daily_api_request_limit": 2}
            session.commit()
        reserve_model_request(engine, research_id)
        reserve_model_request(engine, video_id, video=True)
        with pytest.raises(ResearchProblem, match="daily API request limit"):
            reserve_model_request(engine, video_id, video=True)
    finally:
        engine.dispose()


def test_video_checkpoints_can_resume_in_a_new_runner(migrated_database, database_url, tmp_path, monkeypatch):
    config = AppConfig(
        database_url=database_url, research_checkpoint_path=tmp_path / "research.db",
        video_checkpoint_path=tmp_path / "video.db", video_output_dir=tmp_path / "videos",
    )
    engine = create_database_engine(database_url)
    steps = []

    class FixturePipeline(RecoveryFixture):
        def __init__(self, config, folder, client, reserve):
            super().__init__(failure_count=0)
            self.folder = folder

        def select_media(self, state):
            steps.append("media")

        def synthesize(self, state):
            steps.append("voice")
            if steps.count("voice") == 1:
                raise ResearchProblem("fixture_quota", "Simulated pause", pause=True)

        def quality(self, state):
            state.video_path = self.folder / "test-mocked.mp4"
            state.video_path.write_bytes(b"test double")
            state.status = RunStatus.SUCCEEDED

    monkeypatch.setattr(video_runs, "VideoPipeline", FixturePipeline)
    try:
        research = ResearchRunner(engine, config)
        research_id = research.create(ResearchMode.OFFLINE)
        assert research.resume(research_id).status is RunStatus.SUCCEEDED
        first = VideoRunner(engine, config)
        run_id = first.create(research_id)
        paused = first.resume(run_id)
        assert paused.status is RunStatus.PAUSED
        assert paused.stage is WorkflowStage.GENERATE_NARRATION
        second = VideoRunner(engine, config)
        assert second.load(run_id) == paused
        output = second.resume(run_id)
        assert output.status is RunStatus.SUCCEEDED
        assert second.load(run_id) == output
        assert steps == ["media", "voice", "voice"]
    finally:
        engine.dispose()


def test_visual_rerender_reuses_reviewed_script_audio_and_captions(
    migrated_database, database_url, tmp_path, monkeypatch,
):
    config = AppConfig(
        _env_file=None, database_url=database_url, research_checkpoint_path=tmp_path / "research.db",
        video_checkpoint_path=tmp_path / "video.db", video_output_dir=tmp_path / "videos",
    )
    engine = create_database_engine(database_url)
    original_synthesize = VideoPipeline.synthesize
    synthesized = []

    def synthesize(pipeline, state):
        synthesized.append(state.run_id)
        pipeline.kokoro = TimedFixtureSpeech()
        original_synthesize(pipeline, state)

    def render(pipeline, state):
        state.candidate = pipeline.folder / "candidate.mp4"
        state.candidate.touch()

    monkeypatch.setattr(VideoPipeline, "synthesize", synthesize)
    monkeypatch.setattr(VideoPipeline, "render", render)
    monkeypatch.setattr(video_pipeline, "quality_check", lambda *args: VideoQuality(decoded=True))
    try:
        research = ResearchRunner(engine, config)
        research_id = research.create(ResearchMode.OFFLINE)
        evaluated = research.resume(research_id)
        production = VideoRunner(engine, config)
        # The synthetic test waveform is shorter than the normal Shorts profile.
        inputs = offline_inputs(min_duration_seconds=1).model_copy(update={
            "research_id": research_id, "script": evaluated.script_versions[-1],
        })
        source_id = production.queue(inputs)
        source = production.resume(source_id)
        rerender_id = production.create_visual_rerender(source_id)
        rerender = production.resume(rerender_id)
        assert rerender.status is RunStatus.SUCCEEDED
        assert rerender.inputs.script == source.inputs.script
        assert rerender.narration.cues == source.narration.cues
        for first, second in [(source.narration.path, rerender.narration.path),
                              (source.captions_srt, rerender.captions_srt),
                              (source.captions_ass, rerender.captions_ass)]:
            assert first != second
            assert first.read_bytes() == second.read_bytes()
        assert synthesized == [source_id]
    finally:
        engine.dispose()


@pytest.mark.parametrize("jpeg_inputs", [False, True])
def test_ffmpeg_renders_decodes_and_checks_av_sync(tmp_path, monkeypatch, jpeg_inputs):
    config = AppConfig()
    if not shutil.which(config.ffmpeg) or not shutil.which(config.ffprobe):
        pytest.skip("FFmpeg and FFprobe are required for this integration test.")
    if jpeg_inputs:
        lunar_shot = video_pipeline.lunar_shot

        def jpeg_shot(segment_id, path):
            asset = lunar_shot(segment_id, path)
            jpeg_path = path.with_suffix(".jpg")
            with Image.open(path) as illustration:
                illustration.save(jpeg_path, "JPEG")
            return asset.model_copy(update={"path": jpeg_path})

        monkeypatch.setattr(video_pipeline, "lunar_shot", jpeg_shot)
    state = VideoState(run_id=uuid4(), inputs=offline_inputs(min_duration_seconds=1), created_at=utc_now())
    with httpx.Client() as client:
        pipeline = VideoPipeline(config, tmp_path, client, lambda: None)
        pipeline.kokoro = TimedFixtureSpeech()
        graph = build_video_graph(pipeline).compile()
        result = VideoState.model_validate(graph.invoke({"data": state.model_dump(mode="json")})["data"])
    assert result.status is RunStatus.SUCCEEDED, result.errors
    assert (result.quality.width, result.quality.height, result.quality.fps) == (1080, 1920, 30)
    assert result.quality.decoded
    assert result.quality.max_cue_onset_delay_ms <= 50
    assert result.video_path.is_file()
    assert result.licenses_path.is_file()


def test_legacy_production_checkpoint_accepts_obsolete_speed_override():
    state = VideoState(run_id=uuid4(), inputs=offline_inputs(), created_at=utc_now(), status=RunStatus.FAILED)
    checkpoint = state.model_dump(mode="json") | {"speed_override": 0.882}
    assert VideoState.model_validate(checkpoint) == state
