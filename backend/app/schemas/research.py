from enum import StrEnum
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Passage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Score = Annotated[int, Field(ge=0, le=100, strict=True)]


class StructuredOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResearchMode(StrEnum):
    OFFLINE = "offline"
    LIVE = "live"


class SourceDocument(StructuredOutput):
    source_id: ShortText
    title: ShortText
    url: HttpUrl
    text: Passage
    retrieved_at: AwareDatetime
    published_at: AwareDatetime | None = None


class TopicProposal(StructuredOutput):
    title: ShortText
    angle: ShortText
    source_ids: list[ShortText] = Field(min_length=1, max_length=5)
    relevance: Score
    visual_potential: Score
    educational_value: Score


class TopicProposals(StructuredOutput):
    candidates: list[TopicProposal] = Field(max_length=5)


class RankedTopic(TopicProposal):
    score: Score
    timeliness: Score
    novelty: Score
    source_coverage: Score
    selection_reason: ShortText


class EvidenceProposal(StructuredOutput):
    source_id: ShortText
    excerpt: ShortText


class EvidenceProposals(StructuredOutput):
    excerpts: list[EvidenceProposal] = Field(max_length=8)


class EvidenceSelection(StructuredOutput):
    passage_ids: list[Annotated[int, Field(strict=True)]] = Field(max_length=8)


class Evidence(EvidenceProposal):
    evidence_id: ShortText


class NarrationSegment(StructuredOutput):
    narration: Passage
    evidence_ids: list[ShortText] = Field(max_length=8)


class ScriptScene(NarrationSegment):
    visual_keywords: list[ShortText] = Field(min_length=1, max_length=5)


class ScriptDraft(StructuredOutput):
    hook: NarrationSegment
    scenes: list[ScriptScene] = Field(min_length=1, max_length=6)
    closing: NarrationSegment

    def segments(self) -> dict[str, NarrationSegment]:
        return {
            "hook": self.hook,
            **{f"scene_{i}": scene for i, scene in enumerate(self.scenes, 1)},
            "closing": self.closing,
        }


class ClaimVerdict(StrEnum):
    SUPPORTED = "supported"
    NO_CLAIM = "no_claim"
    UNSUPPORTED = "unsupported"
    CONTRADICTED = "contradicted"


class SegmentReview(StructuredOutput):
    segment_id: ShortText
    verdict: ClaimVerdict
    reason: ShortText


class CriticScores(StructuredOutput):
    accuracy: Score
    source_support: Score
    clarity: Score
    originality: Score
    relevance: Score
    hook: Score
    flow: Score
    duration: Score
    safety: Score


class ScriptReview(StructuredOutput):
    scores: CriticScores
    segments: list[SegmentReview] = Field(max_length=8)
    improvements: list[ShortText] = Field(max_length=8)


class RevisionTarget(StrEnum):
    SCRIPT = "script"
    RESEARCH = "research"


class ScriptEvaluation(StructuredOutput):
    review: ScriptReview
    issues: list[str]
    score: Score
    estimated_duration_seconds: float
    passed: bool
    revision_target: RevisionTarget | None = None


class ScriptVersion(StructuredOutput):
    draft: ScriptDraft
    evidence: list[Evidence]
    evaluation: ScriptEvaluation | None = None
