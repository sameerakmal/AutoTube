import re
from collections.abc import Callable
from datetime import timedelta
from itertools import zip_longest
from time import monotonic
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.agents.provider import ModelTask, Output, ResearchProblem, StructuredModel, utc_now
from app.agents.research import MIN_EVIDENCE, duplicate, evaluate_script, normalized, rank_topics, restricted
from app.graph.state import ApiUsage, RunStatus, WorkflowError, WorkflowStage, WorkflowState
from app.schemas.research import (
    Evidence, EvidenceProposal, EvidenceProposals, EvidenceSelection, ResearchMode, RevisionTarget, ScriptDraft,
    ScriptReview, ScriptVersion, SourceDocument, TopicProposal, TopicProposals,
)
from app.tools.research_sources import EVERGREEN_TOPICS, ResearchSources

MAX_REVISIONS = 3
MAX_CANDIDATES = 5
MAX_DISCOVERY_DOCUMENTS = 16
RECENT_SOURCE_AGE = timedelta(days=30)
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


def source_passages(documents: list[SourceDocument], restrictions: list[str]) -> list[EvidenceProposal]:
    by_source = []
    for document in documents:
        passages = [
            EvidenceProposal(source_id=document.source_id, excerpt=sentence)
            for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9“])", document.text)
            if 4 <= len(sentence.split()) and len(sentence) <= 400 and not restricted(sentence, restrictions)
        ]
        by_source.append(passages)
    selected: list[EvidenceProposal] = []
    seen: set[str] = set()
    remaining = 4200
    for row in zip_longest(*by_source):
        for passage in row:
            if passage is None:
                continue
            key = normalized(passage.excerpt)
            if key in seen or len(passage.excerpt) > remaining:
                continue
            selected.append(passage)
            seen.add(key)
            remaining -= len(passage.excerpt)
            if len(selected) == 24:
                return selected
    return selected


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
        state.sources = documents
        state.research_notes.extend(notes)

    def switch_topic(state: WorkflowState) -> None:
        if len(state.topic_attempts) >= MAX_CANDIDATES:
            raise ResearchProblem("insufficient_evidence", "Verified evidence recovery exhausted the five-topic limit")
        history = [*state.recent_topics, *historical_titles, *state.topic_attempts]
        topic = next((candidate for candidate in state.topic_candidates
                      if not duplicate(candidate.title, history)), None)
        load_evergreen = getattr(sources, "evergreen", None)
        if topic is None and load_evergreen and not state.manual_topic and not state.evergreen_checked:
            state.evergreen_checked = True
            state.research_notes.append("Checking official educational pages for an evergreen topic.")
            for title, angle, urls in EVERGREEN_TOPICS:
                if duplicate(title, history) or restricted(f"{title} {angle}", state.channel_config.restricted_topics):
                    continue
                documents, notes = load_evergreen(urls)
                state.research_notes.extend(notes)
                if not documents:
                    continue
                candidates = rank_topics(
                    [TopicProposal(title=title, angle=angle, source_ids=[source.source_id for source in documents],
                                   relevance=80, visual_potential=80, educational_value=90)],
                    documents, history, state.channel_config.restricted_topics,
                )
                if candidates:
                    topic = candidates[0]
                    known = {document.source_id for document in state.sources}
                    state.sources.extend(document for document in documents if document.source_id not in known)
                    state.topic_candidates.append(topic)
                    state.research_notes.append(f"Evergreen fallback found official educational material for “{title}”.")
                    break
        if topic is None:
            if state.topic_attempts:
                raise ResearchProblem("insufficient_evidence", "Verified evidence recovery exhausted the eligible topics")
            raise ResearchProblem("no_eligible_topic", "No eligible, source-backed topic remained after filtering")

        action = "Switched to" if state.topic_attempts else "Selected"
        state.selected_topic = topic
        state.topic_attempts.append(topic.title)
        state.research_notes.append(f"{action} “{topic.title}” (candidate {len(state.topic_attempts)} of {MAX_CANDIDATES}).")
        state.evidence = []
        state.alternative_source_ids = []
        state.evidence_strategy = "primary"
        state.topic_script_start = len(state.script_versions)

    def select(state: WorkflowState) -> None:
        recent = state.sources
        if getattr(sources, "evergreen", None) and not state.manual_topic:
            now = utc_now()
            recent = [source for source in state.sources if source.published_at is not None
                      and timedelta(0) <= now - source.published_at <= RECENT_SOURCE_AGE]
            if not recent:
                state.research_notes.append("No recent entries were available from approved news feeds.")
        if recent:
            offered = recent[:MAX_DISCOVERY_DOCUMENTS]
            result = ask(
                state, ModelTask.TOPICS, TopicProposals,
                niche=state.channel_config.niche,
                audience=state.channel_config.target_audience,
                restrictions=state.channel_config.restricted_topics,
                recent_titles=[*state.recent_topics, *state.topic_attempts],
                **({"approved_editorial_direction": state.strategy.model_dump(
                    include={"topic", "topic_family"}, mode="json",
                )} if state.strategy else {}),
                **({"requested_topic": state.manual_topic} if state.manual_topic else {}),
                sources=[source.model_dump(mode="json") | {"text": source.text[:420]} for source in offered],
            )
            state.topic_candidates = rank_topics(
                [candidate for candidate in result.candidates
                 if normalized(candidate.title) not in historical_titles
                 and (not state.manual_topic or normalized(candidate.title) == normalized(state.manual_topic))],
                offered, [*state.recent_topics, *state.topic_attempts], state.channel_config.restricted_topics,
            )
            if getattr(sources, "evergreen", None) and not state.manual_topic:
                news_slots = max(0, MAX_CANDIDATES - len(state.topic_attempts) - 1)
                state.topic_candidates = state.topic_candidates[:news_slots]
        switch_topic(state)
        if state.manual_topic:
            state.selected_topic = state.selected_topic.model_copy(update={"title": state.manual_topic})

    def reject_topic(state: WorkflowState) -> None:
        title = state.selected_topic.title
        state.research_notes.append(f"Rejected “{title}” because it had fewer than two verified excerpts.")
        if state.manual_topic:
            raise ResearchProblem("insufficient_evidence", "The requested topic lacked verified evidence")
        switch_topic(state)

    def collect(state: WorkflowState) -> None:
        topic = state.selected_topic
        assert topic is not None
        # Checkpoints from older runs did not include a candidate attempt history.
        if not state.topic_attempts:
            state.topic_attempts.append(topic.title)
        previous = state.script_versions[-1].evaluation if len(state.script_versions) > state.topic_script_start else None
        if state.evidence_strategy == "expand":
            expand = getattr(sources, "alternatives", None)
            if expand:
                documents, notes = expand(topic, state.sources)
                state.research_notes.extend(notes)
            else:
                documents = [source for source in state.sources if source.source_id not in topic.source_ids]
            state.alternative_source_ids = list(dict.fromkeys(
                source.source_id for source in documents if source.source_id not in topic.source_ids
            ))[:5]
            known = {document.source_id for document in state.sources}
            state.sources.extend(document for document in documents if document.source_id not in known)
            if not state.alternative_source_ids and not previous:
                state.research_notes.append(f"No new approved material was found for “{topic.title}”.")
                reject_topic(state)
                return
            state.evidence_strategy = "alternative"
            state.research_notes.append(
                f"Evidence recovery found {len(state.alternative_source_ids)} additional source documents for “{topic.title}”."
            )
            return

        expanded = state.evidence_strategy == "alternative"
        ids = state.alternative_source_ids + topic.source_ids if expanded else topic.source_ids
        by_id = {source.source_id: source for source in state.sources}
        available = {source_id: by_id[source_id] for source_id in ids if source_id in by_id}
        offered = list(available.values())
        try:
            if state.research_mode is ResearchMode.LIVE and (expanded or state.evergreen_checked):
                passages = source_passages(offered, state.channel_config.restricted_topics)
                if passages:
                    selection = ask(
                        state, ModelTask.SELECT_PASSAGES, EvidenceSelection,
                        topic=topic.model_dump(mode="json"),
                        feedback=previous.issues if previous else [],
                        restrictions=state.channel_config.restricted_topics,
                        passages=[{
                            "id": index, "source": available[entry.source_id].title, "text": entry.excerpt,
                        } for index, entry in enumerate(passages, 1)],
                    )
                    entries = [passages[index - 1] for index in selection.passage_ids if 1 <= index <= len(passages)]
                else:
                    entries = []
            else:
                proposals = ask(
                    state, ModelTask.EVIDENCE, EvidenceProposals,
                    topic=topic.model_dump(mode="json"),
                    retry=expanded,
                    feedback=previous.issues if previous else [],
                    sources=[document.model_dump(mode="json") for document in offered],
                )
                entries = proposals.excerpts
        except ResearchProblem as problem:
            if problem.pause or problem.code != "invalid_model_output":
                raise
            state.research_notes.append(f"The model returned invalid evidence output for “{topic.title}”.")
            entries = []
        verified = list(state.evidence)
        used = {normalized(entry.excerpt) for entry in verified}
        for entry in entries:
            if len(verified) >= 8:
                break
            source = available.get(entry.source_id)
            excerpt = normalized(entry.excerpt)
            if (
                source and len(entry.excerpt.split()) >= 4 and entry.excerpt in source.text
                and not any(excerpt in text or text in excerpt for text in used)
                and not restricted(entry.excerpt, state.channel_config.restricted_topics)
            ):
                used.add(excerpt)
                verified.append(Evidence(**entry.model_dump(), evidence_id=f"E{len(verified) + 1}"))
        state.evidence = verified
        if len(verified) >= MIN_EVIDENCE:
            if expanded:
                state.research_notes.append(f"Recovered {len(verified)} verified excerpts for “{topic.title}”.")
        elif expanded:
            reject_topic(state)
        else:
            state.evidence_strategy = "expand"
            state.research_notes.append(f"“{topic.title}” yielded fewer than two verified excerpts. Checking related official pages.")

    def draft(state: WorkflowState) -> None:
        assert state.selected_topic is not None
        settings = state.channel_config
        previous = state.script_versions[-1] if len(state.script_versions) > state.topic_script_start else None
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
            if stage is WorkflowStage.COLLECT_EVIDENCE:
                state.evidence = []
                if state.evidence_strategy == "primary":
                    state.evidence_strategy = "expand"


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
    builder.add_conditional_edges(
        START,
        lambda snapshot: (WorkflowStage.COLLECT_EVIDENCE.value
                          if snapshot["data"]["stage"] == WorkflowStage.COLLECT_EVIDENCE.value
                          else WorkflowStage.RESEARCH_TOPICS.value),
        [WorkflowStage.RESEARCH_TOPICS.value, WorkflowStage.COLLECT_EVIDENCE.value],
    )
    return builder
