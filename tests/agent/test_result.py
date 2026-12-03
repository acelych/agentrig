"""Unit tests for the shared run result."""

from pathlib import Path
import pytest
from agentrig.utils.result import AgentResult, AgentResultStatus

pytestmark = pytest.mark.unit


def test_shared_result_collects_and_reports_context_turns():
    result = AgentResult()
    assert result.markRunning().appendText("one").appendText(" two") is result
    result.addArtifact("output", "~/output")
    result.setContextTurns("context", ["a", "b"])
    assert result.artifacts["output"] == Path("~/output")
    assert result.text == "one two"
    assert result.turns == 2 and result.added_turn_ids == ("a", "b")
    assert not result.complete
    assert result.markSucceeded().complete


def test_failures_and_invalid_values():
    result = AgentResult().markFailed("failed")
    assert result.status is AgentResultStatus.FAILED and not result.complete
    assert result.error == "failed" and not hasattr(result, "error_kind")
    assert result.markUnsupported("no projection").status == "unsupported"
    assert result.markCancelled().error is None
    with pytest.raises(ValueError):
        result.setContextTurns("ctx", ["same", "same"])
    with pytest.raises(TypeError):
        result.addArtifact("file", 3)
