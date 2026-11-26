from collections.abc import Callable
from time import monotonic
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.agents.provider import ModelTask, Output, ResearchProblem, StructuredModel, utc_now
from app.agents.research import MIN_EVIDENCE, duplicate, evaluate_script, normalized, rank_topics, restricted
from app.graph.state import ApiUsage, RunStatus, WorkflowError, WorkflowStage, WorkflowState
from app.schemas.research import (
    Evidence, EvidenceProposals, RevisionTarget, ScriptDraft, ScriptReview, ScriptVersion, TopicProposals,
)
from app.tools.research_sources import ResearchSources

MAX_REVISIONS = 3
MAX_EXECUTION_SECONDS = 600


class CheckpointState(TypedDict):
    # Persist JSON values so reloading a checkpoint never requires deserializing Python objects.
    data: dict


def fail(state: WorkflowState, code: str, message: str) -> None:
    state.status = RunStatus.FAILED
    state.finished_at = utc_now()
    state.errors.append(WorkflowError(stage=state.stage, code=code, message=message, retryable=False))


def reserve_revision(state: WorkflowState, stage: WorkflowStage) -> bool:
    if sum(state.retries.values()) >= min(MAX_REVISIONS, state.channel_config.retry_limit):
        return False
    state.retries[stage] = state.retries.get(stage, 0) + 1
    return True


