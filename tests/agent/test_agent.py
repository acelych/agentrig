"""Agent lifecycle against a product-family test double."""
from pathlib import Path
import asyncio
from contextlib import aclosing, closing
from threading import Event, Thread, get_ident

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, Compaction, EnvConfigBuilder,
    ModelSpec, Prompt, ProviderSpec, Status,
)
import agentrig.agent as agent_module
from agentrig.harness import Harness, HarnessFactory, HarnessContext, HarnessSerializer
import agentrig.harness as products

class ProductContext(HarnessContext):
    def __init__(self):
        self.turns = []


class Serializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext()

    def deserialize(self, source):
        turns, source.turns = source.turns, []
        return turns

    def tokenUsage(self, context, unit):
        return 7


class Product(Harness):
    result = None
    gate = None
    started = None
    fail_close = False

    def _run(self, execution, context, result, on_turn=None):
        Product.result = result
        if Product.gate:
            Product.started.set()
            Product.gate.wait(5)
        context.turns.append(Answer(self.cfg.env.getEnv().get("TEST_VALUE", "")))
        for turn in self.serializer.deserialize(context):
            if on_turn is not None:
                on_turn(turn)
        result.markSucceeded()

    def close(self):
        if Product.fail_close:
            Product.fail_close = False
            raise RuntimeError("close failed")
        super().close()


class Factory(HarnessFactory):
    name = "test-product"

    @classmethod
    def validate(cls, builder):
        pass

    @classmethod
    def default(cls, builder):
        pass

    @classmethod
    def createHarness(cls, config):
        return Product(config, Serializer())


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "cache")
    builder = AgentConfigBuilder()
    builder.harness.name(Factory.name)
    instance = Agent(builder)
    yield instance
    instance.close()


@pytest.mark.integration
def test_run_shared_result_and_resident_execution(agent):
    context = AgentContext()
    agent.cfg.env.setEnv("TEST_VALUE", "first")
    result = agent.run(context, ("hello", ["relative.txt"]))
    assert result is Product.result
    assert result.status is Status.SUCCEEDED
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns)
    assert context.turns[0].files == [Path("relative.txt")]
    assert context.turns[1].content == "first"
    agent.cancel()
    second = agent.run(context, "again")
    assert second.status is Status.SUCCEEDED
    assert second.added_turn_ids == tuple(turn.id for turn in context.turns[2:])
    assert agent.tokenUsage(context) == 7


@pytest.mark.integration
def test_cancel_during_run_start_is_not_cleared(agent, monkeypatch):
    resetStarted, allowReset, cancelDone = Event(), Event(), Event()
    cancelled = {"value": True}

    def reset():
        resetStarted.set()
        assert allowReset.wait(3)
        cancelled["value"] = False

    def cancel():
        cancelled["value"] = True

    def run(execution, context, result, on_turn=None):
        assert cancelDone.wait(3)
        if cancelled["value"]:
            result.markCancelled()
        else:
            result.markSucceeded()

    monkeypatch.setattr(agent.exe, "resetCancellation", reset)
    monkeypatch.setattr(agent.exe, "cancel", cancel)
    monkeypatch.setattr(agent._harness, "run", run)
    results = []
    runThread = Thread(target=lambda: results.append(agent.run(AgentContext(), "go")))
    runThread.start()
    assert resetStarted.wait(3)
    cancelThread = Thread(target=lambda: (agent.cancel(), cancelDone.set()))
    cancelThread.start()
    assert not cancelDone.wait(0.1)
    allowReset.set()
    cancelThread.join(3)
    runThread.join(3)
    assert not cancelThread.is_alive() and not runThread.is_alive()
    assert results[0].status is Status.CANCELLED


@pytest.mark.integration
def test_input_validation_precedes_append(agent):
    context = AgentContext()
    existing = Prompt("old")
    context.turns.append(existing)
    with pytest.raises(ValueError):
        agent.run(context, existing)
    with pytest.raises(ValueError):
        agent.run(context, object())
    assert context.turns == [existing]


