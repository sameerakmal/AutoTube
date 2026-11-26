"""Run paired fixture experiments with the production tasks and quality gates."""

import argparse
import json
import platform
from io import BytesIO
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from PIL import Image

from app.agents.groq import ENDPOINT, MODEL
from app.agents.offline import OfflineResearch
from app.agents.provider import ModelTask, utc_now
from app.agents.routing import build_model
from app.agents.visual_director import shot_targets
from app.core.config import BACKEND_DIR, AppConfig
from app.graph.research import build_research_graph, fail, research_nodes
from app.graph.state import ApiUsage, RunStatus, WorkflowStage as Stage, WorkflowState
from app.graph.video import build_video_graph, video_nodes, video_stages
from app.graph.video_state import VideoState
from app.schemas.research import ResearchMode, ScriptDraft, ScriptReview
from app.schemas.settings import ChannelSettings
from app.schemas.video import VideoInput
from app.services.automation import metrics
from app.services.video_pipeline import VideoPipeline
from app.tools.demo_art import lunar_shot

FIXTURE = BACKEND_DIR.parent / "fixtures/evaluation_moon.json"
RESEARCH_ORDER = (Stage.RESEARCH_TOPICS, Stage.SELECT_TOPIC, Stage.COLLECT_EVIDENCE,
                  Stage.GENERATE_SCRIPT, Stage.EVALUATE_SCRIPT)
VIDEO_ORDER = (Stage.SELECT_MEDIA, Stage.GENERATE_NARRATION, Stage.GENERATE_SUBTITLES,
               Stage.RENDER_VIDEO, Stage.CHECK_QUALITY)


def fixed_research(model, source, state):
    nodes = research_nodes(model, source)
    for stage in RESEARCH_ORDER:
        state = WorkflowState.model_validate(nodes[stage]({"data": state.model_dump(mode="json")})["data"])
        if state.status is RunStatus.FAILED:
            break
        if stage is Stage.COLLECT_EVIDENCE and state.retries.get(stage):
            fail(state, "insufficient_evidence", "The single evidence pass did not meet the source gate.")
            break
    if state.status is RunStatus.RUNNING:
        fail(state, "script_rejected", "The single script review did not pass.")
    return state


def fixed_video(pipeline, state):
    nodes = video_nodes(video_stages(pipeline))
    for stage in VIDEO_ORDER:
        state = VideoState.model_validate(nodes[stage]({"data": state.model_dump(mode="json")})["data"])
        if state.errors or state.status is RunStatus.FAILED:
            state.status = RunStatus.FAILED
            state.finished_at = utc_now()
            break
    return state


def graph_result(builder, state):
    graph = builder.compile(checkpointer=InMemorySaver())
    snapshot = graph.invoke(
        {"data": state.model_dump(mode="json")}, {"configurable": {"thread_id": str(state.run_id)}},
    )
    return type(state).model_validate(snapshot["data"])


def config(root):
    return AppConfig(
        _env_file=None, llm_primary_provider="groq", llm_fallback_provider="none",
        groq_api_key="offline-fixture", groq_free_tier_confirmed=True, stock_media_enabled=False,
        cloudflare_account_id="0" * 32, cloudflare_api_token="offline-fixture",
        cloudflare_workers_free_confirmed=True, cloudflare_usage_path=root / "neurons.db",
        video_output_dir=root,
    )


class FixtureTransport:
    def __init__(self, fixture, source, case, images=None):
        self.fixture = fixture
        self.source = source
        self.case = case
        self.images = images or {}
        self.image_requests = 0

    def __call__(self, request):
        if request.url.host == "api.cloudflare.com" and self.images:
            # Multipart carries the same frozen prompts in both arms.
            body = request.read()
            image = next(content for prompt, content in self.images.items() if prompt.encode() in body)
            self.image_requests += 1
            return httpx.Response(200, content=image, headers={"cf-ai-neurons": "104.2"})
        assert str(request.url) == ENDPOINT
        body = json.loads(request.content)
        assert body["model"] == MODEL
        payload = json.loads(body["messages"][-1]["content"])
        schema = body["response_format"]["json_schema"]["name"]
        task = {
            "TopicProposals": ModelTask.TOPICS, "EvidenceProposals": ModelTask.EVIDENCE,
            "ScriptDraft": ModelTask.SCRIPT, "ScriptReview": ModelTask.REVIEW, "VisualPlan": ModelTask.VISUALS,
        }[schema]
        if task is ModelTask.VISUALS:
            result = {"shots": self.fixture["shots"]}
        elif task is ModelTask.SCRIPT and self.case == "clean":
            result = self.source.data["script"]
        elif task is ModelTask.REVIEW:
            review, _ = self.source.generate(task, payload, ScriptReview)
            result = review.model_dump(mode="json")
        else:
            result = self.source.data[task.value]
            if task is ModelTask.SCRIPT and not payload["feedback"]:
                draft, _ = self.source.generate(task, payload, ScriptDraft)
                result = draft.model_dump(mode="json")
        input_tokens, output_tokens = self.fixture["fixture_usage"][schema]
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
        })


