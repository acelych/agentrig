"""Unit tests for the product-neutral Harness lifecycle."""

from threading import Event, Thread

import pytest

from agentrig.exec.execution import Execution
from agentrig.harness.base import Harness, HarnessState
from agentrig.harness.serializer import HarnessContext, HarnessSerializer
from agentrig.utils.config import AgentConfig, EnvConfig, HarnessConfig, ProviderConfig
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import AgentContext, Answer
from agentrig.utils.result import AgentResult
from agentrig.utils.misc import Status

pytestmark = pytest.mark.unit


class ProductContext(HarnessContext):
    def __init__(self, workspace):
        self.workspace = workspace
        self.added = []


class ProductSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext(workspace)

    def deserialize(self, target, source):
        target.turns.extend(source.added)
        return None, source.added or None

    def tokenUsage(self, context, unit):
        assert isinstance(context, ProductContext)
        assert unit == "tokens"
        return None


class ProductHarness(Harness):
    def __init__(self, cfg, action):
        super().__init__(cfg, ProductSerializer())
        self.action = action

    def _run(self, execution, actx, hctx, result, on_turn=None):
        try:
            status = self.action(execution, hctx, result)
        finally:
            _, turns = self.serializer.deserialize(actx, hctx)
            if on_turn is not None:
                for turn in turns or ():
                    on_turn(turn)
        return status


@pytest.fixture
def setup(tmp_path):
    home = tmp_path / "home"
    env = EnvConfig(tmp_path, home=home, home_contexts=home / "contexts",
                    home_cache=home / "cache")
    builder = AgentConfigBuilder().harness.name("test").env.workspace(tmp_path)
    cfg = AgentConfig(harness=HarnessConfig("test"), provider=ProviderConfig(), env=env, builder=builder)
    return cfg, Execution(cfg), AgentContext()


@pytest.mark.parametrize("status", [
    Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.TIMEOUT, Status.UNSUPPORTED, Status.REJECTED,
])
def test_shared_result_and_deserialize_all_terminal_states(setup, status):
    cfg, execution, context = setup
    answer = Answer("partial")
    shared = AgentResult()

    def action(execution, product, result):
        assert result is shared
        assert product.workspace == cfg.env.workspace
        product.added.append(answer)
        return status
    harness = ProductHarness(cfg, action)
    turns = []
    assert harness.run(execution, context, shared, on_turn=turns.append) is status
    assert shared.status is Status.PENDING and shared.events == []
    emitted, = turns
    assert emitted is answer is context.turns[0]
    assert harness.state is HarnessState.READY


@pytest.mark.parametrize("error,status,propagates", [
    (ValueError("boom"), Status.FAILED, False),
    (KeyboardInterrupt(), Status.CANCELLED, False),
    (SystemExit("stop"), None, True),
])
def test_exception_preserves_new_turns(setup, error, status, propagates):
    cfg, execution, context = setup
    def action(execution, product, result):
        product.added.append(Answer("before error"))
        raise error
    harness = ProductHarness(cfg, action)
    result = AgentResult()
    turns = []
    if propagates:
        with pytest.raises(SystemExit):
            harness.run(execution, context, result, on_turn=turns.append)
    else:
        assert harness.run(execution, context, result, on_turn=turns.append) is status
    assert result.status is Status.PENDING and result.events == []
    emitted, = turns
    assert emitted is context.turns[0] and emitted.content == "before error"
    assert harness.state is HarnessState.READY


@pytest.mark.parametrize("invalid", [
    Status.PENDING, Status.RUNNING, Status.UPDATED, Status.FAILED_CLEANUP, 0, AgentResult(),
])
def test_invalid_terminal_status_is_failure(setup, invalid):
    cfg, execution, context = setup

    def action(execution, product, result):
        return invalid

    assert ProductHarness(cfg, action).run(execution, context, AgentResult()) is Status.FAILED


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


def test_unsupported_projection_and_token_usage(setup):
    cfg, execution, context = setup
    harness = ProductHarness(cfg, lambda *args: pytest.fail("must not execute"))
    assert harness.tokenUsage(context, "tokens") is None
    class UnsupportedSerializer(ProductSerializer):
        def serialize(self, context, workspace):
            raise NotImplementedError("cannot represent turn")
    harness.serializer = UnsupportedSerializer()
    assert harness.run(execution, context, AgentResult()) is Status.UNSUPPORTED
    assert harness.tokenUsage(context, "tokens") is None
    with pytest.raises(TypeError, match="unit"):
        harness.tokenUsage(context, None)


def test_concurrent_operations_and_close(setup):
    cfg, execution, context = setup
    started, release = Event(), Event()
    def action(execution, product, result):
        started.set()
        assert release.wait(5)
        return Status.SUCCEEDED
    harness = ProductHarness(cfg, action)
    thread = Thread(target=harness.run, args=(execution, context, AgentResult()))
    thread.start()
    try:
        assert started.wait(5)
        assert harness.state is HarnessState.RUNNING
        with pytest.raises(RuntimeError):
            harness.run(execution, context, AgentResult())
        with pytest.raises(RuntimeError):
            harness.tokenUsage(context, "tokens")
        with pytest.raises(RuntimeError):
            harness.close()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    harness.close()
    harness.close()
    assert harness.state is HarnessState.CLOSED
    with pytest.raises(RuntimeError):
        harness.run(execution, context, AgentResult())
