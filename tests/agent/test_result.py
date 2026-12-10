"""Unit tests for the shared run result."""

from pathlib import Path
import pytest
from agentrig import AgentResult, Status
from agentrig.clits import CliToolResult

pytestmark = pytest.mark.unit


def test_shared_result_collects_and_reports_context_turns():
    result = AgentResult()
    assert result.status is Status.PENDING
    assert result.markRunning().appendText("one").appendText(" two") is result
    assert result.status is Status.RUNNING and result.started
    result.addArtifact("output", "~/output")
    result.setContextTurns("context", ["a", "b"])
    assert result.artifacts["output"] == Path("~/output")
    assert result.text == "one two"
    assert result.turns == 2 and result.added_turn_ids == ("a", "b")
    assert not result.complete
    assert result.markSucceeded().complete
    assert result.status is Status.SUCCEEDED


def test_failures_and_invalid_values():
    result = AgentResult().markFailed("failed")
    assert result.status is Status.FAILED and not result.complete
    assert result.error
    assert result.markUnsupported("no projection").status is Status.UNSUPPORTED
    assert AgentResult().markRejected("denied").status is Status.REJECTED
    assert result.markCancelled().error is None
    with pytest.raises(ValueError):
        result.setContextTurns("ctx", ["same", "same"])
    with pytest.raises(TypeError):
        result.addArtifact("file", 3)


def test_cli_results_preserve_record_identity():
    tool_result = CliToolResult("review")
    results = {tool_result.name: tool_result}
    result = AgentResult().setCliTools(results)
    results.clear()
    assert result.cli_tools[tool_result.name] is tool_result