def compare_research(root, fixture, case, agentic, repeats):
    durations = []
    for _ in range(repeats):
        source = OfflineResearch()
        state = WorkflowState(
            run_id=uuid4(), manual_topic=fixture["topic"],
            channel_config=ChannelSettings(niche="Space education"),
        )
        transport = FixtureTransport(fixture, source, case)
        with httpx.Client(transport=httpx.MockTransport(transport)) as client:
            model = build_model(config(root), client, 0, lambda _name: None)
            start = perf_counter()
            if agentic:
                result = graph_result(build_research_graph(model, source), state)
            else:
                result = fixed_research(model, source, state)
            durations.append(perf_counter() - start)
    script = result.script_versions[-1]
    draft = script.draft
    segments = draft.segments()
    # The fixture labels specific clauses outside the critic. Reject unmapped prose in this closed corpus.
    clean = ScriptDraft.model_validate(source.data["script"]).segments()
    for name, segment in segments.items():
        if segment == clean[name]:
            continue
        assert segment.narration in fixture["claim_labels"], f"Missing labels for {name}"
    supported, claims = map(sum, zip(*(
        label for clause, label in fixture["claim_labels"].items()
        if any(clause in segment.narration for segment in segments.values())
    )))
    cited = {item for segment in segments.values() for item in segment.evidence_ids}
    source_count = len({item.source_id for item in script.evidence if item.evidence_id in cited})
    opening = draft.hook.narration.split("?", 1)
    rubric = {
        "question_hook": len(opening) == 2,
        "at_least_two_distinct_scenes": len({item.narration for item in draft.scenes}) >= 2,
        "closing_invitation": draft.closing.narration.startswith("Next time"),
        "estimated_duration_in_range": 30 <= script.evaluation.estimated_duration_seconds <= 60,
    }
    return {
        "status": result.status.value, "topic": result.selected_topic.title,
        "claims_supported": supported, "claims_total": claims, "sources_cited": source_count,
        "sources_available": len(result.sources), "script_rubric": rubric,
        "critic_score": script.evaluation.score, "script_qa_passed": script.evaluation.passed,
        "drafts": len(result.script_versions), "errors": [item.code for item in result.errors],
        "median_seconds": round(median(durations), 5), "seconds": [round(value, 5) for value in durations],
        "fixture_usage": {name: value.model_dump() for name, value in result.api_usage.items()},
        "real_api_cost_usd": 0,
    }, script, result


