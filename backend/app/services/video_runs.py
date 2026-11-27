import shutil
from datetime import UTC
from functools import partial
from hashlib import file_digest
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langsmith import tracing_context
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.agents.provider import ResearchProblem, utc_now
from app.core.execution import media_lock
from app.core.config import AppConfig
from app.graph.state import RunStatus, WorkflowError, WorkflowStage
from app.graph.video import build_video_graph
from app.graph.video_state import VideoState
from app.models.database import VideoProductionRow
from app.schemas.research import ResearchMode
from app.schemas.settings import ChannelSettings
from app.schemas.video import MediaCredit, MusicInput, ReviewedAudio, VideoInput
from app.services.publishing_controls import active_test_production
from app.services.research_runs import (
    ResearchRunner, TERMINAL, checkpoint_data, model_usage, record_model_tokens, reserve_model_request, workspace_lock,
)
from app.services.video_pipeline import VideoPipeline
from app.services.video_render import FPS, HEIGHT, WIDTH
from app.tools.demo_art import ASSETS
from app.tools.video_tools import VideoProblem, VideoTools

MUSIC_LICENSES = {
    "https://creativecommons.org/publicdomain/zero/1.0/": "CC0 1.0",
    "https://creativecommons.org/licenses/by/4.0/": "CC BY 4.0",
}


