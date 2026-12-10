"""Unit tests for the execution result value object."""

from dataclasses import FrozenInstanceError
import pytest

from agentrig import Status
from agentrig.exec import ExecutionResult

pytestmark = pytest.mark.unit


def test_result_shape_and_immutability():
    result = ExecutionResult(Status.SUCCEEDED, 0)
    with pytest.raises(FrozenInstanceError):
        result.status = Status.FAILED
    with pytest.raises(ValueError):
        ExecutionResult(Status.RUNNING, None)
    with pytest.raises(ValueError):
        ExecutionResult(Status.SUCCEEDED, None)
    with pytest.raises(TypeError):
        ExecutionResult(Status.SUCCEEDED, True)
    with pytest.raises(TypeError):
        ExecutionResult(Status.FAILED, None, stdout=None)


@pytest.mark.parametrize("status", [0, False, "succeeded"])
def test_result_requires_status_member(status):
    with pytest.raises(TypeError):
        ExecutionResult(status, 0)
