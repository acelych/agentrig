"""Background launch, cancellation, and process cleanup."""

import os
from queue import Queue
import signal
import sys
from threading import Event, Thread, Timer

import pytest

from agentrig import Agent, AgentConfigBuilder, AgentContext, AgentResult, Answer, Prompt, Status
import agentrig.agent as agent_module
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products


pytestmark = pytest.mark.integration


class ProcessContext(HarnessContext):
    def __init__(self, prompt=None, *, turns=()):
        self.prompt = prompt
        self.turns = list(turns)


class ProcessSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProcessContext(context.turns[-1].content)

    def deserialize(self, target, source):
        target.turns.extend(source.turns)
        return None, source.turns or None

    def tokenUsage(self, context, unit):
        return None


class ProcessHarness(Harness):
    def __init__(self, cfg, serializer):
        super().__init__(cfg, serializer)
        self.ready = Event()
        self.draining = Event()
        self.release = Event()
        self.pid = None
        self.outcome = None

    def run(self, execution, hctx, emit):
        def deliver(content):
            emit(ProcessContext(turns=[Answer(content)]))

        if hctx.prompt == "retry":
            self.outcome = execution.execute([sys.executable, "-c", "print(42)"], timeout=5)
            deliver(self.outcome.stdout.strip())
            return self.outcome.status

        script = ("import os, signal, time; "
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                  "print(os.getpid(), flush=True); "
                  "time.sleep(60)")

        def output(line):
            self.pid = int(line)
            deliver("ready")
            self.ready.set()

        self.outcome = execution.execute([sys.executable, "-u", "-c", script], timeout=10, on_stdout=output)
        self.draining.set()
        if not self.release.wait(5):
            return Status.TIMEOUT
        deliver("drained")
        return self.outcome.status


class ProcessFactory(HarnessFactory):
    name = "process-test"

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        pass

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False):
        pass

    @classmethod
    def getHarness(cls, config):
        return ProcessHarness(config, ProcessSerializer())


@pytest.fixture
def process_builder(monkeypatch):
    monkeypatch.setattr(products, "ProcessFactory", ProcessFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "ProcessFactory"])
    return AgentConfigBuilder().harness.name(ProcessFactory.name)


def test_cancellation_before_worker_runs_allows_retrying_same_prompt(process_builder, monkeypatch):
    prior, prompt = Prompt("old"), Prompt("retry")
    context = AgentContext(turns=[prior])
    with Agent(process_builder) as agent:
        class CancelBeforeStart(Thread):
            def start(self):
                agent.cancel()
                super().start()

        with monkeypatch.context() as fault:
            fault.setattr(agent_module, "Thread", CancelBeforeStart)
            result = agent.arun(context, prompt)
            result.join()
        assert context.turns == [prior]
        assert result.status is Status.CANCELLED
        terminal, = result.events
        assert terminal.status is Status.CANCELLED and terminal.turn is None and terminal.session_id is None
        retry = agent.run(context, prompt)
        assert retry.status is Status.SUCCEEDED
        assert context.turns[1] is prompt


@pytest.mark.parametrize("interrupted", [False, True], ids=["start-fails", "start-interrupted"])
def test_failed_thread_start_discards_temporary_prompt_and_releases_locks(process_builder, monkeypatch, interrupted):
    prior, prompt = Prompt("old"), Prompt("retry")
    context = AgentContext(turns=[prior])
    attempted = Queue()
    commands = Queue()

    class FailedStart(Thread):
        def start(self):
            attempted.put(self)
            if interrupted:
                super().start()
                raise KeyboardInterrupt
            raise RuntimeError

    def unexpected_execution(*args, **kwargs):
        commands.put(args)
        raise AssertionError("a rejected launch reached execution")

    with Agent(process_builder) as agent:
        with monkeypatch.context() as fault:
            fault.setattr(agent_module, "Thread", FailedStart)
            fault.setattr(agent.exe, "execute", unexpected_execution)
            if interrupted:
                with pytest.raises(KeyboardInterrupt):
                    agent.arun(context, prompt)
                worker = attempted.get_nowait()
                worker.join(5)
                assert not worker.is_alive()
            else:
                result = agent.arun(context, prompt)
                assert result.status is Status.FAILED
                terminal, = result.events
                assert terminal.status is Status.FAILED and terminal.turn is None and terminal.session_id is None
        assert context.turns == [prior]
        assert commands.empty()
        retry = agent.run(context, prompt)
        assert retry.status is Status.SUCCEEDED
        assert context.turns[1] is prompt


