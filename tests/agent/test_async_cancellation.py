"""Cancellation against a real subprocess that resists SIGTERM."""
import asyncio
from contextlib import aclosing
import os
import signal
import sys
from threading import Event, Thread, get_ident

import pytest

from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products

class ProcessContext(HarnessContext):
    pass


class ProcessSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProcessContext()

    def deserialize(self, source):
        return []

    def tokenUsage(self, context, unit):
        return None


class ProcessHarness(Harness):
    def __init__(self, cfg, serializer):
        super().__init__(cfg, serializer)
        self.ready = Event()
        self.pid = None
        self.outcome = None
        self.result = None
        self.duplicate = False
        self.quick = False

    def _run(self, execution, context, result, on_turn=None):
        self.result = result
        if self.quick:
            result.markSucceeded()
            return
        script = ("import os, signal, time; "
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                  "print('READY', os.getpid(), flush=True); "
                  "time.sleep(60)")

        def output(line):
            self.pid = int(line.split()[1])
            turn = Answer("ready")
            on_turn(turn)
            if self.duplicate:
                on_turn(turn)
            self.ready.set()

        self.outcome = execution.execute([sys.executable, "-u", "-c", script], on_stdout=output)
        on_turn(Answer("drained"))
        result.markCancelled()


class ProcessFactory(HarnessFactory):
    name = "process-test"

    @classmethod
    def validate(cls, builder):
        pass

    @classmethod
    def default(cls, builder):
        pass

    @classmethod
    def createHarness(cls, config):
        return ProcessHarness(config, ProcessSerializer())


class CooperativeHarness(Harness):
    def __init__(self, cfg, serializer):
        super().__init__(cfg, serializer)
        self.started = Event()
        self.delivered = Event()
        self.release = Event()

    def _run(self, execution, context, result, on_turn=None):
        self.started.set()
        execution.waitForCancellation()
        on_turn(Answer("during-cleanup"))
        self.delivered.set()
        self.release.wait(5)
        result.markCancelled()


class CooperativeFactory(ProcessFactory):
    name = "cooperative-test"

    @classmethod
    def createHarness(cls, config):
        return CooperativeHarness(config, ProcessSerializer())


class ImmediateDuplicateHarness(Harness):
    def _run(self, execution, context, result, on_turn=None):
        turn = Answer("duplicate")
        on_turn(turn)
        on_turn(turn)
        result.markSucceeded()


class ImmediateDuplicateFactory(ProcessFactory):
    name = "immediate-duplicate-test"

    @classmethod
    def createHarness(cls, config):
        return ImmediateDuplicateHarness(config, ProcessSerializer())


@pytest.mark.integration
def test_execution_callback_cannot_deadlock_concurrent_agent_close(monkeypatch):
    monkeypatch.setattr(products, "ProcessFactory", ProcessFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "ProcessFactory"])
    agent = Agent(AgentConfigBuilder().harness.name(ProcessFactory.name))
    execution, workspace = agent.exe, agent.cfg.env.workspace
    callback_entered, allow_callback_close = Event(), Event()
    callback_errors, close_errors, outcomes = [], [], []

    def on_output(_):
        callback_entered.set()
        assert allow_callback_close.wait(5)
        try:
            agent.close()
        except Exception as error:
            callback_errors.append(error)

    def execute():
        outcomes.append(execution.execute(
            [sys.executable, "-u", "-c", "import time; print(1); time.sleep(30)"],
            on_stdout=on_output,
        ))

    def close():
        try:
            agent.close()
        except Exception as error:
            close_errors.append(error)

    worker = Thread(target=execute, daemon=True)
    closer = Thread(target=close, daemon=True)
    worker.start()
    try:
        assert callback_entered.wait(5)
        closer.start()
        assert execution.waitForCancellation(timeout=5)
        assert closer.is_alive() and workspace.is_dir()
    finally:
        allow_callback_close.set()
        worker.join(5)
        if closer.ident is not None:
            closer.join(5)
        elif not worker.is_alive():
            agent.close()

    assert not worker.is_alive() and not closer.is_alive()
    assert len(callback_errors) == 1 and isinstance(callback_errors[0], RuntimeError)
    assert not close_errors and not workspace.exists()
    assert len(outcomes) == 1 and outcomes[0].status is Status.CANCELLED
    agent.close()


@pytest.mark.unit
def test_duplicate_turn_waits_for_cleanup_before_result(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "ImmediateDuplicateFactory", ImmediateDuplicateFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "ImmediateDuplicateFactory"])
    agent = Agent(AgentConfigBuilder().env.workspace(tmp_path).harness.name(ImmediateDuplicateFactory.name))
    started = Event()
    release = Event()
    original = agent.exe.cancel

    def delayedCancel():
        started.set()
        release.wait(5)
        original()

    monkeypatch.setattr(agent.exe, "cancel", delayedCancel)

    async def exercise():
        context = AgentContext()

        async def consume():
            result = None
            async for item in agent.astream(context, "prompt"):
                if hasattr(item, "status"):
                    result = item
            return result

        task = asyncio.create_task(consume())
        assert await asyncio.to_thread(started.wait, 5)
        assert not task.done()
        with pytest.raises(RuntimeError):
            agent.run(AgentContext(), "other")
        with pytest.raises(RuntimeError):
            agent.close()
        release.set()
        result = await asyncio.wait_for(task, 5)
        assert result.status is Status.FAILED and result.error

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        agent.close()


