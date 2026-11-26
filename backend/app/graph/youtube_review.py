from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.schemas.youtube import ReviewDecision


class ReviewState(TypedDict, total=False):
    video_id: str
    review_round: int
    decision: dict


def receive_decision(state: ReviewState) -> ReviewState:
    decision = ReviewDecision.model_validate(interrupt({
        "action": "review_youtube_metadata",
        "video_id": state["video_id"],
        "review_round": state["review_round"],
    }))
    return {"decision": decision.model_dump(mode="json")}


def build_review_graph():
    builder = StateGraph(ReviewState)
    builder.add_node("approval", receive_decision)
    builder.add_edge(START, "approval")
    builder.add_edge("approval", END)
    return builder
