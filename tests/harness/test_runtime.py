"""Unit tests for the product-neutral Harness lifecycle."""

from threading import Event, Thread

import pytest

from agentrig import AgentEvent
from agentrig.exec.execution import Execution
from agentrig.harness.base import Harness, HarnessState
from agentrig.harness.serializer import HarnessContext, HarnessSerializer
from agentrig.utils.config import AgentConfig, EnvConfig, HarnessConfig, ProviderConfig
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import (
    AgentContext, Answer, PersistContext, Prompt, Reasoning, ReasoningState, SubagentToolCall,
)
from agentrig.utils.misc import Status
from agentrig.utils.result import AgentResult

pytestmark = pytest.mark.unit


class ProductContext(HarnessContext):
    def __init__(self, *records, error=None, workspace=None):
        self.turns = list(records)
        self.error = error
        self.workspace = workspace


class ProductSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext(workspace=workspace)

    def deserialize(self, target, source):
        turns = source.turns
        persist = None
        if turns and isinstance(turns[0], PersistContext):
            persist, *turns = turns
            target.persist.merge(persist)
        target.turns.extend(turns)
        if source.error is not None:
            raise source.error
        return persist, turns or None


class ProductHarness(Harness):
    def __init__(self, cfg, action):
        super().__init__(cfg, ProductSerializer())
        self.action = action

    def run(self, execution, hctx, emit):
        return self.action(execution, hctx, emit)


@pytest.fixture
def setup(tmp_path):
    home = tmp_path / "home"
    env = EnvConfig(tmp_path, home=home, home_contexts=home / "contexts",
                    home_cache=home / "cache")
    builder = AgentConfigBuilder().env.workspace(tmp_path)
    cfg = AgentConfig(harness=HarnessConfig(builder.harness.name()), provider=ProviderConfig(), env=env, builder=builder)
    return cfg, Execution(cfg), AgentContext()


@pytest.mark.parametrize("reported,expected", [
    (Status.SUCCEEDED, Status.FAILED), (Status.UNSUPPORTED, Status.UNSUPPORTED),
])
def test_main_translation_failure_delivers_written_prefix(setup, reported, expected):
    cfg, execution, context = setup
    prompt = Prompt("current input")
    reasoning = Reasoning(ReasoningState.FULL, "partial")
    answer = Answer("written before failure")
    history = [Prompt("historical input"), Answer("historical output")]
    context.turns.extend([*history, prompt])
    result = AgentResult()
    error = NotImplementedError("translation stopped")
    observed = []

    def action(execution, product, emit):
        emit(ProductContext())
        before_output = tuple(result.events)
        with pytest.raises(NotImplementedError) as caught:
            emit(ProductContext(reasoning, answer, error=error))
        observed.append((product.workspace, caught.value, before_output, tuple(result.events)))
        return reported

    assert ProductHarness(cfg, action)(execution, context, result) == expected
    assert result.status == Status.PENDING
    expected_turns = [prompt, reasoning, answer]
    expected_events = [AgentEvent(Status.UPDATED, turn) for turn in expected_turns]
    [(workspace, raised, before_output, during_failure)] = observed
    assert workspace == cfg.env.workspace and raised is error
    assert before_output == ()
    assert during_failure == tuple(expected_events)
    assert tuple(result.events) == during_failure
    assert all(event.turn is turn for event, turn in zip(result.events, expected_turns, strict=True))
    assert all(written is original for written, original in zip(
        context.turns, [*history, *expected_turns], strict=True,
    ))