@pytest.mark.unit
def test_async_cancel_drains_turns_before_worker_join(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "CooperativeFactory", CooperativeFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "CooperativeFactory"])
    agent = Agent(AgentConfigBuilder().env.workspace(tmp_path).harness.name(CooperativeFactory.name))
    harness = agent._harness

    async def exercise():
        context = AgentContext()

        async def consume():
            async for _ in agent.astream(context, "prompt"):
                pass

        task = asyncio.create_task(consume())
        assert await asyncio.to_thread(harness.started.wait, 5)
        task.cancel()
        assert await asyncio.to_thread(harness.delivered.wait, 5)
        for _ in range(100):
            if [turn.content for turn in context.turns] == ["prompt", "during-cleanup"]:
                break
            await asyncio.sleep(0.01)
        assert [turn.content for turn in context.turns] == ["prompt", "during-cleanup"]
        assert not task.done()
        harness.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    try:
        asyncio.run(exercise())
    finally:
        harness.release.set()
        agent.close()


@pytest.mark.unit
def test_async_cleanup_releases_locks_when_turn_append_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "CooperativeFactory", CooperativeFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "CooperativeFactory"])
    agent = Agent(AgentConfigBuilder().env.workspace(tmp_path).harness.name(CooperativeFactory.name))
    harness = agent._harness

    async def exercise():
        context = AgentContext()

        class RejectAnswer(list):
            def append(self, item):
                if isinstance(item, Answer):
                    raise ValueError("append failed")
                super().append(item)

        context.turns = RejectAnswer()

        async def consume():
            async for _ in agent.astream(context, "prompt"):
                pass

        task = asyncio.create_task(consume())
        assert await asyncio.to_thread(harness.started.wait, 5)
        task.cancel()
        assert await asyncio.to_thread(harness.delivered.wait, 5)
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            agent.run(AgentContext(), "overlap")
        harness.release.set()
        with pytest.raises(ValueError):
            await asyncio.wait_for(task, 5)
        context.turns = []
        monkeypatch.setattr(harness, "_run", lambda execution, product, result, on_turn=None: result.markSucceeded())
        assert (await agent.arun(context, "again")).status is Status.SUCCEEDED

    try:
        asyncio.run(exercise())
    finally:
        harness.release.set()
        agent.close()


@pytest.mark.parametrize("scenario", ["arun", "astream", "close", "duplicate"])
@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_real_process_async_cleanup(tmp_path, monkeypatch, scenario):
    monkeypatch.setattr(products, "ProcessFactory", ProcessFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "ProcessFactory"])
    agent = Agent(AgentConfigBuilder().env.workspace(tmp_path).harness.name(ProcessFactory.name))
    harness = agent._harness
    harness.duplicate = scenario == "duplicate"

    async def exercise():
        context = AgentContext()
        loop = asyncio.get_running_loop()
        ticks = [loop.time()]
        append_threads = []

        class Turns(list):
            def append(self, item):
                append_threads.append(get_ident())
                super().append(item)

        context.turns = Turns()

        async def heartbeat():
            while True:
                await asyncio.sleep(0.05)
                ticks.append(loop.time())

        async def consume():
            if scenario == "arun":
                return await agent.arun(context, "prompt")
            async with aclosing(agent.astream(context, "prompt")) as stream:
                async for item in stream:
                    if scenario == "close":
                        break
                    if scenario == "duplicate" and hasattr(item, "status"):
                        return item

        pulse = asyncio.create_task(heartbeat())
        task = asyncio.create_task(consume())
        try:
            assert await asyncio.to_thread(harness.ready.wait, 5)
            if scenario in {"arun", "astream"}:
                # Let the loop consume the emitted turn before cancelling.
                while len(context.turns) < 2:
                    await asyncio.sleep(0.01)
                task.cancel()
                await asyncio.sleep(0.1)
                task.cancel()
            if scenario in {"arun", "astream"}:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            else:
                result = await asyncio.wait_for(task, 5)
                if scenario == "duplicate":
                    assert result.status is Status.FAILED and result.error
            ticks.append(loop.time())
            assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.3
            assert harness.outcome.returncode == -signal.SIGKILL
            with pytest.raises(ProcessLookupError):
                os.kill(harness.pid, 0)
            assert [turn.content for turn in context.turns] == ["prompt", "ready", "drained"]
            assert harness.result.added_turn_ids == tuple(turn.id for turn in context.turns)
            assert set(append_threads) == {get_ident()}
            harness.quick = True
            assert (await agent.arun(context, "again")).status is Status.SUCCEEDED
        finally:
            if harness.pid is not None:
                try:
                    os.killpg(harness.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, 5)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
            pulse.cancel()
            try:
                await pulse
            except asyncio.CancelledError:
                pass

    try:
        asyncio.run(exercise())
    finally:
        agent.close()
