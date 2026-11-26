from collections.abc import Callable
from time import monotonic, perf_counter

from langgraph.graph import END, START, StateGraph

from app.agents.provider import ResearchProblem, utc_now
from app.graph.research import CheckpointState, MAX_REVISIONS
from app.graph.state import RunStatus, WorkflowError, WorkflowStage
from app.graph.video_state import VideoState
from app.services.video_pipeline import VideoPipeline
from app.tools.video_tools import VideoProblem

MAX_MEDIA_EXECUTION_SECONDS = 20 * 60


def recover(state: VideoState, problem: VideoProblem) -> None:
    target = problem.retry_at
    remaining = sum(state.retries.values()) < min(MAX_REVISIONS, state.inputs.settings.retry_limit)
    retry = target is not None and remaining
    state.errors.append(WorkflowError(
        stage=state.stage, code=problem.code, message=str(problem), retryable=retry,
    ))
    if retry:
        state.retries[target] = state.retries.get(target, 0) + 1
        state.next_stage = target
    else:
        state.status = RunStatus.FAILED
        state.finished_at = utc_now()


def video_stages(pipeline: VideoPipeline) -> dict[
    WorkflowStage, tuple[Callable[[VideoState], None], WorkflowStage | None, list[WorkflowStage]]
]:
    return {
        WorkflowStage.SELECT_MEDIA: (
            pipeline.select_media, WorkflowStage.GENERATE_NARRATION,
            [WorkflowStage.SELECT_MEDIA, WorkflowStage.RENDER_VIDEO],
        ),
        WorkflowStage.GENERATE_NARRATION: (
            pipeline.synthesize, WorkflowStage.GENERATE_SUBTITLES,
            [WorkflowStage.GENERATE_NARRATION, WorkflowStage.GENERATE_SCRIPT],
        ),
        WorkflowStage.GENERATE_SCRIPT: (pipeline.revise_script, WorkflowStage.SELECT_MEDIA, [WorkflowStage.GENERATE_SCRIPT]),
        WorkflowStage.GENERATE_SUBTITLES: (pipeline.subtitles, WorkflowStage.RENDER_VIDEO, []),
        WorkflowStage.RENDER_VIDEO: (
            pipeline.render, WorkflowStage.CHECK_QUALITY,
            [WorkflowStage.SELECT_MEDIA, WorkflowStage.GENERATE_NARRATION,
             WorkflowStage.GENERATE_SUBTITLES, WorkflowStage.RENDER_VIDEO],
        ),
        WorkflowStage.CHECK_QUALITY: (
            pipeline.quality, None,
            [WorkflowStage.GENERATE_SUBTITLES, WorkflowStage.GENERATE_NARRATION, WorkflowStage.RENDER_VIDEO],
        ),
    }


def video_nodes(
    stages: dict[WorkflowStage, tuple[Callable[[VideoState], None], WorkflowStage | None, list[WorkflowStage]]],
) -> dict[WorkflowStage, Callable[[CheckpointState], CheckpointState]]:
    started = monotonic()

    def node(stage: WorkflowStage, action: Callable[[VideoState], None]):
        def execute(snapshot: CheckpointState) -> CheckpointState:
            state = VideoState.model_validate(snapshot["data"])
            state.stage = stage
            state.status = RunStatus.RUNNING
            state.next_stage = None
            start = perf_counter()
            try:
                if monotonic() - started > MAX_MEDIA_EXECUTION_SECONDS:
                    raise VideoProblem("media_timeout", "The video workflow exceeded its execution time limit.")
                action(state)
            except VideoProblem as problem:
                recover(state, problem)
            except ResearchProblem as problem:
                if problem.pause:
                    problem.stage = stage
                    raise
                recover(state, VideoProblem(problem.code, str(problem)))
            except OSError:
                recover(state, VideoProblem("artifact_io_failed", "The workflow could not read or write a local artifact."))
            elapsed = state.timings_seconds.get(stage.value, 0) + (perf_counter() - start)
            state.timings_seconds[stage.value] = round(elapsed, 4)
            return {"data": state.model_dump(mode="json")}
        return execute

    return {stage: node(stage, action) for stage, (action, _, _) in stages.items()}


def build_video_graph(pipeline: VideoPipeline) -> StateGraph:
    stages = video_stages(pipeline)

    def choose(snapshot: CheckpointState) -> str:
        state = VideoState.model_validate(snapshot["data"])
        if state.status in {RunStatus.SUCCEEDED, RunStatus.FAILED}:
            return END
        destination = state.next_stage or stages[state.stage][1]
        return destination.value if destination else END

    builder = StateGraph(CheckpointState)
    for stage, execute in video_nodes(stages).items():
        builder.add_node(stage.value, execute)
    for stage, (_, next_stage, recovery) in stages.items():
        destinations = recovery + ([next_stage] if next_stage else [])
        builder.add_conditional_edges(stage.value, choose, [target.value for target in destinations] + [END])
    builder.add_edge(START, WorkflowStage.SELECT_MEDIA.value)
    return builder