@pytest.mark.parametrize("delivery", ["streamed-child", "merged-child", "second-receipt-first"])
def test_same_child_reports_each_parent_call_once(setup, delivery):
    cfg, execution, context = setup
    result = AgentResult()
    first = SubagentToolCall("first", Status.FAILED, "worker", "review", "try", session_id="child")
    duplicate = SubagentToolCall("first", Status.FAILED, "worker", "review", "try", session_id="child")
    second = SubagentToolCall("second", Status.SUCCEEDED, "worker", "review", "retry", session_id="child")
    reasoning = Reasoning(ReasoningState.FULL, "working")
    initial, retry = Answer("first attempt"), Answer("second attempt")
    observed = []

    def action(execution, product, emit):
        emit(ProductContext(PersistContext(system="child system")), session_id="child")
        observed.append((result.subagent_ctxs.copy(), tuple(result.events)))
        if delivery == "merged-child":
            emit(ProductContext(first, duplicate, second))
            observed.append(result.subagent_ctxs.copy())
            emit(ProductContext(reasoning, initial, retry), session_id="child")
        else:
            emit(ProductContext(reasoning), session_id="child")
            observed.append(result.subagent_ctxs.copy())
            emit(ProductContext(initial), session_id="child")
            emit(ProductContext(first))
            if delivery == "streamed-child":
                emit(ProductContext(retry), session_id="child")
                emit(ProductContext(duplicate, second))
            else:
                emit(ProductContext(duplicate, second))
                emit(ProductContext(retry), session_id="child")
        return Status.SUCCEEDED

    assert ProductHarness(cfg, action)(execution, context, result) == Status.SUCCEEDED
    before_records, initial_children = observed
    assert before_records == ({}, ())
    child = result.subagent_ctxs["child"]
    assert child.persist.system == "child system"
    started = AgentEvent(Status.RUNNING, session_id="child")
    failed = AgentEvent(Status.FAILED, session_id="child")
    succeeded = AgentEvent(Status.SUCCEEDED, session_id="child")
    thinking, attempted, retried = (AgentEvent(Status.UPDATED, turn, "child")
                                    for turn in (reasoning, initial, retry))
    received, repeated, recovered = (AgentEvent(Status.UPDATED, turn)
                                    for turn in (first, duplicate, second))
    if delivery == "merged-child":
        assert initial_children == {}
        assert result.events == [received, repeated, recovered, started, thinking, attempted, retried,
                                 failed, started, succeeded]
    else:
        assert initial_children["child"] is child
        prefix = [started, thinking, attempted, received, failed]
        if delivery == "streamed-child":
            assert result.events == [*prefix, started, retried, repeated, recovered, succeeded]
        else:
            assert result.events == [*prefix, repeated, recovered, started, retried, succeeded]
    assert all(delivered is written is original for delivered, written, original in zip(
        result.getTurns("child"), child.turns, (reasoning, initial, retry), strict=True,
    ))
    assert context.turns == [first, duplicate, second]


def test_child_translation_failure_keeps_prefix_and_parent_receipt_status(setup):
    cfg, execution, context = setup
    prompt = Prompt("parent input")
    context.turns.append(prompt)
    result = AgentResult()
    error = EOFError("child translation stopped")
    answer = Answer("prefix")
    nested = SubagentToolCall("call", Status.TIMEOUT, "worker", "review", "delegate", session_id="nested")
    parent = SubagentToolCall("call", Status.SUCCEEDED, "worker", "review", "delegate", session_id="child")
    nested_answer = Answer("nested output")
    observed = []

    def action(execution, product, emit):
        emit(ProductContext(nested_answer), session_id="nested")
        with pytest.raises(EOFError) as caught:
            emit(ProductContext(answer, nested, error=error), session_id="child")
        observed.append((caught.value, result.subagent_ctxs.get("child"), tuple(result.events)))
        emit(ProductContext(parent))
        return Status.SUCCEEDED

    assert ProductHarness(cfg, action)(execution, context, result) == Status.SUCCEEDED
    [(raised, child, during_failure)] = observed
    assert raised is error and child is result.subagent_ctxs["child"]
    assert during_failure == (
        AgentEvent(Status.RUNNING, session_id="nested"), AgentEvent(Status.UPDATED, nested_answer, "nested"),
        AgentEvent(Status.RUNNING, session_id="child"), AgentEvent(Status.UPDATED, answer, "child"),
        AgentEvent(Status.UPDATED, nested, "child"), AgentEvent(Status.TIMEOUT, session_id="nested"),
    )
    assert result.events == [
        *during_failure,
        AgentEvent(Status.UPDATED, prompt), AgentEvent(Status.UPDATED, parent),
        AgentEvent(Status.SUCCEEDED, session_id="child"),
    ]
    first, second = result.getTurns("child")
    written_first, written_second = child.turns
    assert first is written_first is answer and second is written_second is nested
    assert context.turns == [prompt, parent]