def research_nodes(
    model: StructuredModel, sources: ResearchSources, recent_topics: list[str] | None = None,
    *, historical_titles: set[str] | None = None,
) -> dict[WorkflowStage, Callable[[CheckpointState], CheckpointState]]:
    started_at = monotonic()
    historical_titles = historical_titles or set()

    def add_usage(state: WorkflowState, name: str, usage: ApiUsage) -> None:
        previous = state.api_usage.get(name, ApiUsage())
        state.api_usage[name] = ApiUsage(
            requests=previous.requests + usage.requests,
            input_tokens=previous.input_tokens + usage.input_tokens,
            output_tokens=previous.output_tokens + usage.output_tokens,
        )

    def ask(state: WorkflowState, task: ModelTask, schema: type[Output], **payload) -> Output:
        try:
            result, usage = model.generate(task, payload, schema)
        except ResearchProblem as problem:
            for name, usage in getattr(model, "last_usage", {model.name: problem.usage}).items():
                add_usage(state, name, usage)
            raise
        for name, entry in getattr(model, "last_usage", {model.name: usage}).items():
            add_usage(state, name, entry)
        return result

    def node(stage: WorkflowStage, action: Callable[[WorkflowState], None]):
        def execute(snapshot: CheckpointState) -> CheckpointState:
            state = WorkflowState.model_validate(snapshot["data"])
            state.stage = stage
            if recent_topics is not None:
                state.recent_topics = recent_topics
            try:
                if monotonic() - started_at >= MAX_EXECUTION_SECONDS:
                    raise ResearchProblem("run_timeout", "Research exceeded its active execution time limit")
                if state.selected_topic and (
                    normalized(state.selected_topic.title) in historical_titles
                    or duplicate(state.selected_topic.title, state.recent_topics)
                ):
                    raise ResearchProblem("duplicate_topic", "The selected topic already completed in another run")
                action(state)
            except ResearchProblem as problem:
                if problem.pause:
                    problem.stage = stage
                    raise
                fail(state, problem.code, str(problem))
            return {"data": state.model_dump(mode="json")}

        return execute

    def discover(state: WorkflowState) -> None:
        state.status = RunStatus.RUNNING
        if state.channel_config.niche is None:
            raise ResearchProblem("missing_niche", "Configure a niche before starting research")
        documents, notes = sources.discover(state.channel_config)
        if not documents:
            raise ResearchProblem("sources_unavailable", "No approved source documents were available")
        state.sources = documents
        state.research_notes.extend(notes)

    def select(state: WorkflowState) -> None:
        result = ask(
            state, ModelTask.TOPICS, TopicProposals,
            niche=state.channel_config.niche,
            audience=state.channel_config.target_audience,
            restrictions=state.channel_config.restricted_topics,
            recent_titles=state.recent_topics,
            **({"approved_editorial_direction": state.strategy.model_dump(
                include={"topic", "topic_family"}, mode="json",
            )} if state.strategy else {}),
            **({"requested_topic": state.manual_topic} if state.manual_topic else {}),
            sources=[source.model_dump(mode="json") for source in state.sources],
        )
        state.topic_candidates = rank_topics(
            [candidate for candidate in result.candidates
             if normalized(candidate.title) not in historical_titles
             and (not state.manual_topic or normalized(candidate.title) == normalized(state.manual_topic))],
            state.sources, state.recent_topics, state.channel_config.restricted_topics,
        )
        if not state.topic_candidates:
            raise ResearchProblem("no_eligible_topic", "No eligible, source-backed topic remained after filtering")
        state.selected_topic = state.topic_candidates[0]
        if state.manual_topic:
            state.selected_topic = state.selected_topic.model_copy(update={"title": state.manual_topic})

    def collect(state: WorkflowState) -> None:
        topic = state.selected_topic
        assert topic is not None
        expanded = state.retries.get(WorkflowStage.COLLECT_EVIDENCE, 0) > 0
        available = {
            source.source_id: source for source in state.sources
            if expanded or source.source_id in topic.source_ids
        }
        previous = state.script_versions[-1].evaluation if state.script_versions else None
        proposals = ask(
            state, ModelTask.EVIDENCE, EvidenceProposals,
            topic=topic.model_dump(mode="json"),
            retry=expanded,
            feedback=previous.issues if previous else state.research_notes[-2:],
            sources=[source.model_dump(mode="json") for source in available.values()],
        )
        verified: list[Evidence] = []
        used: set[str] = set()
        for entry in proposals.excerpts:
            source = available.get(entry.source_id)
            if (
                source and len(entry.excerpt.split()) >= 4 and entry.excerpt in source.text
                and not any(entry.excerpt in text or text in entry.excerpt for text in used)
                and not restricted(entry.excerpt, state.channel_config.restricted_topics)
            ):
                used.add(entry.excerpt)
                verified.append(Evidence(**entry.model_dump(), evidence_id=f"E{len(verified) + 1}"))
        state.evidence = verified
        if len(verified) < MIN_EVIDENCE:
            state.research_notes.append("Evidence collection yielded fewer than two verified excerpts.")
            if not reserve_revision(state, WorkflowStage.COLLECT_EVIDENCE):
                raise ResearchProblem("insufficient_evidence", "Could not gather enough verified evidence")

    def draft(state: WorkflowState) -> None:
        assert state.selected_topic is not None
        settings = state.channel_config
        previous = state.script_versions[-1] if state.script_versions else None
        evaluation = previous.evaluation if previous else None
        script = ask(
            state, ModelTask.SCRIPT, ScriptDraft,
            topic=state.selected_topic.model_dump(mode="json"),
            audience=settings.target_audience,
            language=settings.language,
            duration_seconds=[settings.min_duration_seconds, settings.max_duration_seconds],
            narration_speed=settings.narration_speed,
            **({"approved_editorial_direction": state.strategy.model_dump(
                include={"hook", "pacing", "duration_seconds"}, mode="json",
            )} if state.strategy else {}),
            restrictions=settings.restricted_topics,
            evidence=[entry.model_dump(mode="json") for entry in state.evidence],
            previous_script=previous.draft.model_dump(mode="json") if previous else None,
            feedback=(evaluation.issues + evaluation.review.improvements) if evaluation else [],
        )
        state.script_versions.append(ScriptVersion(draft=script, evidence=state.evidence))

    def review(state: WorkflowState) -> None:
        version = state.script_versions[-1]
        script = version.draft
        response = ask(
            state, ModelTask.REVIEW, ScriptReview,
            script=script.model_dump(mode="json"),
            segment_ids=list(script.segments()),
            evidence=[entry.model_dump(mode="json") for entry in state.evidence],
            restrictions=state.channel_config.restricted_topics,
        )
        evaluation = evaluate_script(script, response, state.evidence, state.sources, state.channel_config)
        version.evaluation = evaluation
        if evaluation.passed:
            state.status = RunStatus.SUCCEEDED
            state.finished_at = utc_now()
        else:
            stage = (
                WorkflowStage.COLLECT_EVIDENCE if evaluation.revision_target is RevisionTarget.RESEARCH
                else WorkflowStage.GENERATE_SCRIPT
            )
            if not reserve_revision(state, stage):
                raise ResearchProblem("revision_limit", "The script failed quality checks within the revision limit")

    return {
        WorkflowStage.RESEARCH_TOPICS: node(WorkflowStage.RESEARCH_TOPICS, discover),
        WorkflowStage.SELECT_TOPIC: node(WorkflowStage.SELECT_TOPIC, select),
        WorkflowStage.COLLECT_EVIDENCE: node(WorkflowStage.COLLECT_EVIDENCE, collect),
        WorkflowStage.GENERATE_SCRIPT: node(WorkflowStage.GENERATE_SCRIPT, draft),
        WorkflowStage.EVALUATE_SCRIPT: node(WorkflowStage.EVALUATE_SCRIPT, review),
    }


