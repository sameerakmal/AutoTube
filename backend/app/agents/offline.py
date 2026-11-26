import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from app.agents.provider import ModelTask, Output, validate_output
from app.core.config import BACKEND_DIR
from app.graph.state import ApiUsage
from app.schemas.research import CriticScores, ScriptDraft, SourceDocument
from app.schemas.settings import ChannelSettings

FIXTURE = BACKEND_DIR.parent / "fixtures" / "research_demo.json"


class OfflineResearch:
    """Deterministic demo doubles. This module makes no external calls."""

    name = "offline_fixture"

    def __init__(self, fixture: Path = FIXTURE):
        self.data = json.loads(fixture.read_text(encoding="utf-8"))

    def discover(self, settings: ChannelSettings) -> tuple[list[SourceDocument], list[str]]:
        sources = TypeAdapter(list[SourceDocument]).validate_python(self.data["sources"])
        return sources, ["Offline demo. Sources and model responses are synthetic fixtures."]

    def generate(
        self, task: ModelTask, payload: dict[str, Any], schema: type[Output]
    ) -> tuple[Output, ApiUsage]:
        if task is ModelTask.REVIEW:
            draft = ScriptDraft.model_validate(payload["script"])
            repair_needed = "green cheese" in draft.hook.narration
            response = {
                "scores": dict.fromkeys(CriticScores.model_fields, 92),
                "segments": [
                    {
                        "segment_id": segment_id,
                        "verdict": (
                            "unsupported" if repair_needed and segment_id == "hook"
                            else "supported" if segment.evidence_ids else "no_claim"
                        ),
                        "reason": (
                            "The source packet contains no support for this claim."
                            if repair_needed and segment_id == "hook" else "Offline fixture verdict."
                        ),
                    }
                    for segment_id, segment in draft.segments().items()
                ],
                "improvements": ["Replace the unsupported hook with a question."] if repair_needed else [],
            }
        elif task is ModelTask.SCRIPT and not payload["feedback"]:
            response = self.data["script"] | {
                "hook": {"narration": "The Moon is made of green cheese.", "evidence_ids": []}
            }
        else:
            response = self.data[task.value]
        usage = ApiUsage()
        return validate_output(schema, response, usage), usage
