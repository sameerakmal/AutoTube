from datetime import UTC
from uuid import UUID, uuid4

import httpx
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.agents.analytics import duration_band, observed_winner
from app.agents.provider import ModelTask, ResearchProblem, utc_now
from app.agents.research import duplicate, restricted
from app.agents.routing import build_model, configured_providers
from app.core.config import AppConfig
from app.models.database import AnalyticsSnapshotRow, StrategyRunRow, WorkflowRunRow, YouTubeConnectionRow
from app.schemas.settings import ChannelSettings
from app.schemas.strategy import (
    AnalyticsSnapshot, ApprovedStrategy, EditorialDirection, PerformanceReport, Recommendation, StrategyDecision, StrategyIdeas, StrategyView,
)
from app.services.analytics_reports import hook_style, performance_report
from app.services.research_runs import read_channel_settings, reserve_daily_request
from app.services.youtube_analytics import MAX_SNAPSHOT_AGE
from app.services.youtube_publications import publication_lock

VISUAL_STYLES = ("editorial 3D", "macro still life", "silhouette composition")


def recent_editorial(session: Session) -> tuple[list[str], dict[str, str]]:
    titles = []
    families = {}
    for row in session.scalars(select(WorkflowRunRow).where(
        WorkflowRunRow.research_mode == "live",
    ).order_by(WorkflowRunRow.created_at.desc(), WorkflowRunRow.id.desc()).limit(100)):
        if row.selected_topic:
            titles.append(row.selected_topic)
        if row.strategy:
            direction = ApprovedStrategy.model_validate(row.strategy)
            titles.append(direction.topic)
            if row.selected_topic:
                families.setdefault(direction.topic_family.casefold(), direction.topic_family)
    for row in session.scalars(select(StrategyRunRow).order_by(
        StrategyRunRow.created_at.desc(), StrategyRunRow.id.desc(),
    ).limit(100)):
        if row.decision:
            index = row.decision["recommendation_index"]
            directions = row.recommendations if index is None else [row.recommendations[index]]
            titles.extend(direction["topic"] for direction in directions)
    return titles, families


def valid_idea(direction: EditorialDirection, titles: list[str], settings: ChannelSettings) -> bool:
    return (
        settings.min_duration_seconds <= direction.duration_seconds <= settings.max_duration_seconds
        and direction.hook.endswith("?")
        and not restricted(" ".join((direction.topic, direction.topic_family, direction.hook, direction.pacing)),
                           settings.restricted_topics)
        and not duplicate(direction.topic, titles)
    )


def local_ideas(settings: ChannelSettings, titles: list[str], families: dict[str, str]) -> list[EditorialDirection]:
    niche = settings.niche or "the channel's educational niche"
    target = (settings.min_duration_seconds + settings.max_duration_seconds) // 2
    experiments = (
        ("One object that makes {subject} easier to understand", "What can one object teach us about this?",
         "Use one clear reveal followed by a short explanation.", "macro still life", "Objects and mechanisms"),
        ("A common question about {subject}", "What would you ask first about this?",
         "Give the viewer one question, two short beats, and a concise answer.", "editorial 3D", "Common questions"),
        ("A visual comparison that clarifies {subject}", "How would you tell these two ideas apart?",
         "Introduce the comparison, reveal one difference, then recap.", "silhouette composition", "Visual comparisons"),
        ("A closer look at the evidence behind {subject}", "How could we check this idea for ourselves?",
         "Open with the question, introduce one observation, then explain what it supports.", "editorial 3D", "Evidence"),
    )
    ideas = []
    for subject, family in [(name, name) for name in families.values()] + [(niche, None)]:
        for topic, hook, pacing, style, exploration in experiments:
            direction = EditorialDirection(
                topic=topic.format(subject=subject)[:160], topic_family=family or exploration, hook=hook,
                pacing=pacing, visual_style=style, duration_seconds=target,
            )
            if valid_idea(direction, titles + [idea.topic for idea in ideas], settings):
                ideas.append(direction)
    return ideas


