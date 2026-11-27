from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langsmith import tracing_context
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.gemini import MODEL as LEGACY_MODEL
from app.agents.offline import OfflineResearch
from app.agents.provider import ResearchProblem, StructuredModel, utc_now
from app.agents.research import normalized
from app.agents.routing import build_model, configured_providers
from app.core.config import AppConfig
from app.core.execution import media_lock, workspace_lock as workspace_lock
from app.graph.research import CheckpointState, build_research_graph
from app.graph.state import ApiUsage, RunStatus, WorkflowError, WorkflowStage, WorkflowState
from app.models.database import ChannelConfigRow, LLMUsageRow, ModelUsageRow, VideoProductionRow, WorkflowRunRow
from app.schemas.research import ResearchMode
from app.schemas.settings import ChannelSettings
from app.schemas.strategy import ApprovedStrategy
from app.services.publishing_controls import test_production_budget
from app.tools.research_sources import APPROVED_FEEDS, ApprovedRssSources, ResearchSources

TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


def read_channel_settings(session: Session) -> ChannelSettings:
    row = session.get(ChannelConfigRow, 1)
    if row is None:
        raise ResearchProblem("missing_settings", "Apply the backend database migrations first")
    return ChannelSettings.model_validate(row.settings)


def reserve_daily_request(session: Session, limit: int | None, budget: str) -> None:
    if not limit:
        raise ResearchProblem("daily_request_limit", f"The live {budget} budget is paused", pause=True)
    day = utc_now().date()
    available = (
        update(ModelUsageRow)
        .where(ModelUsageRow.day == day, ModelUsageRow.requests < limit)
        .values(requests=ModelUsageRow.requests + 1)
    )
    if session.execute(available).rowcount != 1:
        reserved = False
        if session.get(ModelUsageRow, day) is None:
            session.add(ModelUsageRow(day=day, requests=1))
            try:
                session.flush()
                reserved = True
            except IntegrityError:
                session.rollback()
                reserved = session.execute(available).rowcount == 1
        if not reserved:
            raise ResearchProblem("daily_request_limit", f"The UTC daily {budget} limit was reached", pause=True)


def reserve_model_request(
    engine: Engine, run_id: UUID, model: str | None = None, *, video: bool = False,
) -> None:
    with Session(engine) as session:
        limit = read_channel_settings(session).daily_api_request_limit
        if video and limit:
            limit = max(limit, test_production_budget(session, str(run_id), utc_now()) or limit)
        budget = "API request" if video else "model request"
        reserve_daily_request(session, limit, budget)
        run_table = VideoProductionRow if video else WorkflowRunRow
        result = session.execute(
            update(run_table)
            .where(run_table.id == str(run_id))
            .values(model_requests=run_table.model_requests + 1)
        )
        if result.rowcount != 1:
            raise ResearchProblem("unknown_run", "No research run exists with that ID")
        if model is not None:
            entry = session.get(LLMUsageRow, (str(run_id), model))
            if entry is None:
                session.add(LLMUsageRow(
                    run_id=str(run_id), model=model, requests=1, input_tokens=0, output_tokens=0,
                ))
            else:
                entry.requests += 1
        session.commit()


def record_model_tokens(engine: Engine, run_id: UUID, model: str, usage: ApiUsage) -> None:
    with Session(engine) as session:
        session.execute(
            update(LLMUsageRow).where(LLMUsageRow.run_id == str(run_id), LLMUsageRow.model == model).values(
                input_tokens=LLMUsageRow.input_tokens + usage.input_tokens,
                output_tokens=LLMUsageRow.output_tokens + usage.output_tokens,
            )
        )
        session.commit()


def model_usage(session: Session, run_id: str) -> dict[str, ApiUsage]:
    return {
        row.model: ApiUsage(requests=row.requests, input_tokens=row.input_tokens, output_tokens=row.output_tokens)
        for row in session.scalars(select(LLMUsageRow).where(LLMUsageRow.run_id == run_id))
    }


def adopt_legacy_usage(engine: Engine, state: WorkflowState) -> None:
    usage = state.api_usage.get(LEGACY_MODEL)
    if not usage or not usage.requests:
        return
    with Session(engine) as session:
        if not model_usage(session, str(state.run_id)):
            session.add(LLMUsageRow(run_id=str(state.run_id), model=LEGACY_MODEL, **usage.model_dump()))
            session.commit()


def row_for_run(session: Session, run_id: UUID) -> WorkflowRunRow:
    row = session.get(WorkflowRunRow, str(run_id))
    if row is None or row.research_mode is None or row.research_input is None:
        raise ResearchProblem("unknown_run", "No research run exists with that ID")
    return row


