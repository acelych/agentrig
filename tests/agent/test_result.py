"""Public status values and event-reader behavior at a round boundary."""

from contextlib import closing
from itertools import islice
from queue import Queue
from threading import Event, Thread

import pytest

from agentrig import AgentResult, Status

pytestmark = pytest.mark.unit


def test_cleanup_failure_has_a_distinct_code_in_the_failure_segment():
    assert Status(101) is Status.FAILED_CLEANUP
    assert Status.FAILED_CLEANUP is not Status.FAILED
    assert Status.FAILED_CLEANUP.base() is Status.FAILED
    assert Status.FAILED.base() is Status.FAILED
    assert Status.CANCELLED.base() is Status.CANCELLED
    assert Status.SUCCEEDED.base() is Status.SUCCEEDED


def test_event_readers_replay_and_remain_open_at_main_terminal():
    result = AgentResult()
    assert result.status is Status.PENDING
    result._publish(Status.RUNNING)
    result._publish(Status.FAILED)
    history = [(Status.RUNNING, None), (Status.FAILED, None)]
    assert result.status is Status.FAILED

    caught_up, observed = Event(), Queue()

    def observe():
        with closing(result.getEventIter()) as reader:
            observed.put(list(islice(reader, 2)))
            caught_up.set()
            observed.put(next(reader, None))

    observer = Thread(target=observe, daemon=True)
    observer.start()
    try:
        assert caught_up.wait(3)
        observer.join(0.1)
        assert observer.is_alive()
    finally:
        # Release the caught-up reader through the existing producer seam.
        result._publish(Status.UPDATED, "child")
        observer.join(3)
    assert not observer.is_alive()
    assert observed.get_nowait() == history
    assert observed.get_nowait() == (Status.UPDATED, "child")

    def replay():
        with closing(result.getEventIter()) as reader:
            observed.put(list(islice(reader, 3)))

    reader = Thread(target=replay, daemon=True)
    reader.start()
    reader.join(3)
    assert not reader.is_alive()
    assert observed.get_nowait() == [*history, (Status.UPDATED, "child")]