def recommendations(
    ideas: list[EditorialDirection], report: PerformanceReport, families: dict[str, str], settings: ChannelSettings,
) -> tuple[list[Recommendation], dict]:
    # Applying the same rule to a labelled synthetic report is useful for tests.
    snapshots = {video.snapshot.id: video.snapshot for video in report.videos}
    retention = [
        comparison for comparison in report.comparisons
        if comparison.status == "observed" and comparison.metric == "averageViewPercentage"
    ]
    winners = {}
    for dimension in ("topic_family", "duration", "visual_style", "hook_style"):
        matches = [item for item in retention if item.dimension == dimension]
        lower = {item.lower_group for item in matches}
        winners[dimension] = {
            item.higher_group: item for item in matches if item.higher_group not in lower
        }
    explore, revisit = [], []
    pacing = observed_winner(report, "narration_pacing")
    pacing_evidence = [item for item in retention if item.dimension == "narration_pacing" and item.higher_group == pacing]
    for idea in ideas:
        family = idea.topic_family.casefold()
        earlier = family in families
        family_signal = winners["topic_family"].get(family)
        if family_signal:
            cohort_ids = set(family_signal.groups[family])
            for video in report.videos:
                if video.snapshot.id not in cohort_ids:
                    continue
                measured = round(video.duration_seconds) if video.duration_seconds is not None else None
                style = video.visual_style
                preferred = {}
                if (
                    measured is not None and settings.min_duration_seconds <= measured <= settings.max_duration_seconds
                    and duration_band(measured) in winners["duration"]
                ):
                    preferred["duration_seconds"] = measured
                if style in VISUAL_STYLES and style in winners["visual_style"]:
                    preferred["visual_style"] = style
                if preferred:
                    idea = idea.model_copy(update=preferred)
                    break
        if pacing and settings.language.casefold() == "english":
            idea = idea.model_copy(update={"pacing": f"Aim for {pacing} where compatible with narration and caption QA."})
        matched = [
            family_signal,
            winners["duration"].get(duration_band(idea.duration_seconds)),
            winners["visual_style"].get(idea.visual_style),
        ]
        matched.append(winners["hook_style"].get(hook_style(idea.hook)))
        observations = [item for item in matched if item is not None]
        if pacing and settings.language.casefold() == "english":
            observations.extend(pacing_evidence)
        evidence_ids = list(dict.fromkeys(
            sid for item in observations for ids in item.groups.values() for sid in ids
        ))
        if observations:
            dimensions = ", ".join(item.dimension.replace("_", " ") for item in observations)
            rationale = (
                f"Test a distinct angle. First-week average percentage viewed was consistently higher in the sampled "
                f"cohorts for {dimensions}. These observations support a trial and leave its outcome uncertain."
            )
        elif earlier:
            rationale = "Test a different angle in a familiar topic family. Comparable evidence for this idea is limited."
        else:
            rationale = "Explore a new topic family with a source-backed angle. Its performance is untested."
        recommendation = Recommendation(
            **idea.model_dump(), intent="revisit" if earlier else "explore", rationale=rationale,
            confidence=0.6 if evidence_ids else 0.25, evidence_ids=evidence_ids, observations=observations,
        )
        (revisit if earlier else explore).append(recommendation)
    revisit.sort(key=lambda item: (
        item.topic_family.casefold() in winners["topic_family"], len(item.evidence_ids),
    ), reverse=True)
    explore.sort(key=lambda item: len(item.evidence_ids), reverse=True)
    ordered = [item for pair in zip(explore, revisit) for item in pair]
    paired = min(len(explore), len(revisit))
    chosen = (ordered + explore[paired:] + revisit[paired:])[:4]
    return chosen, {
        str(sid): snapshots[sid].model_dump(mode="json") for item in chosen for sid in item.evidence_ids
    }


def strategy_view(session: Session, row: StrategyRunRow) -> StrategyView:
    evidence = {}
    if row.evidence:
        evidence = {
            UUID(snapshot.id): AnalyticsSnapshot.model_validate(snapshot.result)
            for snapshot in session.scalars(select(AnalyticsSnapshotRow).where(
                AnalyticsSnapshotRow.id.in_(row.evidence["snapshot_ids"]),
                AnalyticsSnapshotRow.channel_id == row.channel_id,
                AnalyticsSnapshotRow.collected_at > utc_now() - MAX_SNAPSHOT_AGE,
            ))
        }
    directions = []
    for value in row.recommendations:
        item = Recommendation.model_validate(value)
        if item.evidence_ids and not set(item.evidence_ids).issubset(evidence):
            item = item.model_copy(update={
                "evidence_ids": [], "observations": [], "confidence": 0.25,
                "rationale": "Try this distinct editorial direction as an untested experiment. Supporting data expired.",
            })
        directions.append(item)
    return StrategyView(
        id=UUID(row.id), created_at=row.created_at.replace(tzinfo=UTC), provider=row.provider, reason=row.reason,
        recommendations=directions, evidence=evidence, decision=row.decision,
    )