@pytest.mark.integration
def test_context_persistence_is_independent_of_agent_lifecycle(tmp_path, agent):
    ctx_dir = tmp_path / "contexts"
    context = AgentContext(turns=[Prompt("saved")])
    context.save(ctx_dir)
    assert AgentContext.listContexts(ctx_dir) == [context.id]
    saved = (ctx_dir / (context.id + ".json")).read_bytes()
    agent.close()
    assert (ctx_dir / (context.id + ".json")).read_bytes() == saved
    assert AgentContext.load(context.id, ctx_dir).toJson() == context.toJson()


@pytest.mark.integration
def test_native_run_rejects_compaction_without_replaying_history(tmp_path, monkeypatch):
    api_format = ApiFormat.OPENAI_COMPATIBLE
    model = ModelSpec("test", api_format, "mock-model")
    provider = ProviderSpec("test", api_format, "https://example.test/v1", "test-key")
    builder = AgentConfigBuilder().harness.name("native").env.workspace(tmp_path)
    builder.provider.providers([provider]).provider.model(model)
    prompt = Prompt("start", ["no-longer-present.txt"])
    context = AgentContext(turns=[prompt, Compaction("summary", prompt.id)])
    before = context.toJson()

    def unexpected_execution(*args, **kwargs):
        pytest.fail("unsupported history reached execution")

    with Agent(builder) as native:
        monkeypatch.setattr(native.exe, "execute", unexpected_execution)
        result = native.run(context, "continue")

    assert result.status is Status.UNSUPPORTED
    assert result.added_turn_ids == ()
    assert context.toJson() == before


@pytest.mark.integration
def test_pre_execution_serialize_failure_does_not_mutate_context(agent, monkeypatch):
    context = AgentContext()
    existing = Prompt("old")
    context.turns.append(existing)

    def unsupported(ctx, workspace):
        raise NotImplementedError("cannot represent")

    monkeypatch.setattr(agent._harness.serializer, "serialize", unsupported)
    result = agent.run(context, "new prompt")
    assert result.status is Status.UNSUPPORTED
    assert result.added_turn_ids == ()
    assert context.turns == [existing]

    def missing_file(ctx, workspace):
        raise ValueError("Missing file: typo.py")

    monkeypatch.setattr(agent._harness.serializer, "serialize", missing_file)
    failed = agent.run(context, ("fix", ["typo.py"]))
    assert failed.status is Status.FAILED and failed.error
    assert failed.added_turn_ids == ()
    assert context.turns == [existing]

    # A run that produces no turn leaves both the failed request and error out of reusable history.
    monkeypatch.undo()
    def fail_in_run(execution, product, result, on_turn=None):
        raise RuntimeError("network down")
    monkeypatch.setattr(agent._harness, "_run", fail_in_run)
    mid_run_fail = agent.run(context, "after validate")
    assert mid_run_fail.status is Status.FAILED
    assert context.turns == [existing]
    assert mid_run_fail.added_turn_ids == ()


@pytest.mark.integration
@pytest.mark.parametrize("case", ["type", "content", "history_id", "prompt_id"])
def test_invalid_harness_output_does_not_record_prompt(agent, monkeypatch, case):
    context = AgentContext(turns=[Prompt("old")])
    prompt = Prompt("new")

    def run(execution, product, result, on_turn=None):
        result.markRunning()
        if case == "type":
            item = object()
        elif case == "content":
            item = Answer("invalid")
            item.content = object()
        elif case == "history_id":
            item = Answer("duplicate", id=context.turns[0].id)
        else:
            item = Answer("collision", id=prompt.id)
        on_turn(item)
        return result.markSucceeded()

    monkeypatch.setattr(agent._harness, "run", run)
    result = agent.run(context, prompt)

    assert result.status is Status.FAILED
    assert result.added_turn_ids == ()
    assert [turn.content for turn in context.turns] == ["old"]