@pytest.mark.parametrize("error,status", [
    (ValueError("boom"), Status.FAILED),
    (KeyboardInterrupt(), Status.CANCELLED_INTERRUPT),
    (SystemExit("stop"), None),
])
def test_product_exception_preserves_delivered_turns_and_releases_facility(setup, error, status):
    cfg, execution, context = setup
    answer = Answer("before error")

    def action(execution, product, emit):
        emit(ProductContext(answer))
        raise error

    harness = ProductHarness(cfg, action)
    result = AgentResult()
    if status is None:
        with pytest.raises(SystemExit) as caught:
            harness(execution, context, result)
        assert caught.value is error
    else:
        assert harness(execution, context, result) == status
    event, = result.events
    written, = context.turns
    assert event.status == Status.UPDATED and event.turn is written is answer
    assert harness.state is HarnessState.READY


def test_product_exception_flushes_interleaved_child_receipts_in_arrival_order(setup):
    cfg, execution, context = setup
    result = AgentResult()
    observed = []
    pending = (
        SubagentToolCall("retry", Status.FAILED, "worker", "review", "retry", session_id="child"),
        SubagentToolCall("retry-other", Status.SUCCEEDED, "worker", "review", "retry", session_id="other"),
        SubagentToolCall("last", Status.TIMEOUT, "worker", "review", "try again", session_id="child"),
    )

    def action(execution, product, emit):
        for child_id in ("child", "other"):
            emit(ProductContext(Answer("initial output")), session_id=child_id)
            emit(ProductContext(SubagentToolCall(
                child_id, Status.SUCCEEDED, "worker", "review", "try", session_id=child_id,
            )))
        start = len(result.events)
        emit(ProductContext(*pending))
        observed.append((start, len(result.events)))
        raise ValueError("stopped before subsequent child records")

    assert ProductHarness(cfg, action)(execution, context, result) == Status.FAILED
    [(start, before_exit)] = observed
    assert result.events[start:before_exit] == [AgentEvent(Status.UPDATED, receipt) for receipt in pending]
    assert result.events[before_exit:] == [
        AgentEvent(Status.RUNNING, session_id="child"), AgentEvent(Status.FAILED, session_id="child"),
        AgentEvent(Status.RUNNING, session_id="other"), AgentEvent(Status.SUCCEEDED, session_id="other"),
        AgentEvent(Status.RUNNING, session_id="child"), AgentEvent(Status.TIMEOUT, session_id="child"),
    ]


@pytest.mark.parametrize("invalid", [Status.RUNNING, Status.FAILED_CLEANUP, 0])
def test_invalid_main_outcome_fails_without_a_main_terminal_event(setup, invalid):
    cfg, execution, context = setup
    result = AgentResult()
    assert ProductHarness(cfg, lambda *_: invalid)(execution, context, result) == Status.FAILED
    assert result.status == Status.PENDING and result.events == []


def test_emit_rejects_invalid_calls_before_write_and_does_not_invent_children(setup):
    cfg, execution, context = setup
    result = AgentResult()
    missing_id = SubagentToolCall("unknown", Status.FAILED, "worker", "review", "try")
    no_history = SubagentToolCall("missing", Status.SUCCEEDED, "worker", "review", "try", session_id="missing")
    open_turn = Answer("open child")

    def action(execution, product, emit):
        emit(ProductContext(missing_id, no_history))
        emit(ProductContext(PersistContext(system="never published")), session_id="missing")
        with pytest.raises(EOFError):
            emit(ProductContext(error=EOFError()), session_id="missing")
        for invalid_id in ("", 0):
            with pytest.raises(ValueError):
                emit(ProductContext(Answer("unaccepted")), session_id=invalid_id)
        for invalid_fragment in (None, object()):
            with pytest.raises(TypeError):
                emit(invalid_fragment, session_id="missing")
        emit(ProductContext(open_turn), session_id="open")
        return Status.REJECTED

    assert ProductHarness(cfg, action)(execution, context, result) == Status.REJECTED
    assert context.turns == [missing_id, no_history]
    assert set(result.subagent_ctxs) == {"open"}
    assert result.events == [
        AgentEvent(Status.UPDATED, missing_id), AgentEvent(Status.UPDATED, no_history),
        AgentEvent(Status.RUNNING, session_id="open"), AgentEvent(Status.UPDATED, open_turn, "open"),
    ]