def test_execution_callback_cannot_deadlock_concurrent_agent_close(process_builder):
    agent = Agent(process_builder)
    execution, workspace = agent.exe, agent.cfg.env.workspace
    callback_entered, allow_callback_close = Event(), Event()
    callback_errors, close_errors, outcomes = [], [], []

    def on_output(_):
        callback_entered.set()
        if not allow_callback_close.wait(5):
            return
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
    outcome, = outcomes
    assert outcome.status is Status.CANCELLED


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_background_run_reaps_sigterm_resistant_process_before_terminal(process_builder, monkeypatch):
    harnesses = Queue()

    def create_harness(config):
        harness = ProcessHarness(config, ProcessSerializer())
        harnesses.put(harness)
        return harness

    monkeypatch.setattr(ProcessFactory, "getHarness", create_harness)
    context = AgentContext()
    with Agent(process_builder) as agent:
        harness = harnesses.get_nowait()
        result = agent.arun(context, "cancel")
        try:
            assert harness.ready.wait(5)
            os.kill(harness.pid, 0)
            assert result.status is Status.RUNNING
            agent.cancel()
            assert harness.draining.wait(5)
            assert harness.outcome.status is Status.CANCELLED
            assert harness.outcome.returncode == -signal.SIGKILL
            with pytest.raises(ProcessLookupError):
                os.kill(harness.pid, 0)
            assert result.status is Status.RUNNING
            with pytest.raises(RuntimeError):
                agent.close()
            with pytest.raises(RuntimeError):
                agent.run(AgentContext(), "overlap")
        finally:
            harness.release.set()
            if not harness.draining.is_set():
                agent.cancel()
            result.join()

        assert result.status is Status.CANCELLED
        assert [turn.content for turn in context.turns] == ["cancel", "ready", "drained"]

        retry = agent.run(context, "retry")
        assert retry.status is Status.SUCCEEDED
        assert context.turns[-1].content == "42"


@pytest.mark.parametrize("fault_at", ["before-cancel", "after-cancel", "during-cleanup-wait"])
def test_sync_wait_interrupt_cancels_round_and_waits_for_cleanup(process_builder, monkeypatch, fault_at):
    entered = Event()
    join = AgentResult.join
    interrupt = KeyboardInterrupt()
    waiting_on = []
    fault_delivered = False

    def product_run(self, execution, hctx, emit):
        entered.set()
        if not execution.waitForCancellation(timeout=5):
            return Status.TIMEOUT
        emit(ProcessContext(turns=[Answer("cleanup finished")]))
        return Status.CANCELLED

    def interrupt_wait(result):
        nonlocal fault_delivered
        if not waiting_on:
            assert entered.wait(3)
            waiting_on.append(result)
            raise interrupt
        if fault_at == "during-cleanup-wait" and not fault_delivered:
            fault_delivered = True
            raise KeyboardInterrupt
        return join(result)

    context, prompt = AgentContext(), Prompt("work")
    with Agent(process_builder) as agent:
        cancel = agent.exe.cancel

        def interrupt_cancel():
            nonlocal fault_delivered
            if fault_at != "during-cleanup-wait" and not fault_delivered:
                fault_delivered = True
                if fault_at == "before-cancel":
                    raise KeyboardInterrupt
                cancel()
                raise OSError
            cancel()

        with monkeypatch.context() as fault:
            fault.setattr(ProcessHarness, "run", product_run)
            fault.setattr(AgentResult, "join", interrupt_wait)
            fault.setattr(agent.exe, "cancel", interrupt_cancel)
            with pytest.raises(KeyboardInterrupt) as error:
                agent.run(context, prompt)
        [result] = waiting_on
        assert fault_delivered
        assert error.value is interrupt
        assert result.status is Status.CANCELLED
        assert context.turns[0] is prompt
        assert context.turns[-1].content == "cleanup finished"
        assert agent.run(context, "retry").status is Status.SUCCEEDED


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_interrupting_join_does_not_cancel_the_round(process_builder, monkeypatch):
    entered, release = Event(), Event()

    def product_run(self, execution, hctx, emit):
        entered.set()
        if not release.wait(5):
            return Status.TIMEOUT
        emit(ProcessContext(turns=[Answer("done")]))
        return Status.SUCCEEDED

    monkeypatch.setattr(ProcessHarness, "run", product_run)
    with Agent(process_builder) as agent:
        context = AgentContext()
        result = agent.arun(context, "work")
        sender = Timer(0.05, os.kill, args=(os.getpid(), signal.SIGINT))
        try:
            assert entered.wait(3)
            with pytest.raises(KeyboardInterrupt):
                sender.start()
                result.join()
            assert result.status is Status.RUNNING
        finally:
            sender.cancel()
            if sender.ident is not None:
                sender.join()
            release.set()
            result.join()
        assert result.status is Status.SUCCEEDED
        assert [turn.content for turn in context.turns] == ["work", "done"]


def test_sync_wait_interrupt_after_completion_does_not_cancel_following_round(process_builder, monkeypatch):
    next_entered, release_next = Event(), Event()
    following = []
    join = AgentResult.join

    def product_run(self, execution, hctx, emit):
        if hctx.prompt == "next":
            next_entered.set()
            if not release_next.wait(5):
                return Status.TIMEOUT
        emit(ProcessContext(turns=[Answer("done")]))
        return Status.SUCCEEDED

    monkeypatch.setattr(ProcessHarness, "run", product_run)
    with Agent(process_builder) as agent:
        context = AgentContext()

        def interrupt_after_handoff(result):
            if not following:
                assert join(result).status is Status.SUCCEEDED
                following.append(agent.arun(context, "next"))
                assert next_entered.wait(3)
                raise KeyboardInterrupt
            return join(result)

        try:
            with monkeypatch.context() as fault:
                fault.setattr(AgentResult, "join", interrupt_after_handoff)
                with pytest.raises(KeyboardInterrupt):
                    agent.run(context, "first")
        finally:
            release_next.set()
            for result in following:
                result.join()

        [result] = following
        assert result.status is Status.SUCCEEDED
        assert [turn.content for turn in context.turns] == ["first", "done", "next", "done"]