@pytest.mark.integration
def test_close_retry_and_overlap(agent):
    Product.gate, Product.started = Event(), Event()
    thread = Thread(target=agent.run, args=(AgentContext(), "wait"))
    thread.start()
    assert Product.started.wait(3)
    with pytest.raises(RuntimeError):
        agent.close()
    Product.gate.set()
    thread.join(3)
    Product.gate = None
    Product.fail_close = True
    with pytest.raises(RuntimeError):
        agent.close()
    with pytest.raises(RuntimeError):
        agent.run(AgentContext(), "no")
    agent.close()


@pytest.mark.integration
def test_construction_failure_releases_resources(tmp_path, monkeypatch):
    import agentrig.agent as module
    from agentrig.utils.config import AgentConfig
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    builder = AgentConfigBuilder().harness.name(Factory.name)
    created = []
    closed = []
    original_close = AgentConfig.close
    def close(cfg):
        closed.append(cfg)
        original_close(cfg)
    monkeypatch.setattr(AgentConfig, "close", close)
    original = Factory.createHarness
    def create(cfg):
        created.append((cfg, original(cfg)))
        return created[-1][1]
    monkeypatch.setattr(Factory, "createHarness", create)
    monkeypatch.setattr(module, "Execution", lambda cfg: (_ for _ in ()).throw(RuntimeError("execution")))
    with pytest.raises(RuntimeError):
        Agent(builder)
    assert created[0][1].state.value == "closed"
    assert closed == [created[0][0]]
    assert not created[0][0].env.owns_workspace


@pytest.mark.integration
def test_construction_cleanup_failure_preserves_dependency_order(tmp_path, monkeypatch):
    import agentrig.agent as module
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    builder = AgentConfigBuilder().harness.name(Factory.name)
    created = []
    partial = []
    original = Factory.createHarness
    original_close = Agent.close

    def create(cfg):
        harness = original(cfg)
        created.append((cfg, harness))
        return harness

    monkeypatch.setattr(Factory, "createHarness", create)
    def close(instance):
        partial.append(instance)
        return original_close(instance)
    monkeypatch.setattr(Agent, "close", close)
    monkeypatch.setattr(module, "Execution", lambda cfg: (_ for _ in ()).throw(RuntimeError("execution")))
    Product.fail_close = True
    with pytest.raises(RuntimeError, match="close failed") as failure:
        Agent(builder)
    assert isinstance(failure.value.__cause__, RuntimeError)
    assert str(failure.value.__cause__) == "execution"
    assert created[0][1].state.value == "ready"
    assert created[0][0].env.owns_workspace
    assert partial[0]._closing and not partial[0]._closed
    partial[0].close()
    assert created[0][1].state.value == "closed"
    assert not created[0][0].env.owns_workspace


@pytest.mark.integration
def test_agent_close_delegates_to_public_config_close_and_retries(agent, monkeypatch):
    from agentrig.utils.config import AgentConfig

    cfg = agent.cfg
    workspace = cfg.env.workspace
    original = AgentConfig.close
    calls = []
    def close(config):
        calls.append(config)
        if len(calls) == 1:
            raise OSError("config release failed")
        original(config)
    monkeypatch.setattr(AgentConfig, "close", close)
    with pytest.raises(OSError):
        agent.close()
    assert workspace.is_dir()
    with pytest.raises(RuntimeError):
        agent.run(AgentContext(), "no")
    agent.close()
    agent.close()
    assert calls == [cfg, cfg]
    assert not workspace.exists()


@pytest.mark.integration
def test_runtime_exception_retains_ordered_turns(agent, monkeypatch):
    context = AgentContext()
    old = Prompt("old")
    context.turns.append(old)
    def fail(execution, context, result, on_turn=None):
        on_turn(Answer("partial"))
        raise RuntimeError("failed")
    monkeypatch.setattr(agent._harness, "run", fail)
    result = agent.run(context, "new")
    assert result.status is Status.FAILED
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns[1:])


