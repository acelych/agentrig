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


@pytest.mark.unit
def test_status_value_object_semantics():
    import pickle

    canonical = Status.FAILED_CONTEXT_VERIFY
    assert isinstance(canonical, Status) and isinstance(canonical, int)
    assert canonical.name == "FAILED_CONTEXT_VERIFY"
    assert canonical.value == int(canonical) == 105
    assert canonical.desc is None
    assert repr(canonical) == "<Status.FAILED_CONTEXT_VERIFY: 105>"
    assert Status(105) is canonical

    with_desc = canonical("  stage=deserialize;\n  export mismatch  ")
    assert isinstance(with_desc, Status)
    assert with_desc.name == "FAILED_CONTEXT_VERIFY"
    assert with_desc.value == int(with_desc) == 105
    assert with_desc.desc == "stage=deserialize; export mismatch"
    assert with_desc == canonical and with_desc == 105
    assert hash(with_desc) == hash(canonical)
    assert with_desc in {canonical}
    assert with_desc.base() is Status.FAILED
    assert with_desc.base().desc is None
    assert repr(with_desc) == "<Status.FAILED_CONTEXT_VERIFY: 105 ('stage=deserialize; export mismatch')>"
    assert Status(with_desc) is canonical

    assert pickle.loads(pickle.dumps(canonical)) is canonical
    restored = pickle.loads(pickle.dumps(with_desc))
    assert restored == with_desc and restored.desc == with_desc.desc

    with pytest.raises(ValueError):
        Status(999)
    with pytest.raises(TypeError):
        canonical(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        canonical("   \n\t  ")
    with pytest.raises(AttributeError):
        with_desc.desc = "mutate"  # type: ignore[misc]
    assert len(Status.members()) == 17
    assert Status.SUCCEEDED in Status.members()
