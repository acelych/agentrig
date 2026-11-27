"""Unit tests for the execution result value object."""

from dataclasses import FrozenInstanceError
import pytest

from agentrig.exec import ExecutionResult

pytestmark = pytest.mark.unit


def test_result_shape_and_immutability():
    result = ExecutionResult("exited", 0)
    with pytest.raises(FrozenInstanceError):
        result.status = "failed"
    with pytest.raises(ValueError):
        ExecutionResult("unknown", None)
    with pytest.raises(ValueError):
        ExecutionResult("exited", None)
    with pytest.raises(TypeError):
        ExecutionResult("exited", True)
    with pytest.raises(TypeError):
        ExecutionResult("failed", None, stdout=None)