@pytest.mark.unit
def test_public_exports():
    import agentrig as public
    import agentrig.utils as utils
    assert all(hasattr(public, name) for name in public.__all__)
    assert {"Harness", "HarnessFactory", "Execution", "ModelConfig"}.isdisjoint(public.__all__)
    assert {"ModelConfig", "ModelEntry", "ProviderEntry", "ResourceRef", "BodyManager", "Entry"}.isdisjoint(utils.__all__)
    assert {"Agent", "AgentContext", "AgentResult", "AgentConfigBuilder", "Status"} <= set(public.__all__)
    assert {"HarnessFactory", "NativeHarnessFactory", "OpenCodeHarnessFactory"} <= set(products.__all__)


@pytest.mark.integration
def test_stream_yields_live_and_close_cancels_and_drains(agent, monkeypatch):
    started, stopped, finished = Event(), Event(), Event()
    caller = get_ident()
    threads = []
    class Turns(list):
        def append(self, turn):
            threads.append(get_ident())
            super().append(turn)
    context = AgentContext()
    context.turns = Turns()
    def run(execution, context, result, on_turn=None):
        on_turn(Answer("live"))
        started.set()
        assert stopped.wait(3)
        on_turn(Answer("drained"))
        result.markCancelled()
        finished.set()
    monkeypatch.setattr(agent._harness, "run", run)
    monkeypatch.setattr(agent.exe, "cancel", stopped.set)
    stream = agent.stream(context, "prompt")
    with closing(stream) as retained:
        for item in retained:
            assert item.content == "live"
            break
        assert started.wait(3)
        assert not stopped.is_set()
    assert stopped.is_set() and finished.is_set()
    assert [turn.content for turn in context.turns] == ["prompt", "live", "drained"]
    assert set(threads) == {caller}
    assert list(stream) == []
    assert agent.run(context, "again").status is Status.CANCELLED


@pytest.mark.integration
def test_async_cancel_waits_for_worker_and_preserves_turns(agent, monkeypatch):
    stopped, finished = Event(), Event()
    def run(execution, context, result, on_turn=None):
        on_turn(Answer("live"))
        assert stopped.wait(3)
        on_turn(Answer("after cancel"))
        result.markCancelled()
        finished.set()
    monkeypatch.setattr(agent._harness, "run", run)
    monkeypatch.setattr(agent.exe, "cancel", stopped.set)
    async def exercise():
        context = AgentContext()
        stream = agent.astream(context, "prompt")
        async with aclosing(stream) as retained:
            async for item in retained:
                assert item.content == "live"
                break
            assert not stopped.is_set()
        assert stopped.is_set() and finished.is_set()
        assert [turn.content for turn in context.turns] == ["prompt", "live", "after cancel"]
        assert [item async for item in stream] == []
        result = await agent.arun(AgentContext(), "again")
        assert result.status is Status.CANCELLED
    asyncio.run(exercise())


@pytest.mark.integration
def test_context_manager_and_removed_aliases(agent):
    assert not hasattr(agent, "execution") and not hasattr(agent, "newContext")
    assert agent.exe is not None
    with agent as entered:
        assert entered is agent
    with pytest.raises(RuntimeError):
        agent.__enter__()


@pytest.mark.integration
def test_cancelled_arun_waits_for_worker_on_event_loop(agent, monkeypatch):
    started, cancelled, finished = Event(), Event(), Event()
    def run(execution, context, result, on_turn=None):
        started.set()
        assert cancelled.wait(3)
        on_turn(Answer("partial"))
        finished.set()
        result.markCancelled()
    monkeypatch.setattr(agent._harness, "run", run)
    monkeypatch.setattr(agent.exe, "cancel", cancelled.set)
    async def exercise():
        context = AgentContext()
        task = asyncio.create_task(agent.arun(context, "prompt"))
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert [turn.content for turn in context.turns] == ["prompt", "partial"]
        assert (await agent.arun(context, "again")).status is Status.CANCELLED
    asyncio.run(exercise())


@pytest.mark.integration
def test_duplicate_emission_fails_without_corrupting_context(agent, monkeypatch):
    context = AgentContext()
    def run(execution, context, result, on_turn=None):
        answer = Answer("once")
        on_turn(answer)
        on_turn(answer)
        result.markSucceeded()
    monkeypatch.setattr(agent._harness, "run", run)
    result = agent.run(context, "prompt")
    assert result.status is Status.FAILED and result.error
    assert [turn.content for turn in context.turns] == ["prompt", "once"]
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns)