def test_callback_and_translation_failure_are_local_to_each_run_without_replaying_history(setup):
    cfg, execution, context = setup
    historical = SubagentToolCall("old", Status.SUCCEEDED, "worker", "review", "try", session_id="child")
    context.turns.extend((Prompt("historical input"), historical, Answer("historical output")))
    callbacks = []
    answer = Answer("current output")
    child_answer = Answer("new child output")

    def action(execution, product, emit):
        if not callbacks:
            with pytest.raises(EOFError):
                emit(ProductContext(error=EOFError()))
            callbacks.append(emit)
        else:
            with pytest.raises(RuntimeError):
                callbacks[0](ProductContext(answer))
            emit(ProductContext(answer))
            emit(ProductContext(child_answer), session_id="child")
        return Status.SUCCEEDED

    harness = ProductHarness(cfg, action)
    first, second = AgentResult(), AgentResult()
    assert harness(execution, context, first) == Status.FAILED
    with pytest.raises(RuntimeError):
        callbacks[0](ProductContext(answer))
    assert harness(execution, context, second) == Status.SUCCEEDED
    assert first.events == []
    assert second.events == [
        AgentEvent(Status.UPDATED, answer), AgentEvent(Status.RUNNING, session_id="child"),
        AgentEvent(Status.UPDATED, child_answer, "child"),
    ]
    assert second.events[0].turn is context.turns[-1] is answer
    assert len(context.turns) == 4


def test_execution_exposes_cancellation_signal(setup):
    _, execution, _ = setup
    assert not execution.cancellationRequested()
    assert not execution.waitForCancellation(0)
    execution.cancel()
    assert execution.cancellationRequested()
    assert execution.waitForCancellation(0)
    execution.resetCancellation()
    assert not execution.cancellationRequested()
    with pytest.raises(ValueError):
        execution.waitForCancellation(-1)


def test_unsupported_projection(setup):
    cfg, execution, context = setup
    harness = ProductHarness(cfg, lambda *args: pytest.fail("must not execute"))

    class UnsupportedSerializer(ProductSerializer):
        def serialize(self, context, workspace):
            raise NotImplementedError("cannot represent turn")

    harness.serializer = UnsupportedSerializer()
    result = AgentResult()
    assert harness(execution, context, result) == Status.UNSUPPORTED
    assert result.token_usage is None


@pytest.mark.parametrize("reported,expected", [(42, 42), (0, 0), (None, None), (-1, None), (True, None)])
def test_harness_records_product_token_usage(setup, reported, expected):
    cfg, execution, context = setup

    def action(execution, product, emit):
        product.token_usage = reported
        return Status.SUCCEEDED

    harness = ProductHarness(cfg, action)
    result = AgentResult()
    assert harness(execution, context, result) == Status.SUCCEEDED
    assert result.token_usage == expected


def test_harness_records_token_usage_even_when_run_cancels(setup):
    cfg, execution, context = setup

    def action(execution, product, emit):
        product.token_usage = 123
        return Status.CANCELLED

    harness = ProductHarness(cfg, action)
    result = AgentResult()
    assert harness(execution, context, result) == Status.CANCELLED
    assert result.token_usage == 123


def test_concurrent_operations_and_close(setup):
    cfg, execution, context = setup
    started, release = Event(), Event()
    outcomes = []

    def action(execution, product, emit):
        started.set()
        return Status.SUCCEEDED if release.wait(5) else Status.TIMEOUT

    harness = ProductHarness(cfg, action)

    def run():
        outcomes.append(harness(execution, context, AgentResult()))

    thread = Thread(target=run)
    thread.start()
    try:
        assert started.wait(5)
        assert harness.state is HarnessState.RUNNING
        with pytest.raises(RuntimeError):
            harness(execution, context, AgentResult())
        with pytest.raises(RuntimeError):
            harness.close()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert outcomes == [Status.SUCCEEDED]
    harness.close()
    harness.close()
    assert harness.state is HarnessState.CLOSED
    with pytest.raises(RuntimeError):
        harness(execution, context, AgentResult())
