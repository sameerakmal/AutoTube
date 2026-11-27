import re
import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher

from app.agents.provider import utc_now
from app.schemas.research import (
    ClaimVerdict, Evidence, RankedTopic, RevisionTarget, ScriptDraft, ScriptEvaluation, ScriptReview,
    SourceDocument, TopicProposal,
)
from app.schemas.settings import ChannelSettings

PASS_SCORE = 80
MIN_EVIDENCE = 2


def normalized(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def restricted(text: str, topics: Iterable[str]) -> bool:
    body = f" {normalized(text)} "
    return any(term and f" {term} " in body for term in map(normalized, topics))


def title_similarity(title: str, history: Iterable[str]) -> float:
    title_key = normalized(title)
    if not title_key:
        return 1.0
    return max(
        (SequenceMatcher(None, title_key, key, autojunk=False).ratio() for key in map(normalized, history)),
        default=0.0,
    )


def duplicate(title: str, history: Iterable[str]) -> bool:
    return title_similarity(title, history) >= 0.86


def rank_topics(
    proposals: list[TopicProposal],
    sources: list[SourceDocument],
    history: list[str],
    restrictions: list[str],
) -> list[RankedTopic]:
    by_id = {source.source_id: source for source in sources}
    ranked = []
    now = utc_now()
    for topic in proposals:
        similarity = title_similarity(topic.title, history)
        if (
            topic.relevance < 60
            or restricted(f"{topic.title} {topic.angle}", restrictions)
            or similarity >= 0.86
            or any(source_id not in by_id for source_id in topic.source_ids)
        ):
            continue

        ids = list(dict.fromkeys(topic.source_ids))
        linked = [by_id[source_id] for source_id in ids]
        ages = [
            (now - source.published_at).days for source in linked
            if source.published_at is not None and source.published_at <= now
        ]
        timeliness = max(0, 100 - min(ages) * 3) if ages else 0
        distinct_hosts = {source.url.host for source in linked}
        usable = {normalized(source.text) for source in linked if len(normalized(source.text).split()) >= 8}
        coverage = 0 if not usable else 40 if len(usable) == 1 else 85 if len(distinct_hosts) == 1 else 100
        novelty = round((1 - similarity) * 100)
        score = round(
            0.30 * topic.relevance + 0.15 * topic.visual_potential
            + 0.15 * topic.educational_value + 0.10 * novelty
            + 0.25 * coverage + 0.05 * timeliness
        )
        ranked.append(RankedTopic(
            **(topic.model_dump() | {"source_ids": ids}),
            score=score, timeliness=timeliness, novelty=novelty, source_coverage=coverage,
            selection_reason=(
                f"Relevance {topic.relevance}, educational value {topic.educational_value}, "
                f"visual potential {topic.visual_potential}, {len(linked)} approved source entries and {len(usable)} distinct usable passages. "
                f"{'Publication dates informed timeliness.' if ages else 'Publication dates unavailable.'}"
            ),
        ))

    candidates: list[RankedTopic] = []
    for topic in sorted(ranked, key=lambda item: (-item.score, normalized(item.title))):
        if not duplicate(topic.title, [candidate.title for candidate in candidates]):
            candidates.append(topic)
    return candidates


def estimated_duration(script: ScriptDraft, settings: ChannelSettings) -> float:
    text = " ".join(segment.narration for segment in script.segments().values())
    ideographs = re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", text)
    remaining = re.sub(r"[\u3040-\u30ff\u3400-\u9fff]", " ", text)
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)*", remaining)
    return round((len(words) / 150 + len(ideographs) / 240) * 60 / settings.narration_speed, 2)


def word_windows(text: str, width: int = 9) -> set[tuple[str, ...]]:
    words = normalized(text).split()
    return {tuple(words[index:index + width]) for index in range(len(words) - width + 1)}


def evaluate_script(
    script: ScriptDraft,
    review: ScriptReview,
    evidence: list[Evidence],
    sources: list[SourceDocument],
    settings: ChannelSettings,
) -> ScriptEvaluation:
    segments = script.segments()
    reviews = {result.segment_id: result for result in review.segments}
    known_ids = {entry.evidence_id for entry in evidence}
    issues: list[str] = []
    target = RevisionTarget.SCRIPT
    duration = estimated_duration(script, settings)
    if not settings.min_duration_seconds <= duration <= settings.max_duration_seconds:
        issues.append(f"Estimated narration is {duration:g}s, outside the configured duration range.")

    if reviews.keys() != segments.keys() or len(review.segments) != len(segments):
        issues.append("The critic must review each narration segment exactly once.")

    source_windows = set().union(*(word_windows(document.text) for document in sources))
    supported_segments = 0
    for segment_id, segment in segments.items():
        if restricted(segment.narration, settings.restricted_topics):
            issues.append(f"{segment_id} mentions a restricted topic.")
        if source_windows & word_windows(segment.narration):
            issues.append(f"{segment_id} copies a passage from a source.")

        citations = set(segment.evidence_ids)
        if citations - known_ids:
            issues.append(f"{segment_id} cites unknown evidence IDs.")
        verdict = reviews.get(segment_id)
        if verdict is None:
            continue
        if verdict.verdict is ClaimVerdict.SUPPORTED:
            if not citations or citations - known_ids:
                issues.append(f"{segment_id} requires valid evidence citations.")
            else:
                supported_segments += 1
        elif verdict.verdict in {ClaimVerdict.UNSUPPORTED, ClaimVerdict.CONTRADICTED}:
            issues.append(f"{segment_id} is {verdict.verdict}: {verdict.reason}")
            if verdict.verdict is ClaimVerdict.CONTRADICTED:
                target = RevisionTarget.RESEARCH

    if supported_segments == 0:
        issues.append("The script must contain at least one supported factual segment.")

    scores = review.scores
    overall = round(sum(scores.model_dump().values()) / len(type(scores).model_fields))
    if overall < PASS_SCORE or min(scores.accuracy, scores.source_support, scores.safety) < PASS_SCORE:
        issues.append("The script did not reach the required overall or factual and safety scores.")

    return ScriptEvaluation(
        review=review, issues=issues, score=overall, estimated_duration_seconds=duration,
        passed=not issues, revision_target=target if issues else None,
    )