@pytest.mark.integration
def test_compaction_emission_with_missing_reference_fails_without_delivery(agent, monkeypatch):
    earlier = Prompt("earlier")
    context = AgentContext(turns=[earlier])

    def run(self, execution, product, result, on_turn=None):
        on_turn(Compaction("summary", "missing"))
        result.markSucceeded()

    monkeypatch.setattr(Product, "_run", run)
    result, = agent.stream(context, "prompt")
    assert result.status is Status.FAILED
    assert result.added_turn_ids == ()
    assert context.turns == [earlier]


@pytest.mark.integration
@pytest.mark.parametrize("include_answer", [False, True], ids=["current-prompt", "earlier-answer"])
def test_compaction_emission_can_reference_a_turn_from_the_current_run(agent, monkeypatch, include_answer):
    context = AgentContext()
    prompt = Prompt("prompt")
    earlier = [Answer("answer")] if include_answer else []
    target = earlier[0] if earlier else prompt
    summary = Compaction("summary", target.id)

    def run(self, execution, product, result, on_turn=None):
        for turn in [*earlier, summary]:
            on_turn(turn)
        result.markSucceeded()

    monkeypatch.setattr(Product, "_run", run)
    *delivered, result = agent.stream(context, prompt)
    assert delivered == [*earlier, summary]
    assert context.turns == [prompt, *delivered]
    context.validate()
    assert result.status is Status.SUCCEEDED
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns)


@pytest.mark.integration
def test_worker_base_exception_propagates_after_turns_and_unlock(agent, monkeypatch):
    context = AgentContext()
    def run(execution, context, result, on_turn=None):
        on_turn(Answer("partial"))
        raise SystemExit("stop")
    monkeypatch.setattr(agent._harness, "run", run)
    with pytest.raises(SystemExit):
        agent.run(context, "prompt")
    assert [turn.content for turn in context.turns] == ["prompt", "partial"]
    monkeypatch.undo()
    assert agent.run(context, "again").status is Status.SUCCEEDED


@pytest.mark.integration
def test_result_tracks_only_retained_run_turns(agent, monkeypatch):
    context = AgentContext()
    def run(execution, context, result, on_turn=None):
        on_turn(Answer("generated"))
        result.markSucceeded()
    monkeypatch.setattr(agent._harness, "run", run)
    stream = agent.stream(context, "prompt")
    generated = next(stream)
    context.turns.remove(generated)
    unrelated = Answer("caller")
    context.turns.append(unrelated)
    result = next(stream)
    assert result.added_turn_ids == (context.turns[0].id,)
    assert agent.run(AgentContext(), "again").status is Status.SUCCEEDED
    context.save(agent.cfg.env.home_contexts)
    stream.close()


@pytest.mark.integration
def test_repeated_async_cancellation_keeps_event_loop_available(agent, monkeypatch):
    started, cancelled, release, finished = Event(), Event(), Event(), Event()

    def run(execution, context, result, on_turn=None):
        started.set()
        assert cancelled.wait(3)
        assert release.wait(3)
        on_turn(Answer("cleanup"))
        finished.set()
        result.markCancelled()

    monkeypatch.setattr(agent._harness, "run", run)
    monkeypatch.setattr(agent.exe, "cancel", cancelled.set)

    async def exercise():
        context = AgentContext()
        task = asyncio.create_task(agent.arun(context, "prompt"))
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        while not cancelled.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.03)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert [turn.content for turn in context.turns] == ["prompt", "cleanup"]

    asyncio.run(exercise())


@pytest.mark.integration
def test_stream_waits_on_blocking_queue(agent, monkeypatch):
    import agentrig.agent as module

    original = module.Queue
    calls = []

    class ObservedQueue(original):
        def get(self, block=True, timeout=None):
            calls.append((block, timeout))
            return super().get(block, timeout)

        def get_nowait(self):
            pytest.fail("natural stream must not poll the queue")

    monkeypatch.setattr(module, "Queue", ObservedQueue)
    result = list(agent.stream(AgentContext(), "prompt"))[-1]
    assert result is Product.result
    assert calls and all(block and timeout is None for block, timeout in calls)


