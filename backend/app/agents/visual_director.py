from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, ValidationError

from app.agents.provider import INSTRUCTIONS, ModelTask, ResearchProblem
from app.agents.routing import build_model, configured_providers
from app.core.config import AppConfig
from app.schemas.research import Passage, StructuredOutput
from app.schemas.video import VideoInput

STYLE = (
    "Full-bleed vertical 9:16 stylized 3D editorial illustration, matte materials, "
    "soft amber key light, muted teal rim light, deep navy shadows, restrained warm earth tones, "
    "one clean subject framed near the central upper half, readable depth, full image at the edges, "
    "lower quarter with quiet visual detail for separately added captions, no text, logos or borders."
)
STYLE_OVERRIDES = {
    "macro still life": "Macro still-life illustration with tactile surfaces and tight framing.",
    "silhouette composition": "Bold silhouette-led illustration with simple shapes and strong separation.",
}


def visual_style(inputs: VideoInput) -> str:
    emphasis = STYLE_OVERRIDES.get(inputs.strategy.visual_style) if inputs.strategy else None
    return f"{emphasis} {STYLE}" if emphasis else STYLE


Motion = Literal["push_in", "pull_back", "pan_left", "pan_right", "tilt_up"]
Transition = Literal["cut", "fade"]


class VisualShot(StructuredOutput):
    prompt: Passage
    motion: Motion
    transition: Transition


class VisualPlan(StructuredOutput):
    shots: list[VisualShot] = Field(min_length=5, max_length=8)


@dataclass(frozen=True)
class ShotTarget:
    key: str
    segment: str
    fraction: float


def shot_targets(inputs: VideoInput) -> list[ShotTarget]:
    segments = inputs.script.draft.segments()
    counts = dict.fromkeys(segments, 1)
    # Keep the hook and closing intact and divide the longest narrated scenes first.
    while sum(counts.values()) < 5:
        segment = max(
            (key for key in segments if key.startswith("scene_")),
            key=lambda key: len(segments[key].narration.split()) / counts[key],
        )
        counts[segment] += 1
    return [
        ShotTarget(f"{segment}-{index + 1}", segment, index / count)
        for segment, count in counts.items() for index in range(count)
    ]


def direct_visuals(
    config: AppConfig, client: httpx.Client, inputs: VideoInput, targets: list[ShotTarget], folder: Path,
    reserve, record,
) -> VisualPlan | None:
    config = config.model_copy(update={"llm_primary_provider": "groq", "llm_fallback_provider": "gemini"})
    script = inputs.script.draft
    style = visual_style(inputs)
    signature = sha256(
        (inputs.title + inputs.script.model_dump_json() + style + INSTRUCTIONS[ModelTask.VISUALS]).encode()
    ).hexdigest()
    path = folder / f"visual-plan-{signature}.json"

    def check(plan: VisualPlan) -> None:
        if (
            len(plan.shots) != len(targets)
            or len({shot.prompt.strip().casefold() for shot in plan.shots}) != len(targets)
        ):
            raise ResearchProblem("invalid_model_output", "The visual plan must cover every shot with a distinct prompt.")

    if path.is_file():
        try:
            plan = VisualPlan.model_validate_json(path.read_text(encoding="utf-8"))
            check(plan)
            return plan
        except (ValidationError, ResearchProblem):
            pass
    if not configured_providers(config):
        return None

    evidence = {item.evidence_id: item.excerpt for item in inputs.script.evidence}
    model = build_model(config, client, min(1, inputs.settings.retry_limit), reserve, record)
    try:
        plan, _ = model.generate(
            ModelTask.VISUALS,
            {
                "topic": inputs.title,
                "style": style,
                "segments": {
                    key: {"narration": segment.narration,
                          "evidence": [evidence[item] for item in segment.evidence_ids if item in evidence],
                          "visual_keywords": getattr(segment, "visual_keywords", [])}
                    for key, segment in script.segments().items()
                },
                "targets": [
                    {"segment": target.segment, "section_fraction": target.fraction}
                    for target in targets
                ],
            }, VisualPlan, check=check,
        )
    except ResearchProblem:
        return None
    temporary = path.with_suffix(".tmp")
    temporary.write_text(plan.model_dump_json(indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return plan