def propose_strategy(engine: Engine, config: AppConfig, client: httpx.Client, *,
                     strategy_id: UUID | None = None, report: PerformanceReport | None = None) -> StrategyView:
    with publication_lock(config):
        with Session(engine) as session:
            if strategy_id and (saved := session.get(StrategyRunRow, str(strategy_id))):
                return strategy_view(session, saved)
            settings = read_channel_settings(session)
            titles, families = recent_editorial(session)
            connection = session.get(YouTubeConnectionRow, 1)
            channel = connection.channel_id if connection and connection.encrypted_tokens else None
        if report is None:
            report = performance_report(engine, config)
        provider, reason = "local", "live_setup"
        ideas = []

        def reserve(_: str) -> None:
            with Session(engine) as session:
                reserve_daily_request(session, settings.daily_api_request_limit, "model request")
                session.commit()

        def validate(output: StrategyIdeas) -> None:
            seen = list(titles)
            for idea in output.directions:
                if not valid_idea(idea, seen, settings):
                    raise ResearchProblem("invalid_model_output", "The editorial direction is repetitive or out of bounds.")
                seen.append(idea.topic)
            revisits = sum(idea.topic_family.casefold() in families for idea in output.directions)
            if families and revisits in (0, len(output.directions)):
                raise ResearchProblem("invalid_model_output", "Include exploration and a fresh angle in a prior family.")

        routes = config.model_copy(update={"llm_primary_provider": "groq", "llm_fallback_provider": "gemini"})
        if configured_providers(routes):
            model = build_model(routes, client, min(1, settings.retry_limit), reserve)
            try:
                output, _ = model.generate(ModelTask.STRATEGY, {
                    "niche": settings.niche, "audience": settings.target_audience,
                    "recent_titles": titles[:40], "recent_families": list(families.values())[:20],
                    "restrictions": settings.restricted_topics, "language": settings.language,
                    "duration_seconds": [settings.min_duration_seconds, settings.max_duration_seconds],
                    "visual_styles": VISUAL_STYLES,
                }, StrategyIdeas, check=validate)
                provider, reason, ideas = model.provider, None, output.directions
            except ResearchProblem as problem:
                reason = problem.code
        if not ideas:
            ideas = local_ideas(settings, titles, families)
        chosen, evidence = recommendations(ideas, report, families, settings)
        if not chosen:
            raise ResearchProblem("strategy_no_ideas", "No distinct eligible directions fit the current settings.")
        with Session(engine) as session:
            row = StrategyRunRow(
                id=str(strategy_id or uuid4()), channel_id=channel if evidence else None,
                provider=provider, reason=reason or ("insufficient_analytics" if not evidence else None),
                recommendations=[item.model_dump(mode="json") for item in chosen],
                evidence={"snapshot_ids": list(evidence)} if evidence else {},
            )
            session.add(row)
            session.commit()
            return strategy_view(session, row)


def read_strategy(session: Session, strategy_id: UUID) -> StrategyRunRow:
    row = session.get(StrategyRunRow, str(strategy_id))
    if not row:
        raise ResearchProblem("unknown_strategy", "No strategy exists with that ID.")
    return row


def decide_strategy(engine: Engine, strategy_id: UUID, index: int | None, note: str) -> StrategyView:
    with Session(engine) as session:
        row = read_strategy(session, strategy_id)
        if index is not None and not 0 <= index < len(row.recommendations):
            raise ResearchProblem("strategy_index", "Choose a listed recommendation index.")
        decision = StrategyDecision(recommendation_index=index, note=note, decided_at=utc_now())
        result = session.execute(update(StrategyRunRow).where(
            StrategyRunRow.id == row.id, StrategyRunRow.decision.is_(None),
        ).values(decision=decision.model_dump(mode="json")))
        if result.rowcount != 1:
            raise ResearchProblem("strategy_already_decided", "This strategy already has a recorded decision.")
        session.commit()
        return strategy_view(session, row)


def approved_direction(session: Session, strategy_id: UUID, settings: ChannelSettings) -> ApprovedStrategy:
    row = read_strategy(session, strategy_id)
    index = row.decision["recommendation_index"] if row.decision else None
    if index is None:
        raise ResearchProblem("strategy_unapproved", "Approve a recommendation before using it in production.")
    direction = Recommendation.model_validate(row.recommendations[index])
    if not valid_idea(direction, [], settings):
        raise ResearchProblem("strategy_settings_changed", "The approved recommendation conflicts with current settings.")
    return ApprovedStrategy(
        strategy_id=strategy_id, recommendation_index=index,
        **direction.model_dump(include=set(EditorialDirection.model_fields)),
    )
