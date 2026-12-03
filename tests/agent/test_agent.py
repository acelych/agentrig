"""Agent lifecycle against a product-family test double."""
from pathlib import Path
import asyncio
from contextlib import aclosing, closing
from threading import Event, Thread, get_ident

import pytest

from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Prompt, EnvConfigBuilder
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
        context.turns.append(Answer(self.cfg.env.runtime_env_vals().get("TEST_VALUE", "")))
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
    assert result.status == "succeeded"
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns)
    assert context.turns[0].files == [Path("relative.txt")]
    assert context.turns[1].content == "first"
    agent.cancel()
    second = agent.run(context, "again")
    assert second.status == "succeeded"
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
    assert results[0].status == "cancelled"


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
def test_pre_execution_serialize_failure_does_not_mutate_context(agent, monkeypatch):
    context = AgentContext()
    existing = Prompt("old")
    context.turns.append(existing)

    def unsupported(ctx, workspace):
        raise NotImplementedError("cannot represent")

    monkeypatch.setattr(agent._harness.serializer, "serialize", unsupported)
    result = agent.run(context, "new prompt")
    assert result.status == "unsupported"
    assert result.added_turn_ids == ()
    assert context.turns == [existing]

    def missing_file(ctx, workspace):
        raise ValueError("Missing file: typo.py")

    monkeypatch.setattr(agent._harness.serializer, "serialize", missing_file)
    failed = agent.run(context, ("fix", ["typo.py"]))
    assert failed.status == "failed"
    assert "typo.py" in failed.error
    assert failed.added_turn_ids == ()
    assert context.turns == [existing]

    # Once serialize succeeds and _run starts, a mid-run failure with 0 turns still records the prompt.
    monkeypatch.undo()
    def fail_in_run(execution, product, result, on_turn=None):
        raise RuntimeError("network down")
    monkeypatch.setattr(agent._harness, "_run", fail_in_run)
    mid_run_fail = agent.run(context, "after validate")
    assert mid_run_fail.status == "failed"
    assert [turn.content for turn in context.turns] == ["old", "after validate"]
    assert mid_run_fail.added_turn_ids == (context.turns[-1].id,)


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
    with pytest.raises(RuntimeError, match="execution"):
        Agent(builder)
    assert created[0][1].state.value == "closed"
    assert closed == [created[0][0]]
    assert not created[0][0].env.owns_workspace


@pytest.mark.integration
def test_agent_close_delegates_to_public_config_close_and_retries(agent, monkeypatch):
    from agentrig.utils.config import AgentConfig

    cfg = agent.cfg
    workspace = cfg.env.runtime_workspace
    original = AgentConfig.close
    calls = []
    def close(config):
        calls.append(config)
        if len(calls) == 1:
            raise OSError("config release failed")
        original(config)
    monkeypatch.setattr(AgentConfig, "close", close)
    with pytest.raises(OSError, match="config release failed"):
        agent.close()
    assert workspace.is_dir()
    with pytest.raises(RuntimeError, match="closed"):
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
    assert result.status == "failed"
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns[1:])


@pytest.mark.unit
def test_public_exports():
    import agentrig as public
    import agentrig.utils as utils
    assert all(hasattr(public, name) for name in public.__all__)
    assert {"Harness", "HarnessFactory", "Execution", "ModelConfig"}.isdisjoint(public.__all__)
    assert {"ModelConfig", "ModelEntry", "ProviderEntry", "ResourceRef", "BodyManager", "Entry"}.isdisjoint(utils.__all__)
    assert {"Agent", "AgentContext", "AgentResult", "AgentConfigBuilder"} <= set(public.__all__)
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
    assert agent.run(context, "again").status == "cancelled"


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
        assert result.status == "cancelled"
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
        assert (await agent.arun(context, "again")).status == "cancelled"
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
    assert result.status == "failed"
    assert "duplicate" in result.error
    assert [turn.content for turn in context.turns] == ["prompt", "once"]
    assert result.added_turn_ids == tuple(turn.id for turn in context.turns)


@pytest.mark.integration
def test_worker_base_exception_propagates_after_turns_and_unlock(agent, monkeypatch):
    context = AgentContext()
    def run(execution, context, result, on_turn=None):
        on_turn(Answer("partial"))
        raise SystemExit("stop")
    monkeypatch.setattr(agent._harness, "run", run)
    with pytest.raises(SystemExit, match="stop"):
        agent.run(context, "prompt")
    assert [turn.content for turn in context.turns] == ["prompt", "partial"]
    monkeypatch.undo()
    assert agent.run(context, "again").status == "succeeded"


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
    assert agent.run(AgentContext(), "again").status == "succeeded"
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
        assert items[-1].status == "succeeded"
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
        assert result.status == "succeeded"
        assert joined.is_set()
        assert caller not in joinThreads
        assert (await agent.arun(AgentContext(), "again")).status == "succeeded"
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
        with pytest.raises(SystemExit, match="stop"):
            await agent.arun(context, "prompt")
        assert joined.is_set()
        assert caller not in joinThreads
        assert [turn.content for turn in context.turns] == ["prompt", "partial"]
        monkeypatch.setattr(agent._harness, "run", original)
        assert (await agent.arun(context, "again")).status == "succeeded"

    asyncio.run(exercise())
