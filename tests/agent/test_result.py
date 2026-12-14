"""Unit tests for the shared run result."""

from itertools import islice
from queue import Queue
from threading import Event, Thread

import pytest

from agentrig import AgentContext, AgentResult, Answer, CliToolResult, Prompt, Status

pytestmark = pytest.mark.unit


def test_status_segments_and_base_members():
    assert {status.name: status.value for status in Status} == {
        "SUCCEEDED": 0, "PENDING": 6, "RUNNING": 7, "UPDATED": 8,
        "FAILED": 100, "CANCELLED": 200, "TIMEOUT": 300,
        "UNSUPPORTED": 400, "REJECTED": 500,
    }
    assert all(status.base() is status for status in Status)


def test_main_turns_are_shared_and_iterators_replay_independently():
    result = AgentResult()
    assert result.status is Status.PENDING
    first, second = result.getTurnsIter(), result.getTurnsIter()
    prompt, answer = Prompt("request"), Answer("reply")
    result._publish(Status.RUNNING)
    with result._condition:
        result.turns.append(prompt)
        result._publish(Status.UPDATED)
    assert result.status is Status.RUNNING
    assert next(first) is prompt
    with result._condition:
        result.turns.append(answer)
        result._publish(Status.SUCCEEDED)
    assert next(first) is answer
    assert list(first) == []
    assert next(second) is prompt
    assert next(second) is answer
    assert list(second) == []
    assert result.status is Status.SUCCEEDED
    assert result.events == [(Status.RUNNING, None), (Status.UPDATED, None), (Status.SUCCEEDED, None)]


def test_subagent_terminal_drains_its_turns_before_main_ends(monkeypatch):
    result = AgentResult()
    result._publish(Status.RUNNING)
    child = AgentContext()
    answer = Answer("child reply")
    waiting, read = Event(), Queue()
    wait = result._condition.wait

    def observed_wait(timeout=None):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(result._condition, "wait", observed_wait)
    reader = Thread(target=lambda: read.put(list(result.getTurnsIter("child"))), daemon=True)
    reader.start()
    assert waiting.wait(2)
    with result._condition:
        result.subagent_ctxs["child"] = child
        result._publish(Status.RUNNING, "child")
        child.turns.append(answer)
        result._publish(Status.UPDATED, "child")
        result._publish(Status.SUCCEEDED, "child")
    [turn] = read.get(timeout=2)
    reader.join(2)
    assert turn is answer
    assert result.status is Status.RUNNING
    assert result.turns == []
    assert next(result.getTurnsIter("child")) is answer
    result._publish(Status.CANCELLED)
    assert list(result.getTurnsIter("missing")) == []


def test_event_iterators_replay_and_wait_past_main_terminal(monkeypatch):
    result = AgentResult()
    first, second = result.getEventIter(), result.getEventIter()
    result._publish(Status.RUNNING)
    result._publish(Status.FAILED)
    history = [(Status.RUNNING, None), (Status.FAILED, None)]
    assert next(first) == history[0]
    assert list(islice(second, 2)) == history
    assert next(first) == history[1]

    waiting, read = Event(), Queue()
    wait = result._condition.wait

    def observed_wait(timeout=None):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(result._condition, "wait", observed_wait)
    reader = Thread(target=lambda: read.put(next(first, None)), daemon=True)
    reader.start()
    assert waiting.wait(2)
    with result._condition:
        result.events.append((Status.UPDATED, "source"))
        result._condition.notify_all()
    assert read.get(timeout=2) == next(second) == (Status.UPDATED, "source")
    reader.join(2)
    assert result.events[:2] == history


def test_cli_readers_wait_for_registration_and_partial_start(monkeypatch):
    result = AgentResult()
    result._clits_names = {"report", "skipped"}
    with pytest.raises(KeyError):
        result.getClitsIter("unknown")

    waits, read = Queue(), Queue()
    wait = result._condition.wait

    def observed_wait(timeout=None):
        waits.put(None)
        return wait(timeout)

    monkeypatch.setattr(result._condition, "wait", observed_wait)
    readers = [Thread(target=lambda name=name: read.put((name, list(result.getClitsIter(name)))),
                      daemon=True) for name in ("report", "skipped")]
    for reader in readers:
        reader.start()
        waits.get(timeout=2)

    tool = CliToolResult("report")
    answer = {"done": True}
    with tool._condition:
        tool.answers.extend((None, answer))
        tool.status = Status.FAILED
    with result._condition:
        result.clits[tool.name] = tool
        result._condition.notify_all()
    name, answers = read.get(timeout=2)
    assert name == "report"
    assert len(answers) == 2 and answers[0] is None and answers[1] is answer
    assert list(result.getClitsIter("report")) == [None, answer]
    result._publish(Status.FAILED)
    assert read.get(timeout=2) == ("skipped", [])
    for reader in readers:
        reader.join(2)