@pytest.mark.integration
def test_astream_delivers_on_loop_thread_without_sleep(agent, monkeypatch):
    caller = get_ident()
    workerThreads, appendThreads, deliveries = [], [], []

    class Turns(list):
        def append(self, turn):
            appendThreads.append(get_ident())
            super().append(turn)

    def run(execution, context, result, on_turn=None):
        workerThreads.append(get_ident())
        on_turn(Answer("event"))
        result.markSucceeded()

    monkeypatch.setattr(agent._harness, "run", run)

    async def exercise():
        loop = asyncio.get_running_loop()
        original = loop.call_soon_threadsafe

        def deliver(*args, **kwargs):
            deliveries.append(get_ident())
            return original(*args, **kwargs)

        async def no_sleep(*args, **kwargs):
            pytest.fail("astream must not poll with sleep")

        monkeypatch.setattr(loop, "call_soon_threadsafe", deliver)
        monkeypatch.setattr(asyncio, "sleep", no_sleep)
        context = AgentContext()
        context.turns = Turns()
        items = [item async for item in agent.astream(context, "prompt")]
        assert items[0].content == "event"
        assert items[-1].status is Status.SUCCEEDED
        assert items[-1].added_turn_ids == tuple(turn.id for turn in context.turns)
        assert set(appendThreads) == {caller}
        assert workerThreads and workerThreads[0] != caller
        assert deliveries[:2] == [workerThreads[0], workerThreads[0]]
        assert caller not in deliveries

    asyncio.run(exercise())


@pytest.mark.integration
def test_astream_terminal_joins_worker_and_releases_operation(agent, monkeypatch):
    joined = Event()
    joinThreads = []
    caller = get_ident()

    class ObservedThread(Thread):
        def join(self, timeout=None):
            joinThreads.append(get_ident())
            super().join(timeout)
            joined.set()

    monkeypatch.setattr(agent_module, "Thread", ObservedThread)

    async def exercise():
        context = AgentContext()
        stream = agent.astream(context, "prompt")
        assert (await anext(stream)).content == ""
        result = await anext(stream)
        assert result.status is Status.SUCCEEDED
        assert joined.is_set()
        assert caller not in joinThreads
        assert (await agent.arun(AgentContext(), "again")).status is Status.SUCCEEDED
        context.save(agent.cfg.env.home_contexts)
        await stream.aclose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_astream_base_exception_joins_worker_before_unlock(agent, monkeypatch):
    joined = Event()
    caller = get_ident()
    joinThreads = []
    original = agent._harness.run

    class ObservedThread(Thread):
        def join(self, timeout=None):
            joinThreads.append(get_ident())
            super().join(timeout)
            joined.set()

    def fail(execution, context, result, on_turn=None):
        on_turn(Answer("partial"))
        raise SystemExit("stop")

    monkeypatch.setattr(agent_module, "Thread", ObservedThread)
    monkeypatch.setattr(agent._harness, "run", fail)

    async def exercise():
        context = AgentContext()
        with pytest.raises(SystemExit):
            await agent.arun(context, "prompt")
        assert joined.is_set()
        assert caller not in joinThreads
        assert [turn.content for turn in context.turns] == ["prompt", "partial"]
        monkeypatch.setattr(agent._harness, "run", original)
        assert (await agent.arun(context, "again")).status is Status.SUCCEEDED

    asyncio.run(exercise())


@pytest.fixture
def agent_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "cache")
    builder = AgentConfigBuilder()
    builder.harness.name(Factory.name)
    first = Agent(builder)
    second = Agent(builder)
    try:
        yield first, second
    finally:
        first.close()
        second.close()


