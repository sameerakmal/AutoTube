from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.graph.state import ApiUsage, RunStatus, WorkflowStage, WorkflowState
from app.schemas.settings import ChannelSettings


def test_workflow_state_round_trips_through_json():
    state = WorkflowState(
        run_id=uuid4(),
        channel_config=ChannelSettings(niche="Ocean currents"),
        retries={WorkflowStage.GENERATE_SCRIPT: 1},
        api_usage={"test-provider": ApiUsage(requests=1, input_tokens=42)},
    )
    restored = WorkflowState.model_validate_json(state.model_dump_json())
    assert restored == state
    assert restored.status is RunStatus.QUEUED
    assert restored.stage is WorkflowStage.LOAD_CONTEXT


def test_workflow_state_rejects_negative_retry_counts():
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        WorkflowState(
            run_id=uuid4(),
            channel_config=ChannelSettings(),
            retries={WorkflowStage.GENERATE_SCRIPT: -1},
        )
