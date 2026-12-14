"""Background launch, cancellation, and process cleanup."""

from contextlib import closing
import os
from queue import Queue
import signal
import sys
from threading import Event, Thread

import pytest

from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Prompt, Status
import agentrig.agent as agent_module
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products


pytestmark = pytest.mark.integration


class ProcessContext(HarnessContext):
    def __init__(self, prompt):
        self.prompt = prompt


class ProcessSerializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProcessContext(context.turns[-1].content)

    def deserialize(self, target, source):
        return None, None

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

    def _run(self, execution, actx, hctx, result, on_turn=None):
        def deliver(content):
            turn = Answer(content)
            actx.turns.append(turn)
            on_turn(turn)
            return turn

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
            turn = deliver("ready")
            self.ready.set()
            if hctx.prompt == "duplicate":
                on_turn(turn)

        self.outcome = execution.execute([sys.executable, "-u", "-c", script], timeout=10, on_stdout=output)
        self.draining.set()
        assert self.release.wait(5)
        if hctx.prompt != "duplicate":
            deliver("drained")
        return self.outcome.status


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
            assert list(result.getTurnsIter()) == []
        assert context.turns == [prior]
        assert result.status is Status.CANCELLED
        assert result.events == [(Status.CANCELLED, None)]
        retry = agent.run(context, prompt)
        assert retry.status is Status.SUCCEEDED
        assert retry.turns[0] is context.turns[1] is prompt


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
                assert result.events == [(Status.FAILED, None)]
                assert list(result.getTurnsIter()) == []
        assert context.turns == [prior]
        assert commands.empty()
        retry = agent.run(context, prompt)
        assert retry.status is Status.SUCCEEDED
        assert retry.turns[0] is context.turns[1] is prompt


def test_execution_callback_cannot_deadlock_concurrent_agent_close(process_builder):
    agent = Agent(process_builder)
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
    outcome, = outcomes
    assert outcome.status is Status.CANCELLED


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
@pytest.mark.parametrize("scenario, expected", [("cancel", Status.CANCELLED), ("duplicate", Status.FAILED)])
def test_background_run_reaps_sigterm_resistant_process_before_terminal(process_builder, monkeypatch, scenario, expected):
    harnesses = Queue()

    def create_harness(config):
        harness = ProcessHarness(config, ProcessSerializer())
        harnesses.put(harness)
        return harness

    monkeypatch.setattr(ProcessFactory, "createHarness", create_harness)
    context = AgentContext()
    with Agent(process_builder) as agent:
        harness = harnesses.get_nowait()
        result = agent.arun(context, scenario)
        try:
            assert harness.ready.wait(5)
            with closing(result.getTurnsIter()) as reader:
                assert isinstance(next(reader), Prompt)
                assert next(reader).content == "ready"
            if scenario == "cancel":
                os.kill(harness.pid, 0)
                assert result.status is Status.RUNNING
                agent.cancel()
            assert harness.draining.wait(5)
            assert harness.outcome.status is Status.CANCELLED
            assert harness.outcome.returncode == -signal.SIGKILL
            with pytest.raises(ProcessLookupError):
                os.kill(harness.pid, 0)
            assert all(status in (Status.RUNNING, Status.UPDATED) for status, _ in result.events)
            with pytest.raises(RuntimeError):
                agent.close()
            with pytest.raises(RuntimeError):
                agent.run(AgentContext(), "overlap")
        finally:
            harness.release.set()
            if not harness.draining.is_set():
                agent.cancel()
            turns = list(result.getTurnsIter())

        assert result.status is expected
        assert result.events[-1] == (expected, None)
        assert [turn.content for turn in turns] == [scenario, "ready", *(["drained"] if scenario == "cancel" else [])]
        assert len(turns) == len(context.turns)
        assert all(turn is saved for turn, saved in zip(turns, context.turns))

        retry = agent.run(context, "retry")
        assert retry.status is Status.SUCCEEDED
        assert [turn.content for turn in retry.getTurnsIter()] == ["retry", "42"]