def compare_media(root, fixture, script, research, case, agentic):
    root.mkdir()
    config_ = config(root)
    settings = research.channel_config.model_copy(update={"min_duration_seconds": 25})
    inputs = VideoInput(
        research_id=research.run_id, mode=ResearchMode.LIVE, title=fixture["topic"],
        settings=settings, script=script, sources=research.sources,
    )
    state = VideoState(run_id=uuid4(), inputs=inputs, created_at=utc_now())
    folder = root / "run"
    folder.mkdir()
    images = {}
    for shot, target in zip(fixture["shots"], shot_targets(inputs), strict=True):
        path = folder / f"fixture-{target.key}.png"
        lunar_shot(target.segment, path)
        buffer = BytesIO()
        with Image.open(path) as image:
            image.resize((720, 1280)).save(buffer, format="PNG")
        images[shot["prompt"]] = buffer.getvalue()
    transport = FixtureTransport(fixture, OfflineResearch(), case, images)

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        pipeline = VideoPipeline(config_, folder, client, lambda: None)
        usage = ApiUsage()

        def record(_name, entry):
            usage.requests += entry.requests
            usage.input_tokens += entry.input_tokens
            usage.output_tokens += entry.output_tokens

        pipeline.record_llm_usage = record
        ffmpeg = pipeline.tools.ffmpeg
        interrupted = False

        def interrupt_render(args, **kwargs):
            nonlocal interrupted
            if case == "render_interruption" and str(args[-1]).endswith(".render.mp4") and not interrupted:
                interrupted = True
                ffmpeg(args, **(kwargs | {"timeout": 0.5}))
                raise AssertionError("FFmpeg completed before the injected render deadline")
            return ffmpeg(args, **kwargs)

        pipeline.tools.ffmpeg = interrupt_render
        cpu_before, _, _ = metrics()
        start = perf_counter()
        if agentic:
            result = graph_result(build_video_graph(pipeline), state)
        else:
            result = fixed_video(pipeline, state)
        elapsed = perf_counter() - start
        cpu_after, _, _ = metrics()
    assert not (folder / ".render.mp4").exists()
    return {
        "status": result.status.value, "video_qa_passed": bool(result.quality and result.quality.passed),
        "duration_seconds": result.quality.duration_seconds if result.quality else None,
        "shots_with_expected_prompt_cue": sum(
            cue in asset.query.casefold() for cue, asset in zip(fixture["shot_cues"], result.media, strict=True)
        ),
        "shots_total": len(fixture["shots"]),
        "fixture_image_requests": transport.image_requests,
        "fixture_neurons": round(104.2 * transport.image_requests, 1),
        "fixture_usage": {MODEL: usage.model_dump()},
        "real_api_cost_usd": 0,
        "wall_seconds": round(elapsed, 4), "cpu_seconds_in_process_and_children": round(cpu_after - cpu_before, 4),
        "stage_seconds": result.timings_seconds, "errors": [item.code for item in result.errors],
    }


def local_benchmark(root, fixture, script, research):
    inputs = VideoInput(
        research_id=research.run_id, mode=ResearchMode.OFFLINE, title=fixture["topic"],
        settings=research.channel_config, script=script, sources=research.sources,
    )
    state = VideoState(run_id=uuid4(), inputs=inputs, created_at=utc_now())
    def unexpected_request(request):
        raise AssertionError(f"Unexpected request to {request.url.host}")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
        pipeline = VideoPipeline(config(root), root, client, lambda: None)
        start = perf_counter()
        before, _, _ = metrics()
        result = graph_result(build_video_graph(pipeline), state)
        after, rss, child_rss = metrics()
    elapsed = perf_counter() - start
    return {
        "status": result.status.value, "video_qa_passed": bool(result.quality and result.quality.passed),
        "stage_seconds": result.timings_seconds, "wall_seconds": round(elapsed, 4),
        "cpu_seconds_in_process_and_children": round(after - before, 4),
        "process_peak_rss_bytes": rss, "largest_terminated_child_peak_rss_bytes": child_rss,
        "duration_seconds": result.quality.duration_seconds if result.quality else None,
        "errors": [item.code for item in result.errors],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5, help="Research repetitions per arm.")
    parser.add_argument("--research-only", action="store_true")
    parser.add_argument("--local-benchmark", action="store_true", help="Run only the isolated local media benchmark.")
    arguments = parser.parse_args()
    if arguments.repeats < 1 or (arguments.research_only and arguments.local_benchmark):
        parser.error("Use positive repetitions and select at most one mode.")
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    report = {"platform": platform.platform(), "python": platform.python_version(), "research": {}, "media": {}}
    with TemporaryDirectory(prefix="autotube-evaluation-") as folder:
        root = Path(folder)
        if arguments.local_benchmark:
            research_result, script, research = compare_research(root, fixture, "unsupported_hook", True, 1)
            report["research"] = research_result
            report["media"] = local_benchmark(root, fixture, script, research)
            report["workflow_wall_seconds"] = round(research_result["median_seconds"] + report["media"]["wall_seconds"], 4)
        else:
            for case in ("clean", "unsupported_hook"):
                report["research"][case] = {}
                for label, agentic in (("fixed", False), ("langgraph", True)):
                    row, script, research = compare_research(root, fixture, case, agentic, arguments.repeats)
                    report["research"][case][label] = row
                    if case == "clean" and agentic:
                        accepted_script, accepted_research = script, research
            if not arguments.research_only:
                for case in ("clean", "render_interruption"):
                    report["media"][case] = {}
                    for label, agentic in (("fixed", False), ("langgraph", True)):
                        report["media"][case][label] = compare_media(
                            root / f"{case}-{label}", fixture, accepted_script, accepted_research, case, agentic,
                        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