def record_state(engine: Engine, state: WorkflowState) -> None:
    with Session(engine) as session:
        row = row_for_run(session, state.run_id)
        reconcile_requests(session, row, state)
        row.status = state.status.value
        row.stage = state.stage.value
        row.updated_at = utc_now()
        row.finished_at = state.finished_at
        row.selected_topic = state.selected_topic.title if state.selected_topic else None
        row.research_error = state.errors[-1].model_dump(mode="json") if state.errors else None
        session.commit()


def reconcile_requests(session: Session, row: WorkflowRunRow, state: WorkflowState) -> None:
    if state.research_mode is ResearchMode.LIVE and row.model_requests:
        usage = model_usage(session, row.id)
        if usage:
            state.api_usage.update(usage)
        else:
            # Existing databases recorded requests under Gemini only.
            previous = state.api_usage.get(LEGACY_MODEL, ApiUsage())
            state.api_usage[LEGACY_MODEL] = previous.model_copy(update={"requests": row.model_requests})


def checkpoint_data(saver: SqliteSaver, run_id: str) -> dict | None:
    checkpoint = saver.get({"configurable": {"thread_id": run_id}})
    return checkpoint["channel_values"].get("data") if checkpoint else None


class ResearchRunner:
    def __init__(self, engine: Engine, config: AppConfig):
        self.engine = engine
        self.config = config
        self.checkpoint_path = config.research_checkpoint_path

    def require_live_credentials(self) -> None:
        if not configured_providers(self.config):
            raise ResearchProblem(
                "live_setup", "Configure a selected LLM provider and confirm its free tier",
            )

    def require_live_setup(self, settings: ChannelSettings) -> None:
        self.require_live_credentials()
        if (
            not settings.niche or not settings.daily_api_request_limit
            or any(str(feed) not in APPROVED_FEEDS for feed in settings.preferred_sources)
        ):
            raise ResearchProblem("live_setup", "Set a niche and a positive API request limit, and use only approved RSS feeds")

    def create(
        self, mode: ResearchMode, *, strategy_id: UUID | None = None, manual_topic: str | None = None,
        dashboard_id: UUID | None = None,
    ) -> UUID:
        if manual_topic and (mode is not ResearchMode.LIVE or strategy_id is not None):
            raise ResearchProblem("invalid_topic_mode", "Choose a manual topic or an approved strategy for live research.")
        strategy = None
        with Session(self.engine) as session:
            if strategy_id is not None and mode is not ResearchMode.LIVE:
                raise ResearchProblem("strategy_requires_live", "Use an approved strategy with a live research run.")
            if mode is ResearchMode.LIVE:
                settings = read_channel_settings(session)
                self.require_live_setup(settings)
            else:
                settings = ChannelSettings(niche="Space education")
            if strategy_id is not None:
                from app.services.strategies import approved_direction

                strategy = approved_direction(session, strategy_id, settings)
            run_id = dashboard_id or uuid4()
            session.add(WorkflowRunRow(
                id=str(run_id), status=RunStatus.QUEUED, stage=WorkflowStage.LOAD_CONTEXT,
                research_mode=mode.value, research_input=settings.model_dump(mode="json"),
                manual_topic=manual_topic, dashboard_managed=dashboard_id is not None,
                strategy=strategy.model_dump(mode="json") if strategy else None,
            ))
            session.commit()
        return run_id

    def load(self, run_id: UUID) -> WorkflowState:
        with Session(self.engine) as session:
            row = row_for_run(session, run_id)
            return self.load_state(session, row)

    def load_state(self, session: Session, row: WorkflowRunRow) -> WorkflowState:
        if self.checkpoint_path.exists():
            with SqliteSaver.from_conn_string(str(self.checkpoint_path)) as saver:
                data = checkpoint_data(saver, row.id)
            if data is not None:
                state = WorkflowState.model_validate(data)
                reconcile_requests(session, row, state)
                if row.status == RunStatus.QUEUED and row.stage == WorkflowStage.LOAD_CONTEXT:
                    # Explicit requeue of a failed daily test. The prior checkpoint stays in the timeline.
                    if (state.stage is WorkflowStage.COLLECT_EVIDENCE and state.selected_topic and state.errors
                            and state.errors[-1].code == "invalid_model_output"):
                        state.status = RunStatus.QUEUED
                        state.finished_at = None
                        state.research_notes.append("Resumed evidence collection using numbered source passages.")
                        state.errors = []
                        return state
                    attempted = state.topic_attempts or ([state.selected_topic.title] if state.selected_topic else [])
                    return WorkflowState(
                        run_id=state.run_id, channel_config=state.channel_config,
                        created_at=state.created_at, research_mode=state.research_mode, strategy=state.strategy,
                        manual_topic=state.manual_topic, api_usage=state.api_usage, topic_attempts=attempted,
                        research_notes=[*state.research_notes, "Restarted research in the original daily generation test slot."],
                    )
                if row.status == RunStatus.PAUSED and state.status not in TERMINAL:
                    state.status = RunStatus.PAUSED
                    state.stage = WorkflowStage(row.stage)
                    if row.research_error:
                        state.errors.append(WorkflowError.model_validate(row.research_error))
                return state

        if row.status in TERMINAL or row.status == RunStatus.PAUSED or row.stage != WorkflowStage.LOAD_CONTEXT:
            raise ResearchProblem("missing_checkpoint", "The research checkpoint for this run is unavailable")
        created_at = row.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        state = WorkflowState(
            run_id=UUID(row.id), channel_config=ChannelSettings.model_validate(row.research_input),
            status=RunStatus(row.status), research_mode=ResearchMode(row.research_mode),
            created_at=created_at, manual_topic=row.manual_topic, strategy=ApprovedStrategy.model_validate(row.strategy) if row.strategy else None,
        )
        reconcile_requests(session, row, state)
        return state

    @contextmanager
    def providers(self, state: WorkflowState) -> Iterator[tuple[StructuredModel, ResearchSources]]:
        if state.research_mode is ResearchMode.OFFLINE:
            fixture = OfflineResearch()
            yield fixture, fixture
            return
        self.require_live_credentials()
        adopt_legacy_usage(self.engine, state)
        with httpx.Client(timeout=20, trust_env=False) as client:
            yield (
                build_model(
                    self.config, client, state.channel_config.retry_limit,
                    partial(reserve_model_request, self.engine, state.run_id),
                    partial(record_model_tokens, self.engine, state.run_id),
                ),
                ApprovedRssSources(client),
            )

    def resume(self, run_id: UUID) -> WorkflowState:
        with (media_lock(self.config),
              workspace_lock(self.checkpoint_path, busy="Another research run is active in this workspace"),
              tracing_context(enabled=False)):
            state = self.load(run_id)
            if state.status in TERMINAL:
                record_state(self.engine, state)
                return state
            with self.providers(state) as (model, sources):
                with SqliteSaver.from_conn_string(str(self.checkpoint_path)) as saver:
                    return self.execute(state, saver, model, sources)

    def recent_live_topics(self, saver: SqliteSaver, run_id: UUID) -> list[str]:
        with Session(self.engine) as session:
            rows = list(session.scalars(
                select(WorkflowRunRow)
                .where(
                    WorkflowRunRow.id != str(run_id),
                    WorkflowRunRow.research_mode == ResearchMode.LIVE.value,
                    WorkflowRunRow.status.in_([RunStatus.SUCCEEDED, RunStatus.RUNNING, RunStatus.PAUSED]),
                )
                .order_by(WorkflowRunRow.updated_at.desc())
                .limit(100)
            ))
        titles: list[str] = []
        for row in rows:
            if row.selected_topic:
                titles.append(row.selected_topic)
            elif row.status in {RunStatus.RUNNING, RunStatus.PAUSED}:
                # The checkpoint may be ahead of the run row if the previous process stopped.
                data = checkpoint_data(saver, row.id)
                if data:
                    state = WorkflowState.model_validate(data)
                    if state.selected_topic:
                        titles.append(state.selected_topic.title)
        return titles

    def execute(
        self, state: WorkflowState, saver: SqliteSaver, model: StructuredModel, sources: ResearchSources
    ) -> WorkflowState:
        config = {"configurable": {"thread_id": str(state.run_id)}, "recursion_limit": 40}
        titles = None
        historical = set()
        if state.research_mode is ResearchMode.LIVE:
            titles = self.recent_live_topics(saver, state.run_id)
            with Session(self.engine) as session:
                historical = {normalized(title) for title in session.scalars(
                    select(WorkflowRunRow.selected_topic).distinct().where(
                        WorkflowRunRow.id != str(state.run_id), WorkflowRunRow.research_mode == ResearchMode.LIVE,
                        WorkflowRunRow.status == RunStatus.SUCCEEDED, WorkflowRunRow.selected_topic.is_not(None),
                    ),
                )}
        graph = build_research_graph(model, sources, titles, historical_titles=historical).compile(checkpointer=saver)
        snapshot = graph.get_state(config)
        initial: CheckpointState | None = None
        if "data" not in snapshot.values or (state.status is RunStatus.QUEUED and snapshot.next == ()):
            state.status = RunStatus.RUNNING
            initial = {"data": state.model_dump(mode="json")}

        try:
            for output in graph.stream(initial, config, stream_mode="values", durability="sync"):
                state = WorkflowState.model_validate(output["data"])
                record_state(self.engine, state)
        except ResearchProblem as problem:
            if not problem.pause:
                raise
            data = checkpoint_data(saver, str(state.run_id))
            if data is not None:
                state = WorkflowState.model_validate(data)
            state.status = RunStatus.PAUSED
            state.stage = problem.stage or state.stage
            state.errors.append(WorkflowError(
                stage=state.stage, code=problem.code, message=str(problem), retryable=True,
                retry_after=problem.retry_after,
            ))
            record_state(self.engine, state)

        return state