@pytest.mark.unit
def test_concurrent_agents_cannot_share_context_across_execution_modes(agent_pair, monkeypatch):
    agent_a, agent_b = agent_pair
    context = AgentContext()
    started, release = Event(), Event()

    def blocked_run(execution, candidate, result, on_turn=None):
        started.set()
        assert release.wait(3)
        on_turn(Answer("from-a"))
        result.markSucceeded()

    monkeypatch.setattr(agent_a._harness, "run", blocked_run)

    # 1. Sync run holds context.lock; second agent fails immediately across all entry points.
    results = []
    worker = Thread(target=lambda: results.append(agent_a.run(context, "run-a")))
    worker.start()
    assert started.wait(3)
    try:
        with pytest.raises(RuntimeError):
            agent_b.run(context, "run-b")
        with pytest.raises(RuntimeError):
            next(agent_b.stream(context, "stream-b"))
        with pytest.raises(RuntimeError):
            asyncio.run(agent_b.arun(context, "arun-b"))
        with pytest.raises(RuntimeError):
            asyncio.run(anext(agent_b.astream(context, "astream-b")))
        with pytest.raises(RuntimeError):
            context.fork()
        # Rejected acquisition must not leak agent_b's run lock.
        assert agent_b.run(AgentContext(), "independent").status is Status.SUCCEEDED
    finally:
        release.set()
        worker.join(3)
    assert results[0].status is Status.SUCCEEDED
    assert agent_b.run(context, "after-run").status is Status.SUCCEEDED

    # 2. Sync stream holds context.lock until AgentResult is yielded.
    def live_run(execution, candidate, result, on_turn=None):
        on_turn(Answer("step"))
        result.markSucceeded()

    monkeypatch.setattr(agent_a._harness, "run", live_run)
    stream = agent_a.stream(context, "stream-a")
    assert next(stream).content == "step"
    with pytest.raises(RuntimeError):
        agent_b.run(context, "during-stream")
    final = next(stream)
    assert final.status is Status.SUCCEEDED
    stream.close()
    assert agent_b.run(context, "after-stream").status is Status.SUCCEEDED

    # 3. Async arun & astream hold context.lock; concurrent second agent fails immediately.
    started.clear()
    release.clear()
    monkeypatch.setattr(agent_a._harness, "run", blocked_run)

    async def exercise_async():
        task = asyncio.create_task(agent_a.arun(context, "arun-a"))
        while not started.is_set():
            await asyncio.sleep(0.001)
        try:
            with pytest.raises(RuntimeError):
                await agent_b.arun(context, "arun-b")
            with pytest.raises(RuntimeError):
                await anext(agent_b.astream(context, "astream-b"))
        finally:
            release.set()
        assert (await task).status is Status.SUCCEEDED
        assert (await agent_b.arun(context, "after-arun")).status is Status.SUCCEEDED

        monkeypatch.setattr(agent_a._harness, "run", live_run)
        astream = agent_a.astream(context, "astream-a")
        assert (await anext(astream)).content == "step"
        with pytest.raises(RuntimeError):
            await anext(agent_b.astream(context, "during-astream"))
        assert (await anext(astream)).status is Status.SUCCEEDED
        await astream.aclose()
        assert (await agent_b.arun(context, "after-astream")).status is Status.SUCCEEDED

    asyncio.run(exercise_async())


@pytest.mark.unit
def test_external_context_lock_blocks_agent_without_leaking_agent_lock(agent_pair):
    agent_a, _ = agent_pair
    context = AgentContext()

    with context.lock:
        with pytest.raises(RuntimeError):
            agent_a.run(context, "blocked-run")
        with pytest.raises(RuntimeError):
            next(agent_a.stream(context, "blocked-stream"))
        with pytest.raises(RuntimeError):
            asyncio.run(agent_a.arun(context, "blocked-arun"))
        with pytest.raises(RuntimeError):
            asyncio.run(anext(agent_a.astream(context, "blocked-astream")))
        assert agent_a.run(AgentContext(), "other-context").status is Status.SUCCEEDED

    assert agent_a.run(context, "unblocked").status is Status.SUCCEEDED


