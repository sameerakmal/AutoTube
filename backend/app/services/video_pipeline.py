from pathlib import Path

import httpx

from app.agents.provider import ModelTask, utc_now
from app.agents.routing import build_model, configured_providers
from app.agents.research import estimated_duration, evaluate_script
from app.agents.visual_director import direct_visuals, shot_targets, visual_style
from app.core.config import AppConfig
from app.graph.state import RunStatus, WorkflowStage
from app.graph.video_state import VideoState
from app.schemas.research import ResearchMode, ScriptDraft, ScriptReview, ScriptVersion
from app.schemas.video import MediaAsset, MediaCredit, MusicInput
from app.services.narration import EdgeSpeech, KokoroSpeech, demo_music, narrate, retime_factor, retime_narration
from app.services.subtitles import write_subtitles
from app.services.video_qa import quality_check
from app.services.video_render import render, write_credits
from app.tools.cloudflare_images import MODEL, CloudflareImages
from app.tools.demo_art import lunar_shot, original_shot
from app.tools.stock import StockSelector
from app.tools.video_tools import VideoProblem, VideoTools


class VideoPipeline:
    def __init__(self, config: AppConfig, folder: Path, client: httpx.Client, reserve):
        self.config = config
        self.folder = folder
        self.client = client
        self.reserve = reserve
        self.reserve_llm = lambda _model: self.reserve()
        self.record_llm_usage = None
        self.allow_additional_image_run = False
        self.replacement_prompts: dict[str, str] = {}
        self.tools = VideoTools(config)
        self.kokoro = KokoroSpeech(config)

    def select_media(self, state: VideoState) -> None:
        if state.inputs.mode is ResearchMode.LIVE or state.inputs.use_live_media:
            if self.config.stock_media_enabled and not state.inputs.autonomous:
                self.select_legacy_media(state, stock=True)
            else:
                self.select_directed_media(state)
        else:
            self.select_legacy_media(state, stock=False)
        if (
            state.narration and state.narration.path.is_file()
            and state.captions_ass and state.captions_ass.is_file()
            and state.captions_srt and state.captions_srt.is_file()
        ):
            state.next_stage = WorkflowStage.RENDER_VIDEO

    def select_directed_media(self, state: VideoState) -> None:
        inputs = state.inputs
        targets = shot_targets(inputs)
        existing = {(asset.segment_id, asset.start_fraction): asset for asset in state.media if asset.path.is_file()}
        if all((target.segment, target.fraction) in existing for target in targets):
            state.media = [existing[target.segment, target.fraction] for target in targets]
            return
        plan = direct_visuals(self.config, self.client, inputs, targets, self.folder,
                              self.reserve_llm, self.record_llm_usage) if inputs.mode is ResearchMode.LIVE else None
        # A correction reuses reviewed audio and stays within the original Cloudflare allocation.
        local_correction = inputs.autonomous and inputs.reviewed_audio is not None
        images = CloudflareImages(self.config, self.client) if plan and not local_correction else None
        state.media = []
        script = inputs.script.draft
        scene_keywords = {
            f"scene_{index}": scene.visual_keywords for index, scene in enumerate(script.scenes, 1)
        }
        for index, target in enumerate(targets):
            asset = existing.get((target.segment, target.fraction))
            if asset is None:
                shot = plan.shots[index] if plan else None
                if shot is not None and images is not None:
                    quota_options = {"strict_quota": True} if inputs.autonomous else {}
                    if self.allow_additional_image_run:
                        quota_options["allow_additional_run"] = True
                    brief = self.replacement_prompts.get(str(index + 1), shot.prompt)
                    prompt = f"{brief.strip()} {visual_style(inputs)}"
                    result = images.generate(state.run_id, target.key, prompt, **quota_options)
                    if result:
                        path, key = result
                        asset = MediaAsset(
                            segment_id=target.segment, path=path, kind="still", query=prompt,
                            credit=MediaCredit(
                                provider="cloudflare", asset_id=key, creator="AutoTube / Black Forest Labs",
                                title=f"Generated illustration for {target.key}",
                                license_name="AI-generated illustration",
                                source_url="https://developers.cloudflare.com/workers-ai/models/flux-2-klein-4b/",
                                modifications=f"Generated with {MODEL} and animated with FFmpeg.",
                            ),
                        )
                if asset is None:
                    if str(index + 1) in self.replacement_prompts:
                        raise VideoProblem("illustration_repair_failed", "Could not generate a corrected illustration within the free image allowance.")
                    keywords = scene_keywords.get(target.segment, [inputs.title])
                    offset = int(target.fraction * len(keywords))
                    keywords = keywords[offset:] + keywords[:offset]
                    asset = original_shot(
                        target.segment, keywords, self.folder / f"illustration-{index}.png",
                        variant=index + (len(targets) if local_correction else 0),
                    )
                asset.start_fraction = target.fraction
                if shot is not None:
                    asset.motion, asset.transition = shot.motion, shot.transition
            state.media.append(asset)

    def select_legacy_media(self, state: VideoState, *, stock: bool) -> None:
        script = state.inputs.script.draft
        existing = {asset.segment_id: asset for asset in state.media if asset.path.is_file()}
        used = {(asset.credit.provider, asset.credit.asset_id) for asset in existing.values()}
        selector = None
        if stock:
            keys = {}
            if self.config.pexels_api_key:
                keys["pexels"] = self.config.pexels_api_key.get_secret_value()
            if state.inputs.allow_pixabay and self.config.pixabay_api_key:
                keys["pixabay"] = self.config.pixabay_api_key.get_secret_value()
            selector = StockSelector(
                self.client, keys, self.reserve, self.folder.parent / ".search-cache", self.tools,
                public=True, openverse=self.config.openverse_enabled, user_agent=self.config.media_user_agent,
            )

        state.media = []
        scene_keywords = {
            f"scene_{index}": list(scene.visual_keywords)
            for index, scene in enumerate(script.scenes, 1)
        }
        scene_keywords["hook"] = [state.inputs.title, *script.scenes[0].visual_keywords]
        scene_keywords["closing"] = [*script.scenes[-1].visual_keywords[::-1], state.inputs.title]
        recovery = state.retries.get(WorkflowStage.SELECT_MEDIA, 0)
        for index, segment in enumerate(script.segments()):
            asset = existing.get(segment)
            if asset is None:
                try:
                    if selector is None:
                        asset = lunar_shot(segment, self.folder / f"shot-{index}.png")
                    else:
                        keywords = scene_keywords[segment]
                        if recovery and len(keywords) > 1:
                            offset = recovery % len(keywords)
                            keywords = keywords[offset:] + keywords[:offset]
                        try:
                            asset = selector.select(keywords, segment, used, self.folder / f"shot-{index}.mp4")
                        except VideoProblem as problem:
                            if problem.code != "missing_media":
                                raise
                            asset = original_shot(segment, keywords, self.folder / f"shot-{index}.png")
                except VideoProblem as problem:
                    raise VideoProblem(problem.code, str(problem), WorkflowStage.SELECT_MEDIA) from None
                except KeyError:
                    raise VideoProblem("demo_art_unavailable", f"No offline illustration exists for {segment}.") from None
            state.media.append(asset)
            used.add((asset.credit.provider, asset.credit.asset_id))

    def synthesize(self, state: VideoState) -> None:
        if state.inputs.reviewed_audio:
            raise VideoProblem("reviewed_audio_unavailable", "The visual rerender requires its reviewed narration.")
        settings = state.inputs.settings
        speed = settings.narration_speed
        voice = settings.narration_voice
        speech = self.kokoro
        if state.edge_selected:
            if (
                state.inputs.mode is not ResearchMode.LIVE or not state.inputs.allow_edge
                or not self.config.edge_tts_terms_confirmed or not self.config.edge_tts_voice
            ):
                raise VideoProblem("edge_setup", "Edge narration needs an authorized live fallback and a configured voice.")
            voice = self.config.edge_tts_voice
            speech = EdgeSpeech(self.tools, self.folder, self.reserve)

        try:
            if (
                state.retime_target_seconds is not None
                and state.narration and state.narration.tempo == 1.0 and state.narration.path.is_file()
            ):
                state.narration = retime_narration(state.narration, state.retime_target_seconds, self.tools)
            else:
                state.retime_target_seconds = None
                state.narration = narrate(
                    state.inputs.script.draft, speech, voice, speed, self.folder / "narration.wav",
                )
        except VideoProblem as problem:
            if state.retime_target_seconds is not None:
                raise VideoProblem(problem.code, str(problem), WorkflowStage.GENERATE_SCRIPT) from None
            if not state.edge_selected and state.inputs.allow_edge and self.config.edge_tts_terms_confirmed:
                state.edge_selected = True
            elif not state.edge_selected:
                self.kokoro = KokoroSpeech(self.config)
            raise VideoProblem(problem.code, str(problem), WorkflowStage.GENERATE_NARRATION) from None

        actual = state.narration.seconds
        state.measurements_seconds.append(round(actual, 3))
        minimum, maximum = settings.min_duration_seconds, settings.max_duration_seconds
        if not minimum <= actual <= maximum:
            margin = min(0.8, (maximum - minimum) / 4)
            target = minimum + margin if actual < minimum else maximum - margin
            message = f"Narration measured {actual:.3f}s outside the configured {minimum}–{maximum}s range."
            if (
                state.retime_target_seconds is None
                and 0.84 <= retime_factor(state.narration, target) <= 1.16
            ):
                state.retime_target_seconds = target
                raise VideoProblem("duration_mismatch", message, WorkflowStage.GENERATE_NARRATION)
            raise VideoProblem("script_duration_revision", message, WorkflowStage.GENERATE_SCRIPT)

    def revise_script(self, state: VideoState) -> None:
        if state.inputs.mode is not ResearchMode.LIVE or not configured_providers(self.config):
            raise VideoProblem(
                "script_revision_required",
                "The measured timing requires a revised script. Live revision needs a confirmed free-tier LLM.",
            )
        model = build_model(
            self.config, self.client, state.inputs.settings.retry_limit, self.reserve_llm, self.record_llm_usage,
        )
        inputs = state.inputs
        settings, original = inputs.settings, inputs.script
        actual = state.measurements_seconds[-1]
        desired = inputs.strategy.duration_seconds if inputs.strategy else (
            settings.min_duration_seconds + settings.max_duration_seconds
        ) / 2
        word_count = sum(len(segment.narration.split()) for segment in original.draft.segments().values())
        word_target = max(1, round(word_count * desired / actual))
        evidence = [item.model_dump(mode="json") for item in original.evidence]
        draft, _ = model.generate(
            ModelTask.SCRIPT,
            {
                "topic": inputs.title, "audience": settings.target_audience, "language": settings.language,
                "duration_seconds": [settings.min_duration_seconds, settings.max_duration_seconds],
                "narration_speed": settings.narration_speed, "restrictions": settings.restricted_topics,
                **({"approved_editorial_direction": inputs.strategy.model_dump(
                    include={"hook", "pacing", "duration_seconds"}, mode="json",
                )} if inputs.strategy else {}),
                "evidence": evidence, "previous_script": original.draft.model_dump(mode="json"),
                "feedback": [f"The previous voiceover measured {actual:.2f} seconds. Aim for about {word_target} spoken words."],
            },
            ScriptDraft,
        )
        review, _ = model.generate(
            ModelTask.REVIEW,
            {
                "script": draft.model_dump(mode="json"), "segment_ids": list(draft.segments()),
                "evidence": evidence, "restrictions": settings.restricted_topics,
            },
            ScriptReview,
        )
        # The measured read supersedes the generic Phase 2 word-rate estimate for this revision.
        nominal_seconds = estimated_duration(original.draft, settings)
        calibrated_speed = max(0.1, settings.narration_speed * nominal_seconds / actual)
        evaluation_settings = settings.model_copy(update={"narration_speed": calibrated_speed})
        evaluation = evaluate_script(draft, review, original.evidence, inputs.sources, evaluation_settings)
        other_issues = [issue for issue in evaluation.issues if not issue.startswith("Estimated narration is ")]
        if other_issues:
            raise VideoProblem("revision_rejected", "The revised script did not pass the evidence and critic checks.",
                               WorkflowStage.GENERATE_SCRIPT)
        evaluation.passed, evaluation.issues, evaluation.revision_target = True, [], None
        inputs.script = ScriptVersion(draft=draft, evidence=original.evidence, evaluation=evaluation)
        state.media.clear()
        state.narration = None
        state.retime_target_seconds = None
        state.captions_srt = state.captions_ass = None
        state.candidate = None

    def subtitles(self, state: VideoState) -> None:
        if state.inputs.reviewed_audio:
            raise VideoProblem("reviewed_captions_unavailable", "The visual rerender requires its reviewed captions.")
        assert state.narration is not None
        state.captions_srt, state.captions_ass = write_subtitles(
            state.narration, self.folder, state.inputs.settings.caption_style,
        )

    def render(self, state: VideoState) -> None:
        assert state.narration is not None
        if any(not asset.path.is_file() for asset in state.media):
            raise VideoProblem("media_lost", "A scene asset is missing from local storage.", WorkflowStage.SELECT_MEDIA)
        if not state.narration.path.is_file():
            raise VideoProblem("narration_lost", "The narration file is missing.", WorkflowStage.GENERATE_NARRATION)
        if state.captions_ass is None or not state.captions_ass.is_file():
            raise VideoProblem("subtitles_lost", "The caption file is missing.", WorkflowStage.GENERATE_SUBTITLES)

        state.music = state.inputs.music
        if state.inputs.original_music:
            path = self.folder / "music.wav"
            demo_music(path, state.narration.seconds)
            state.music = MusicInput(path=path, credit=MediaCredit(
                provider="original", asset_id="field-notes-bed", creator="AutoTube",
                license_name="Original musical score",
                modifications="Mixed quietly under the narration with timed fades.",
            ))
        if state.music is not None and not state.music.path.is_file():
            raise VideoProblem("music_lost", "The configured soundtrack is missing.")
        try:
            state.candidate = render(
                self.tools, self.folder, state.media, state.narration, state.music,
                crossfade=not state.retries.get(WorkflowStage.RENDER_VIDEO),
            )
        except VideoProblem as problem:
            retry = WorkflowStage.RENDER_VIDEO if problem.code != "media_tool_missing" else None
            raise VideoProblem(problem.code, str(problem), retry) from None
        state.licenses_path = write_credits(self.folder, state.media, state.music)

    def quality(self, state: VideoState) -> None:
        assert state.narration and state.captions_srt and state.captions_ass
        final = self.folder / "autotube.mp4"
        candidate = state.candidate
        if candidate is None or not candidate.is_file():
            candidate = final if final.is_file() else None
        if candidate is None:
            raise VideoProblem("render_lost", "The rendered video is missing.", WorkflowStage.RENDER_VIDEO)
        if not state.narration.path.is_file():
            raise VideoProblem("narration_lost", "The narration file is missing.", WorkflowStage.GENERATE_NARRATION)
        try:
            state.quality = quality_check(
                self.tools, candidate, state.narration, state.captions_srt, state.captions_ass,
                state.inputs.settings.min_duration_seconds, state.inputs.settings.max_duration_seconds,
            )
        except VideoProblem as problem:
            raise VideoProblem(problem.code, str(problem), WorkflowStage.RENDER_VIDEO) from None
        (self.folder / "quality.json").write_text(state.quality.model_dump_json(indent=2) + "\n", encoding="utf-8")
        if not state.quality.passed:
            issues = " ".join(state.quality.issues)
            if any("subtitle" in issue.casefold() for issue in state.quality.issues):
                destination = WorkflowStage.GENERATE_SUBTITLES
            elif state.quality.longest_silence_seconds is not None and state.quality.longest_silence_seconds > 1:
                destination = WorkflowStage.GENERATE_NARRATION
            else:
                destination = WorkflowStage.RENDER_VIDEO
            raise VideoProblem("video_qa_failed", issues, destination)
        if candidate != final:
            candidate.replace(final)
        state.candidate = None
        state.video_path = final
        state.status = RunStatus.SUCCEEDED
        state.finished_at = utc_now()
