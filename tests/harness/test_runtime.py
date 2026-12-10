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
from agentrig.utils.status import Status

pytestmark = pytest.mark.unit


class ProductContext(HarnessContext):
    def __init__(self, workspace):
        self.workspace = workspace
        self.added = []


class ProductSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext(workspace)

    def deserialize(self, source):
        turns, source.added = source.added, []
        return turns

    def tokenUsage(self, context, unit):
        assert isinstance(context, ProductContext)
        assert unit == "tokens"
        return None


class ProductHarness(Harness):
    def __init__(self, cfg, action):
        super().__init__(cfg, ProductSerializer())
        self.action = action

    def _run(self, execution, context, result, on_turn=None):
        try:
            self.action(execution, context, result)
        finally:
            try:
                for turn in self.serializer.deserialize(context):
                    if on_turn is not None:
                        on_turn(turn)
            except NotImplementedError as error:
                if result.status not in (Status.FAILED, Status.CANCELLED):
                    result.markFailed(str(error) or type(error).__name__)
        return result


@pytest.fixture
def setup(tmp_path):
    home = tmp_path / "home"
    env = EnvConfig(tmp_path, home=home, home_contexts=home / "contexts",
                    home_cache=home / "cache")
    builder = AgentConfigBuilder().harness.name("test").env.workspace(tmp_path)
    cfg = AgentConfig(harness=HarnessConfig("test"), provider=ProviderConfig(), env=env, builder=builder)
    return cfg, Execution(cfg), AgentContext()


@pytest.mark.parametrize("status", [Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.UNSUPPORTED])
def test_shared_result_and_deserialize_all_terminal_states(setup, status):
    cfg, execution, context = setup
    def action(execution, product, result):
        assert product.workspace == cfg.env.workspace
        product.added.append(Answer("partial"))
        result.appendText("output")
        if status is Status.FAILED:
            result.markFailed("failure")
        elif status is Status.UNSUPPORTED:
            result.markUnsupported("unsupported")
        else:
            getattr(result, "mark" + status.name.capitalize())()
    harness = ProductHarness(cfg, action)
    result = AgentResult()
    turns = []
    assert harness.run(execution, context, result, on_turn=turns.append) is result
    assert result.status == status and result.text == "output"
    assert turns[0].content == "partial" and context.turns == []
    assert harness.state is HarnessState.READY


@pytest.mark.parametrize("error,status,propagates", [
    (ValueError("boom"), Status.FAILED, False),
    (KeyboardInterrupt(), Status.CANCELLED, False),
    (SystemExit("stop"), Status.FAILED, True),
])
def test_exception_restores_new_turns(setup, error, status, propagates):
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
        harness.run(execution, context, result, on_turn=turns.append)
    assert result.status == status
    assert turns[0].content == "before error" and context.turns == []
    assert harness.state is HarnessState.READY


def test_missing_terminal_status_is_failure(setup):
    cfg, execution, context = setup
    result = ProductHarness(cfg, lambda *args: None).run(execution, context, AgentResult())
    assert result.status is Status.FAILED and result.error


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
    result = harness.run(execution, context, AgentResult())
    assert result.status is Status.UNSUPPORTED and result.error


@pytest.mark.parametrize("initial,expected", [(Status.SUCCEEDED, Status.FAILED), (Status.FAILED, Status.FAILED), (Status.CANCELLED, Status.CANCELLED)])
def test_uninterpretable_product_output_never_becomes_unsupported(setup, initial, expected):
    cfg, execution, context = setup
    class UnreadableSerializer(ProductSerializer):
        def deserialize(self, source):
            raise NotImplementedError("unrecognized product output")
    def action(execution, product, result):
        if initial is Status.FAILED:
            result.markFailed("original failure")
        else:
            getattr(result, "mark" + initial.name.capitalize())()
    harness = ProductHarness(cfg, action)
    harness.serializer = UnreadableSerializer()
    result = harness.run(execution, context, AgentResult())
    assert result.status == expected
    if initial is Status.FAILED:
        assert result.error == "original failure"
    if initial is Status.SUCCEEDED:
        assert result.error


def test_concurrent_operations_and_close(setup):
    cfg, execution, context = setup
    started, release = Event(), Event()
    def action(execution, product, result):
        started.set()
        assert release.wait(5)
        result.markSucceeded()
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