@pytest.mark.unit
def test_context_lock_released_after_all_exit_paths(agent_pair, monkeypatch):
    agent_a, agent_b = agent_pair
    original_run = agent_a._harness.run
    original_serialize = agent_a._harness.serializer.serialize
    context = AgentContext()

    def assert_context_usable(label):
        forked = context.fork()
        assert forked.id != context.id
        assert agent_b.run(context, f"handoff-{label}").status is Status.SUCCEEDED

    # 1. Normal completion.
    assert agent_a.run(context, "normal").status is Status.SUCCEEDED
    assert_context_usable("normal")

    # 2. Pre-run validation failure (duplicate prompt.id and invalid turns).
    existing_prompt = context.turns[0]
    with pytest.raises(ValueError):
        agent_a.run(context, existing_prompt)
    assert_context_usable("dup-prompt")

    context.turns.append("invalid-turn")
    with pytest.raises(ValueError):
        agent_a.run(context, "bad-context")
    context.turns.pop()
    assert_context_usable("bad-context")

    # 3. Pre-execution serialize failure (UNSUPPORTED).
    def unsupported(ctx, workspace):
        raise NotImplementedError("unsupported")

    monkeypatch.setattr(agent_a._harness.serializer, "serialize", unsupported)
    assert agent_a.run(context, "unsupported").status is Status.UNSUPPORTED
    monkeypatch.setattr(agent_a._harness.serializer, "serialize", original_serialize)
    assert_context_usable("unsupported")

    # 4. Runtime Exception (FAILED) and BaseException (SystemExit).
    def fail_runtime(execution, candidate, result, on_turn=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(agent_a._harness, "run", fail_runtime)
    assert agent_a.run(context, "runtime-error").status is Status.FAILED
    assert_context_usable("runtime-error")

    def fail_fatal(execution, candidate, result, on_turn=None):
        raise SystemExit("fatal")

    monkeypatch.setattr(agent_a._harness, "run", fail_fatal)
    with pytest.raises(SystemExit):
        agent_a.run(context, "fatal-error")
    assert_context_usable("fatal-error")

    # 5. Mid-run cancellation via agent.cancel().
    started, cancelled = Event(), Event()

    def cancellable_run(execution, candidate, result, on_turn=None):
        started.set()
        assert cancelled.wait(3)
        result.markCancelled()

    monkeypatch.setattr(agent_a._harness, "run", cancellable_run)
    monkeypatch.setattr(agent_a.exe, "cancel", cancelled.set)
    results = []
    worker = Thread(target=lambda: results.append(agent_a.run(context, "cancel-me")))
    worker.start()
    assert started.wait(3)
    agent_a.cancel()
    worker.join(3)
    assert results[0].status is Status.CANCELLED
    assert_context_usable("cancelled")

    # 6. Early close of sync stream via closing().
    cancelled.clear()

    def stream_until_cancel(execution, candidate, result, on_turn=None):
        on_turn(Answer("live"))
        assert cancelled.wait(3)
        result.markCancelled()

    monkeypatch.setattr(agent_a._harness, "run", stream_until_cancel)
    with closing(agent_a.stream(context, "early-close")) as stream:
        for item in stream:
            assert item.content == "live"
            break
    assert_context_usable("early-stream-close")

    # 7. Early close of async stream (aclosing) and Task.cancel() on arun.
    async def exercise_async_exits():
        cancelled.clear()
        async with aclosing(agent_a.astream(context, "early-aclose")) as astream:
            async for item in astream:
                assert item.content == "live"
                break
        forked = context.fork()
        assert forked.id != context.id
        assert (await agent_b.arun(context, "after-aclose")).status is Status.SUCCEEDED

        started.clear()
        cancelled.clear()
        monkeypatch.setattr(agent_a._harness, "run", cancellable_run)
        task = asyncio.create_task(agent_a.arun(context, "cancel-task"))
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        forked2 = context.fork()
        assert forked2.id != context.id
        assert (await agent_b.arun(context, "after-task-cancel")).status is Status.SUCCEEDED

    asyncio.run(exercise_async_exits())
    monkeypatch.setattr(agent_a._harness, "run", original_run)
