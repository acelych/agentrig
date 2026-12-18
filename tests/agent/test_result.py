"""Public status codes and event value contracts."""

from datetime import UTC, datetime

import pytest

from agentrig import AgentEvent, AgentResult, Answer, Status

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("code, status, base", [
    (101, Status.FAILED_CLEANUP, Status.FAILED),
    (102, Status.FAILED_EARLY_EXIT, Status.FAILED),
    (103, Status.FAILED_USAGE, Status.FAILED),
    (201, Status.CANCELLED_INTERRUPT, Status.CANCELLED),
    (401, Status.UNSUPPORTED_IMAGE, Status.UNSUPPORTED),
    (402, Status.UNSUPPORTED_PDF, Status.UNSUPPORTED),
    (0, Status.SUCCEEDED, Status.SUCCEEDED),
])
def test_status_codes_and_base_categories(code, status, base):
    assert Status(code) is status
    assert status.base() is base
    assert base.base() is base


def test_agent_event_automatically_records_utc_timestamp():
    before = datetime.now(UTC)
    event = AgentEvent(Status.RUNNING)
    after = datetime.now(UTC)

    assert isinstance(event.timestamp, datetime)
    assert event.timestamp.tzinfo is UTC
    assert before <= event.timestamp <= after
    assert event == AgentEvent(Status.RUNNING)
    with pytest.raises(TypeError):
        AgentEvent(Status.RUNNING, timestamp=before)
    with pytest.raises(TypeError):
        AgentEvent(Status.RUNNING, None, None, before)


def test_agent_event_cannot_be_rebound():
    event = AgentEvent(Status.UPDATED, Answer("original"), "child")
    for field, value in (
        ("status", Status.FAILED), ("turn", Answer("replacement")), ("session_id", None), ("timestamp", None),
    ):
        with pytest.raises(AttributeError):
            setattr(event, field, value)


@pytest.mark.parametrize("args, error", [
    ((0,), TypeError),
    ((Status.FAILED_CLEANUP,), ValueError),
    ((Status.UPDATED,), TypeError),
    ((Status.UPDATED, "not a turn"), TypeError),
    ((Status.SUCCEEDED, Answer("unexpected turn")), ValueError),
    ((Status.RUNNING, None, ""), ValueError),
    ((Status.RUNNING, None, 1), ValueError),
])
def test_agent_event_rejects_invalid_fields(args, error):
    with pytest.raises(error):
        AgentEvent(*args)


@pytest.mark.parametrize("status", [Status.UNSUPPORTED_IMAGE, Status.UNSUPPORTED_PDF])
def test_modality_terminal_status_survives_result_delivery(status):
    result = AgentResult()
    with pytest.raises(ValueError):
        result._publish(status, session_id="child")
    result._publish(Status.RUNNING)
    result._publish(status)
    assert result.join() is result
    assert result.status is status
    assert [event.status for event in result.getEventIter()] == [Status.RUNNING, status]