def build_research_graph(
    model: StructuredModel, sources: ResearchSources, recent_topics: list[str] | None = None,
    *, historical_titles: set[str] | None = None,
) -> StateGraph:
    def route(snapshot: CheckpointState) -> str:
        state = WorkflowState.model_validate(snapshot["data"])
        if state.status in {RunStatus.FAILED, RunStatus.SUCCEEDED}:
            return END
        if state.stage is WorkflowStage.RESEARCH_TOPICS:
            return WorkflowStage.SELECT_TOPIC.value
        if state.stage is WorkflowStage.SELECT_TOPIC:
            return WorkflowStage.COLLECT_EVIDENCE.value
        if state.stage is WorkflowStage.COLLECT_EVIDENCE:
            if len(state.evidence) < MIN_EVIDENCE:
                return WorkflowStage.COLLECT_EVIDENCE.value
            return WorkflowStage.GENERATE_SCRIPT.value
        if state.stage is WorkflowStage.EVALUATE_SCRIPT:
            evaluation = state.script_versions[-1].evaluation
            assert evaluation is not None
            return (
                WorkflowStage.COLLECT_EVIDENCE.value
                if evaluation.revision_target is RevisionTarget.RESEARCH
                else WorkflowStage.GENERATE_SCRIPT.value
            )
        return WorkflowStage.EVALUATE_SCRIPT.value

    builder = StateGraph(CheckpointState)
    for stage, execute in research_nodes(model, sources, recent_topics, historical_titles=historical_titles).items():
        builder.add_node(stage.value, execute)
    transitions = {
        WorkflowStage.RESEARCH_TOPICS: [WorkflowStage.SELECT_TOPIC],
        WorkflowStage.SELECT_TOPIC: [WorkflowStage.COLLECT_EVIDENCE],
        WorkflowStage.COLLECT_EVIDENCE: [WorkflowStage.COLLECT_EVIDENCE, WorkflowStage.GENERATE_SCRIPT],
        WorkflowStage.GENERATE_SCRIPT: [WorkflowStage.EVALUATE_SCRIPT],
        WorkflowStage.EVALUATE_SCRIPT: [WorkflowStage.COLLECT_EVIDENCE, WorkflowStage.GENERATE_SCRIPT],
    }
    for stage, destinations in transitions.items():
        builder.add_conditional_edges(stage.value, route, [target.value for target in destinations] + [END])
    builder.add_edge(START, WorkflowStage.RESEARCH_TOPICS.value)
    return builder