class VideoRunner:
    def __init__(self, engine: Engine, config: AppConfig):
        self.engine = engine
        self.config = config
        self.checkpoint = config.video_checkpoint_path.resolve()

    def music_from_manifest(self, manifest: Path) -> MusicInput:
        item = MusicInput.model_validate_json(manifest.read_text(encoding="utf-8"))
        item.path = (manifest.resolve().parent / item.path).resolve()
        url = str(item.credit.license_url)
        if (
            url not in MUSIC_LICENSES or not item.credit.source_url or item.credit.source_url.scheme != "https"
            or item.credit.source_url.username or item.credit.source_url.password
        ):
            raise VideoProblem("music_license", "A soundtrack needs a source URL and a CC0 or CC BY 4.0 license.")
        if (
            not item.path.is_file() or item.path.stat().st_size > 100 * 1024 * 1024
            or item.path.suffix.lower() not in {".wav", ".mp3", ".m4a", ".ogg", ".flac"}
            or not any(
                stream.get("codec_type") == "audio"
                for stream in VideoTools(self.config).probe(item.path).get("streams", [])
            )
        ):
            raise VideoProblem("music_invalid", "The soundtrack must be a readable local audio file.")
        item.credit.license_name = MUSIC_LICENSES[url]
        item.credit.modifications = "Trimmed or looped, level reduced, faded, and mixed under narration."
        return item

    def create(
        self, research_id: UUID, *, voice: str | None = None, speed: float | None = None,
        music_manifest: Path | None = None, original_music: bool = False,
        allow_pixabay: bool = False, allow_edge: bool = False, use_live_media: bool = False, autonomous: bool = False,
        run_id: UUID | None = None,
    ) -> UUID:
        research = ResearchRunner(self.engine, self.config).load(research_id)
        if research.status is not RunStatus.SUCCEEDED or not research.script_versions or not research.selected_topic:
            raise VideoProblem("research_incomplete", "Finish research and pass the script critic before rendering.")
        script = research.script_versions[-1]
        if not script.evaluation or not script.evaluation.passed:
            raise VideoProblem("script_unapproved", "The current script did not pass the critic.")
        settings = research.channel_config
        edits = {}
        if voice is not None:
            edits["narration_voice"] = voice
        if speed is not None:
            edits["narration_speed"] = speed
        settings = ChannelSettings.model_validate(settings.model_dump() | edits)
        if (settings.width, settings.height, settings.frames_per_second) != (WIDTH, HEIGHT, FPS):
            raise VideoProblem("export_profile", "Phase 3 requires the 1080 × 1920, 30 FPS export profile.")
        if allow_edge and (
            research.research_mode is not ResearchMode.LIVE
            or not self.config.edge_tts_terms_confirmed or not self.config.edge_tts_voice
        ):
            raise VideoProblem("edge_setup", "Edge fallback requires a live run, a voice, and authorization for this use.")

        inputs = VideoInput(
            research_id=research_id, mode=research.research_mode, title=research.selected_topic.title,
            script=script, settings=settings, sources=research.sources, strategy=research.strategy,
            music=self.music_from_manifest(music_manifest) if music_manifest else None,
            original_music=original_music, allow_pixabay=allow_pixabay, allow_edge=allow_edge,
            use_live_media=use_live_media, autonomous=autonomous,
        )
        return self.queue(inputs, run_id=run_id)

    def create_visual_rerender(self, source_id: UUID, *, run_id: UUID | None = None) -> UUID:
        source = self.load(source_id)
        if (
            source.status is not RunStatus.SUCCEEDED or source.narration is None
            or source.captions_ass is None or source.captions_srt is None
            or not source.inputs.script.evaluation or not source.inputs.script.evaluation.passed
        ):
            raise VideoProblem("reviewed_source_required", "Use a completed video with an evaluated script and captions.")
        reviewed = ReviewedAudio(
            narration=source.narration, captions_srt=source.captions_srt, captions_ass=source.captions_ass,
        )
        return self.queue(source.inputs.model_copy(update={"reviewed_audio": reviewed}), run_id=run_id)

    def queue(self, inputs: VideoInput, *, run_id: UUID | None = None) -> UUID:
        run_id = run_id or uuid4()
        with Session(self.engine) as session:
            session.add(VideoProductionRow(
                id=str(run_id), research_run_id=str(inputs.research_id), status=RunStatus.QUEUED.value,
                stage=WorkflowStage.SELECT_MEDIA.value, input_data=inputs.model_dump(mode="json"),
            ))
            session.commit()
        return run_id

    @staticmethod
    def row(session: Session, run_id: UUID) -> VideoProductionRow:
        row = session.get(VideoProductionRow, str(run_id))
        if row is None:
            raise VideoProblem("unknown_video", "No production run exists with that ID.")
        return row

    def load(self, run_id: UUID, *, require_artifact: bool = True) -> VideoState:
        with Session(self.engine) as session:
            row = self.row(session, run_id)
            data = None
            if self.checkpoint.exists():
                with SqliteSaver.from_conn_string(str(self.checkpoint)) as saver:
                    data = checkpoint_data(saver, row.id)
            if data is None:
                if row.status != RunStatus.QUEUED:
                    raise VideoProblem("video_checkpoint_missing", "The saved production checkpoint is unavailable.")
                created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
                return VideoState(run_id=run_id, inputs=VideoInput.model_validate(row.input_data), created_at=created)
            state = VideoState.model_validate(data)
            state.external_requests = row.model_requests
            state.api_usage.update(model_usage(session, row.id))
            if row.status == RunStatus.PAUSED and state.status not in TERMINAL:
                state.status = RunStatus.PAUSED
                state.stage = WorkflowStage(row.stage)
                if row.last_error:
                    state.errors.append(WorkflowError.model_validate(row.last_error))
            if (
                row.status == RunStatus.QUEUED and state.status == RunStatus.FAILED
                and state.stage is WorkflowStage.SELECT_MEDIA and state.errors and state.errors[-1].code == "cloudflare_quota"
            ):
                state.status = RunStatus.QUEUED
                state.finished_at = None
                state.errors = []
            if require_artifact and state.status is RunStatus.SUCCEEDED and (
                state.video_path is None or not state.video_path.is_file()
            ):
                raise VideoProblem("video_artifact_missing", "The finished MP4 is missing from local storage.")
            return state

    def record(self, state: VideoState) -> None:
        with Session(self.engine) as session:
            row = self.row(session, state.run_id)
            state.external_requests = row.model_requests
            state.api_usage.update(model_usage(session, row.id))
            row.status = state.status.value
            row.stage = state.stage.value
            row.video_path = str(state.video_path) if state.video_path else None
            row.last_error = state.errors[-1].model_dump(mode="json") if state.errors else None
            row.updated_at = utc_now()
            session.commit()

    def resume(self, run_id: UUID) -> VideoState:
        with media_lock(self.config), workspace_lock(self.checkpoint), tracing_context(enabled=False):
            state = self.load(run_id)
            with Session(self.engine) as session:
                authorization = active_test_production(session, str(run_id), utc_now())
                repairs = (authorization or {}).get("repairs", {})
                references = (authorization or {}).get("reference_shots", {})
                repair = bool((repairs or references) and self.row(session, run_id).status == RunStatus.QUEUED)
            folder = self.config.video_output_dir.resolve() / str(run_id)
            if repair:
                if (
                    state.status is not RunStatus.SUCCEEDED or state.video_path is None
                    or any(not 1 <= int(index) <= len(state.media) for index in repairs or references)
                    or not all((state.narration, state.captions_ass, state.captions_srt))
                ):
                    raise VideoProblem("illustration_repair_failed", "The reviewed media and narration checkpoint is unavailable.")
                archive = folder / f"autotube.rejected-{authorization['attempt'] - 1}.mp4"
                if not archive.exists():
                    archive.hardlink_to(state.video_path)
                state.media = [asset for index, asset in enumerate(state.media, 1) if str(index) not in repairs]
                for key, reference in references.items():
                    index = int(key) - 1
                    path = folder / f"reference-{index + 1}.png"
                    with path.open("rb") as image:
                        digest = file_digest(image, "sha256").hexdigest()
                    if digest != reference["sha256"]:
                        raise VideoProblem("illustration_repair_failed", "The approved reference image changed.")
                    credit = MediaCredit(
                        provider="esawebb", asset_id=digest, title=reference["title"], creator=reference["creator"],
                        source_url=reference["source_url"], license_name="CC BY 4.0",
                        license_url="https://creativecommons.org/licenses/by/4.0/",
                        modifications="Scaled and framed with on-screen attribution.",
                    )
                    state.media[index] = state.media[index].model_copy(update={
                        "path": path, "credit": credit, "query": reference["context"],
                    })
                state.status, state.stage = RunStatus.QUEUED, WorkflowStage.SELECT_MEDIA
                state.video_path = state.quality = state.finished_at = None
                state.errors = []
            if state.status in TERMINAL:
                self.record(state)
                return state
            folder.mkdir(parents=True, exist_ok=True)
            config = {"configurable": {"thread_id": str(run_id)}, "recursion_limit": 40}
            with (
                SqliteSaver.from_conn_string(str(self.checkpoint)) as saver,
                httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client,
            ):
                reserve = partial(reserve_model_request, self.engine, run_id, video=True)
                pipeline = VideoPipeline(self.config, folder, client, reserve)
                pipeline.record_llm_usage = partial(record_model_tokens, self.engine, run_id)
                pipeline.reserve_llm = reserve
                pipeline.allow_additional_image_run = bool(authorization)
                pipeline.replacement_prompts = repairs
                graph = build_video_graph(pipeline).compile(checkpointer=saver)
                existing = checkpoint_data(saver, str(run_id))
                if existing is None and state.inputs.reviewed_audio:
                    reviewed = state.inputs.reviewed_audio
                    originals = [
                        (reviewed.narration.path, folder / "narration.wav"),
                        (reviewed.captions_srt, folder / "captions.srt"),
                        (reviewed.captions_ass, folder / "captions.ass"),
                    ]
                    if any(not path.is_file() for path, _ in originals):
                        raise VideoProblem("reviewed_audio_unavailable", "A reviewed narration or caption file is missing.")
                    for path, destination in originals:
                        shutil.copyfile(path, destination)
                    (folder / "fonts").mkdir(exist_ok=True)
                    shutil.copyfile(ASSETS / "Outfit.ttf", folder / "fonts" / "Outfit.ttf")
                    state.narration = reviewed.narration.model_copy(update={"path": originals[0][1]})
                    state.captions_srt, state.captions_ass = originals[1][1], originals[2][1]
                initial = None
                if repair or existing is None or (state.status is RunStatus.QUEUED and existing["status"] == RunStatus.FAILED):
                    initial = {"data": state.model_dump(mode="json")}
                try:
                    for payload in graph.stream(initial, config, stream_mode="values", durability="sync"):
                        state = VideoState.model_validate(payload["data"])
                        self.record(state)
                except ResearchProblem as problem:
                    if not problem.pause:
                        raise
                    data = checkpoint_data(saver, str(run_id))
                    if data is not None:
                        state = VideoState.model_validate(data)
                    state.status = RunStatus.PAUSED
                    state.stage = problem.stage or state.stage
                    state.errors.append(WorkflowError(
                        stage=state.stage, code=problem.code, message=str(problem), retryable=True,
                        retry_after=problem.retry_after,
                    ))
                    self.record(state)
            return state
