"""Agent integration through the public tool and Harness contracts."""

import asyncio
from concurrent.futures import Future
from contextlib import nullcontext
from importlib.resources import files
import json
from pathlib import Path
from queue import Queue
import shutil
import socket
from stat import S_IMODE
import subprocess
from threading import Barrier, Event, Thread

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, CliTool, EnvConfigBuilder, Json, Prompt,
    Status,
)
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products


class Submit(CliTool):
    name = "submit"
    desc = "Submit a numeric value."

    def schema(self):
        return {"type": "integer"}


class DeferredStart(Submit):
    name = "start_failure"

    def hookInit(self, attempted, release):
        self.attempted = attempted
        self.release = release

    def start(self, socket_path):
        self.attempted.set()
        if not self.release.wait(5):
            raise TimeoutError("test did not release tool startup")
        return super().start(socket_path)


class Secondary(Submit):
    name = "stop_failure"


class HookRecorder(Submit):
    def hookInit(self, log, label, *, fail_before=False, fail_after=False):
        self.log = log
        self.label = label
        self.fail_before = fail_before
        self.fail_after = fail_after

    def hookOutRun(self, context, result, next_call):
        self.log.append(f"enter:{self.label}")
        try:
            if self.fail_before:
                raise RuntimeError(f"enter:{self.label}")
            status = next_call()
            if self.fail_after:
                raise RuntimeError(f"exit:{self.label}")
            return status
        finally:
            self.log.append(f"exit:{self.label}")


class FirstHook(HookRecorder):
    name = "first_hook"


class SecondHook(HookRecorder):
    name = "second_hook"


class Projection(HarnessContext):
    def __init__(self, skills=None, request=None, *, turns=()):
        self.skills = skills
        self.request = request
        self.turns = list(turns)


class Serializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return Projection(dict(context.persist.skills), context.turns[-1].content if context.turns else None)

    def deserialize(self, target, source):
        target.turns.extend(source.turns)
        return None, source.turns or None


class Product(Harness):
    @staticmethod
    def publishAnswer(emit, content):
        emit(Projection(turns=[Answer(content)]))

    def run(self, execution, hctx, emit):
        if "agentrig-cli-tools" not in hctx.skills:
            return Status.FAILED
        response = execution.execute(["AGENTRIG_TOOL", "submit", hctx.request])
        if response.status is not Status.SUCCEEDED:
            return response.status
        self.publishAnswer(emit, "accepted")
        return Status.SUCCEEDED


class Factory(HarnessFactory):
    name = "cli-tool-test"

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        pass

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False):
        pass

    @classmethod
    def getHarness(cls, config):
        return Product(config, Serializer())


async def wait_for_listener_to_close(socket_path):
    while True:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.setblocking(False)
            try:
                probe.connect(str(socket_path))
            except (ConnectionRefusedError, FileNotFoundError):
                return
            except BlockingIOError:
                pass
        await asyncio.sleep(0.01)


def observe(action, *args):
    # A failed terminal notification must not strand asyncio's default executor.
    result = Future()

    def read():
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(action(*args))
            except Exception as error:
                result.set_exception(error)

    Thread(target=read, daemon=True).start()
    return result


@pytest.fixture
def builder(monkeypatch, cli_home):
    monkeypatch.setattr(products, "CliToolTestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "CliToolTestFactory"])
    return AgentConfigBuilder().harness.name(Factory).harness.options({"commands": True})


@pytest.mark.unit
def test_agent_requires_builder_and_checks_permission_before_allocating(builder, monkeypatch):
    with builder.build() as config:
        with pytest.raises(TypeError):
            Agent(config)
    with pytest.raises(TypeError):
        Agent(builder, Submit)
    with pytest.raises(TypeError):
        Agent(builder, cli_tools=Submit)

    def unexpected(*args):
        pytest.fail("Unauthorized tools should not allocate runtime resources")

    monkeypatch.setattr(Submit, "hookInit", unexpected)
    builder.harness.allow_commands(False)
    with pytest.raises(ValueError, match="requires allow_commands=True"):
        builder.clits.add(Submit)
    assert builder.clits.tools() == {}
    builder.harness.allow_commands(None).clits.add(Submit)
    assert builder.harness.allow_commands() is True
    builder.harness.allow_commands(False)
    with pytest.raises(ValueError, match="requires allow_commands=True"):
        Agent(builder)
    assert not any(EnvConfigBuilder.HOME_CACHE.glob("clits/*"))


@pytest.mark.integration
def test_cli_rounds_match_usage_and_leave_blueprint_and_persist_clean(builder, tmp_path):
    builder.env.env_vals({"PATH": "/bin", "MARKER": "original"})
    builder.clits.add(Submit)
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    builder.save(before)
    context = AgentContext()
    context.persist.skills["local"] = ("Local guidance", tmp_path)
    persist = context.persist.toJson()

    with Agent(builder) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        assert socket_dir.parent == agent.cfg.env.home_cache / "clits"
        assert socket_dir not in dict(agent.cfg.env.paths)
        assert S_IMODE(socket_dir.stat().st_mode) == 0o700
        assert agent.cfg.builder is not builder
        assert agent.cfg.builder.clits.tools() == builder.clits.tools()
        assert agent.cfg.builder.env.env_vals() == {"PATH": "/bin", "MARKER": "original"}
        assert not context.turns and context.persist.toJson() == persist
        result = agent.run(context, "1")
        assert result.status is Status.SUCCEEDED
        assert Submit.fetch(result).answers == [1]
        assert not list(socket_dir.iterdir())
        assert context.persist.toJson() == persist
        agent.cfg.builder.save(after)
        assert Json.readFile(before) == Json.readFile(after)

    assert not socket_dir.exists()


@pytest.mark.integration
def test_round_hooks_are_ordered_and_after_failures_are_isolated(builder):
    log = []
    context = AgentContext()
    with Agent(builder.clits.add(Submit).clits.add(FirstHook, log, "first").clits.add(
        SecondHook, log, "second", fail_after=True
    )) as agent:
        result = agent.run(context, "1")

    assert result.status is Status.FAILED
    assert log == ["enter:first", "enter:second", "exit:second", "exit:first"]
    assert len(context.turns) == 2


@pytest.mark.integration
def test_before_hook_failure_runs_reverse_cleanup_and_rolls_back_prompt(builder):
    log = []
    context = AgentContext()
    with Agent(builder.clits.add(Submit).clits.add(FirstHook, log, "first").clits.add(
        SecondHook, log, "second", fail_before=True
    )) as agent:
        result = agent.run(context, "1")

    assert result.status is Status.FAILED
    assert log == ["enter:first", "enter:second", "exit:second", "exit:first"]
    assert context.turns == []


@pytest.mark.integration
def test_cancelled_round_still_runs_after_hooks(builder, monkeypatch):
    ready, release = Event(), Event()

    class BlockingProduct(Product):
        def run(self, execution, hctx, emit):
            ready.set()
            if not release.wait(5):
                return Status.TIMEOUT
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "getHarness", lambda config: BlockingProduct(config, Serializer()))
    log = []
    with Agent(builder.clits.add(FirstHook, log, "first")) as agent:
        result = agent.arun(AgentContext(), "1")
        assert ready.wait(3)
        agent.cancel()
        release.set()
        result.join()

    assert result.status is Status.CANCELLED
    assert log == ["enter:first", "exit:first"]


@pytest.mark.integration
def test_hook_out_run_guardrails_cancel_retry_limit_validate_and_return_type(builder, monkeypatch):
    calls = []

    class RetryAfterCancel(Submit):
        name = "retry_cancel"

        def hookOutRun(self, context, result, next_call):
            first = next_call()
            second = next_call()
            calls.extend([first, second])
            return second

    class CancelProduct(Product):
        def __init__(self, config, serializer):
            super().__init__(config, serializer)
            self.count = 0

        def run(self, execution, hctx, emit):
            self.count += 1
            execution.cancel()
            return Status.FAILED_CONTEXT_OVERFLOW

    product_holder = []

    def make_cancel_product(config):
        instance = CancelProduct(config, Serializer())
        product_holder.append(instance)
        return instance

    monkeypatch.setattr(Factory, "getHarness", make_cancel_product)
    with Agent(builder.clits.add(RetryAfterCancel)) as agent:
        result = agent.run(AgentContext(), "1")

    assert result.status is Status.CANCELLED
    assert calls == [Status.FAILED_CONTEXT_OVERFLOW, Status.CANCELLED]
    assert product_holder[0].count == 1

    # Exceeding _MAX_ATTEMPTS returns Status.FAILED without infinite loop.
    class LoopTool(Submit):
        name = "loop_tool"

        def hookOutRun(self, context, result, next_call):
            status = next_call()
            while status is Status.FAILED_CONTEXT_OVERFLOW:
                status = next_call()
            return status

    overflow_calls = []

    class AlwaysOverflow(Product):
        def run(self, execution, hctx, emit):
            overflow_calls.append(1)
            return Status.FAILED_CONTEXT_OVERFLOW

    monkeypatch.setattr(Factory, "getHarness", lambda config: AlwaysOverflow(config, Serializer()))
    with Agent(AgentConfigBuilder().harness.name(Factory).harness.options({"commands": True}).clits.add(LoopTool)) as agent:
        result = agent.run(AgentContext(), "1")

    assert result.status is Status.FAILED
    assert len(overflow_calls) == 8

    # Mutating context into an invalid state before next_call() fails validation.
    class CorruptContextTool(Submit):
        name = "corrupt_ctx"

        def hookOutRun(self, context, result, next_call):
            next_call()
            context.turns.append("not-a-turn")
            return next_call()

    with Agent(AgentConfigBuilder().harness.name(Factory).harness.options({"commands": True}).clits.add(CorruptContextTool)) as agent:
        result = agent.run(AgentContext(), "1")

    assert result.status is Status.FAILED

    # Non-Status return value is coerced to Status.FAILED.
    class BadReturnTool(Submit):
        name = "bad_return"

        def hookOutRun(self, context, result, next_call):
            next_call()
            return "invalid"

    class OkProduct(Product):
        def run(self, execution, hctx, emit):
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "getHarness", lambda config: OkProduct(config, Serializer()))
    with Agent(AgentConfigBuilder().harness.name(Factory).harness.options({"commands": True}).clits.add(BadReturnTool)) as agent:
        result = agent.run(AgentContext(), "1")

    assert result.status is Status.FAILED


@pytest.mark.integration
def test_rollback_prompt_after_head_pop_without_main_output(builder, monkeypatch):
    class PopOldRoundTool(Submit):
        name = "pop_old"

        def hookOutRun(self, context, result, next_call):
            if len(context.turns) > 1:
                del context.turns[:2]
            return next_call()

    class SilentFailProduct(Product):
        def run(self, execution, hctx, emit):
            return Status.FAILED

    monkeypatch.setattr(Factory, "getHarness", lambda config: SilentFailProduct(config, Serializer()))
    old_prompt = Prompt("old")
    old_answer = Answer("old reply")
    context = AgentContext(turns=[old_prompt, old_answer])

    with Agent(builder.clits.add(PopOldRoundTool)) as agent:
        result = agent.run(context, "new")

    assert result.status is Status.FAILED
    assert context.turns == []


@pytest.mark.integration
def test_bind_collision_preserves_foreign_listener_and_reaps_started_tools(builder):
    previous = Answer("earlier answer")
    context = AgentContext(turns=[Prompt("earlier request"), previous])
    before = context.toJson()
    attempted, release = Event(), Event()
    with Agent(builder.clits.add(Submit).clits.add(DeferredStart, attempted, release)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        foreign_path = socket_dir / f"{DeferredStart.name}.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as foreign:
            foreign.bind(str(foreign_path))
            foreign.listen()
            foreign.settimeout(3)
            result = agent.arun(context, "1")
            try:
                assert attempted.wait(3)
                waiting_for_start = observe(list, result.getClitsIter(DeferredStart.name))
                assert Submit.fetch(result).status is Status.RUNNING
                assert DeferredStart.name not in result.clits
                with pytest.raises(KeyError):
                    next(result.getClitsIter("unknown"))
            finally:
                release.set()
                observe(result.join).result(timeout=5)
            assert result.status is Status.FAILED
            assert context.toJson() == before
            assert Submit.fetch(result).status is Status.SUCCEEDED
            assert waiting_for_start.result(timeout=5) == []
            with pytest.raises(KeyError):
                DeferredStart.fetch(result)
            assert set(socket_dir.iterdir()) == {foreign_path}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(3)
                probe.connect(str(foreign_path))
                with foreign.accept()[0] as connection:
                    connection.sendall(b"x")
                    assert probe.recv(1) == b"x"
        foreign_path.unlink()
        retry = agent.run(context, "2")
        assert retry.status is Status.SUCCEEDED
        assert context.turns[1] is previous
        assert Submit.fetch(retry).answers == [2]


@pytest.mark.integration
def test_start_rollback_failure_blocks_new_round_until_close(builder, monkeypatch, block_socket_unlink):
    builder.clits.add(Submit)
    with Agent(builder) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        listen = socket.socket.listen

        def fail_listen(listener, *args):
            if listener.family == socket.AF_UNIX and listener.getsockname() == str(socket_path):
                raise OSError("injected listen failure")
            return listen(listener, *args)

        with monkeypatch.context() as fault, block_socket_unlink(socket_path):
            fault.setattr(socket.socket, "listen", fail_listen)
            context, prompt = AgentContext(), Prompt("1")
            before = context.toJson()
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            assert context.toJson() == before
            assert socket_path.is_socket()
            with pytest.raises(RuntimeError):
                agent.run(AgentContext(), "2")
            with pytest.raises(RuntimeError):
                agent.close()
            assert socket_path.is_socket()

        agent.close()

    assert not socket_dir.exists()
    assert result.status is Status.FAILED and Submit.name not in result.clits


@pytest.mark.integration
def test_stop_error_fails_round_but_collects_other_results_and_retains_turns(builder, block_socket_unlink):
    context = AgentContext()
    builder.clits.add(Submit).clits.add(Secondary)
    with Agent(builder) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Secondary.name}.sock"
        with block_socket_unlink(socket_path):
            prompt = Prompt("1")
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            submitted, answer = context.turns
            assert submitted is prompt and isinstance(answer, Answer)
            assert Submit.fetch(result).answers == [1]
            failed = Secondary.fetch(result)
            assert failed.status is Status.FAILED_CLEANUP and failed.errors
            with pytest.raises(RuntimeError):
                agent.run(context, "2")
            with pytest.raises(RuntimeError):
                agent.close()
            assert socket_path.is_socket()
    assert not socket_dir.exists()
    assert Secondary.fetch(result) is failed
    assert failed.status is Status.SUCCEEDED and failed.errors == []
    assert result.status is Status.FAILED
    with Agent(builder) as next_agent:
        assert next_agent.run(context, "2").status is Status.SUCCEEDED


@pytest.mark.integration
@pytest.mark.parametrize("error, expected, cleanup_fails", [
    pytest.param(KeyboardInterrupt(), Status.CANCELLED_INTERRUPT, False, id="interrupt"),
    pytest.param(SystemExit(0), Status.FAILED_EARLY_EXIT, False, id="exit-zero"),
    pytest.param(RuntimeError("stop failed"), Status.FAILED, False, id="ordinary-error"),
    pytest.param(KeyboardInterrupt(), Status.FAILED, True, id="cleanup-failure"),
])
def test_worker_stop_exception_publishes_status_and_reaps_tools(builder, block_socket_unlink, error, expected, cleanup_fails):
    class ExitingTool(Secondary):
        def stop(self, cancel=False):
            record = super().stop(cancel=cancel)
            if not cancel and (not cleanup_fails or record.status is Status.FAILED_CLEANUP):
                raise error
            return record

    with Agent(builder.clits.add(Submit).clits.add(ExitingTool)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{ExitingTool.name}.sock"
        with block_socket_unlink(socket_path) if cleanup_fails else nullcontext():
            result = agent.arun(AgentContext(), "1")
            events = observe(list, result.getEventIter()).result(timeout=5)
            assert events[-1].status is result.status is expected
            assert events[-1].session_id is None
            assert Submit.fetch(result).status is Status.SUCCEEDED
            assert Submit.fetch(result).answers == [1]
            record = ExitingTool.fetch(result)
            assert record.status is (Status.FAILED_CLEANUP if cleanup_fails else Status.SUCCEEDED)
            assert set(socket_dir.iterdir()) == ({socket_path} if cleanup_fails else set())
    assert not socket_dir.exists()
    assert record.status is Status.SUCCEEDED
    assert result.status is expected


@pytest.mark.integration
@pytest.mark.parametrize("cleanup_fails, stop_interrupts", [
    pytest.param(False, False, id="service-only"),
    pytest.param(True, False, id="service-and-cleanup"),
    pytest.param(False, True, id="service-and-stop-interrupt"),
])
def test_close_preserves_service_failure_and_rejection(
    builder, monkeypatch, block_socket_unlink, fail_service_accept, cleanup_fails, stop_interrupts,
):
    ready, finish = Event(), Event()

    class FailingService(Submit):
        def stop(self, cancel=False):
            record = super().stop(cancel=cancel)
            if not cancel and stop_interrupts:
                raise KeyboardInterrupt
            return record

    class ProductWithServiceFault(Product):
        def run(self, execution, hctx, emit):
            ready.set()
            if not finish.wait(8):
                return Status.TIMEOUT
            self.publishAnswer(emit, "completed")
            return Status.SUCCEEDED

    context = AgentContext()
    monkeypatch.setattr(Factory, "getHarness", lambda cfg: ProductWithServiceFault(cfg, Serializer()))
    with Agent(builder.clits.add(FailingService)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        workspace = agent.cfg.env.workspace
        with block_socket_unlink(socket_path) if cleanup_fails else nullcontext():
            result = agent.arun(context, "1")
            try:
                assert ready.wait(3)
                response = agent.exe.execute(["AGENTRIG_TOOL", Submit.name, '"invalid"'], timeout=3)
                assert response.returncode != 0
                record = Submit.fetch(result)
                [rejection] = record.errors
                fail_service_accept(socket_path, record)
            finally:
                finish.set()
                observe(result.join).result(timeout=5)
            assert result.status is record.status is Status.FAILED
            assert context.turns[-1].content == "completed"
            assert record.answers == []
            service_errors = [error for error in record.errors if "test-accept-fault" in error]
            assert service_errors and rejection in record.errors
            if cleanup_fails:
                for _ in range(2):
                    with pytest.raises(RuntimeError):
                        agent.close()
                    assert result.status is record.status is Status.FAILED
                    assert socket_path.is_socket() and workspace.is_dir()
                    assert all(error in record.errors for error in [rejection, *service_errors])
                    assert any("test-unlink-fault" in error for error in record.errors)
            else:
                assert not socket_path.exists()

        for _ in range(2):
            agent.close()
            assert not socket_dir.exists() and not workspace.exists()
            assert result.status is record.status is Status.FAILED
            assert Submit.fetch(result) is record
            assert record.errors == [rejection, *service_errors]


@pytest.mark.integration
@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["cancelled", "cleanup-retry"])
def test_cancel_stops_ipc_before_harness_returns(builder, monkeypatch, block_socket_unlink, cleanup_fails):
    connected, accepted, disconnected = Event(), Event(), Event()

    class ClientProduct(Product):
        def run(self, execution, hctx, emit):
            if hctx.request != "1":
                return super().run(execution, hctx, emit)
            socket_dir = Path(self.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(str(socket_dir / f"{Submit.name}.sock"))
                client.sendall(b"{")
                self.publishAnswer(emit, "connected")
                connected.set()
                try:
                    if client.recv(1) != b"":
                        return Status.FAILED
                except ConnectionResetError:
                    pass  # A connection with unread bytes may reset instead of returning EOF.
                disconnected.set()
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "getHarness", lambda config: ClientProduct(config, Serializer()))
    context = AgentContext()
    with Agent(builder.clits.add(Submit)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        original_accept = socket.socket.accept

        def observe_accept(listener):
            connection = original_accept(listener)
            if listener.getsockname() == str(socket_path):
                accepted.set()
            return connection

        monkeypatch.setattr(socket.socket, "accept", observe_accept)
        with block_socket_unlink(socket_path) if cleanup_fails else nullcontext():
            result = agent.arun(context, "1")
            try:
                assert connected.wait(3)
                assert accepted.wait(3)
                record = Submit.fetch(result)
                assert record.status is Status.RUNNING
            finally:
                agent.cancel()
                observe(result.join).result(timeout=5)
            expected = Status.FAILED if cleanup_fails else Status.CANCELLED
            assert result.status is expected
            assert disconnected.is_set()
            assert record.status is (Status.FAILED_CLEANUP if cleanup_fails else Status.CANCELLED)
            assert record.calls == 0 and record.answers == []
            assert context.turns[-1].content == "connected"
            assert not context.persist.skills
            assert socket_path.is_socket() is cleanup_fails
        if not cleanup_fails:
            retry = agent.run(context, "3")
            assert retry.status is Status.SUCCEEDED
            assert Submit.fetch(retry) is not record and Submit.fetch(retry).answers == [3]
    assert not socket_dir.exists()
    assert result.status is expected and Submit.fetch(result) is record
    assert record.status is Status.CANCELLED and record.errors == []


@pytest.mark.integration
@pytest.mark.parametrize("cancel_before_callback", [False, True])
def test_cancellation_waits_for_entered_work_and_skips_pending_callback(builder, cancel_before_callback):
    entered, finish, replied = Event(), Event(), Event()

    class BlockingSubmit(Submit):
        def schema(self):
            return {**super().schema(), "validator": self.validateValue}

        def validateValue(self, value):
            if value == 1 and cancel_before_callback:
                entered.set()
                return finish.wait(5)
            return True

        def hookReply(self, data):
            if data == 1:
                if not cancel_before_callback:
                    entered.set()
                    if not finish.wait(5):
                        raise TimeoutError("test did not release reply")
                replied.set()
            return super().hookReply(data)

    async def run():
        context = AgentContext()
        before = context.toJson()
        with Agent(builder.clits.add(BlockingSubmit)) as agent:
            socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            socket_path = socket_dir / f"{Submit.name}.sock"
            result = agent.arun(context, "1")
            answers = asyncio.wrap_future(observe(list, result.getClitsIter(Submit.name)))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                await asyncio.to_thread(agent.cancel)
                await asyncio.wait_for(wait_for_listener_to_close(socket_path), 3)
                assert not answers.done()
                assert result.status is Status.RUNNING
            finally:
                finish.set()
                accepted = await asyncio.wait_for(answers, 3)
                await asyncio.wait_for(asyncio.wrap_future(observe(result.join)), 3)
            assert result.status is Status.CANCELLED
            assert context.toJson() == before
            old = Submit.fetch(result)
            assert old.status is Status.CANCELLED and old.calls == 1
            assert replied.is_set() is not cancel_before_callback
            expected = [] if cancel_before_callback else [1]
            assert accepted == old.answers == expected
            assert not list(socket_dir.iterdir())
            retry = await asyncio.to_thread(agent.run, context, "2")
            assert retry.status is Status.SUCCEEDED
            assert Submit.fetch(retry).answers == [2]
            assert old.status is Status.CANCELLED and old.answers == expected

    asyncio.run(run())


@pytest.mark.integration
def test_late_cancel_broadcasts_while_another_tool_is_draining(builder, monkeypatch):
    validating, replying = Event(), Event()
    harness_ready = Event()
    finish_validation, finish_reply = Event(), Event()
    first_replied = Event()
    first_cancelled = Event()

    class ValidatingTool(Submit):
        def schema(self):
            return {**super().schema(), "validator": self.validateValue}

        def validateValue(self, value):
            validating.set()
            return finish_validation.wait(5)

        def hookReply(self, data):
            first_replied.set()
            return super().hookReply(data)

        def stop(self, cancel=False):
            record = super().stop(cancel=cancel)
            if cancel:
                first_cancelled.set()
            return record

    class ReplyingTool(Secondary):
        def hookReply(self, data):
            replying.set()
            if not finish_reply.wait(5):
                raise TimeoutError("test did not release reply")
            return super().hookReply(data)

    class IndependentClients(Product):
        def run(self, execution, hctx, emit):
            harness_ready.set()
            return Status.SUCCEEDED if validating.wait(5) and replying.wait(5) else Status.TIMEOUT

    monkeypatch.setattr(Factory, "getHarness", lambda cfg: IndependentClients(cfg, Serializer()))

    async def exercise():
        with Agent(builder.clits.add(ValidatingTool).clits.add(ReplyingTool)) as agent:
            socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            first_path = socket_dir / f"{ValidatingTool.name}.sock"
            second_path = socket_dir / f"{ReplyingTool.name}.sock"
            result = agent.arun(AgentContext(), "1")
            writers = []
            try:
                assert await asyncio.to_thread(harness_ready.wait, 3)
                first_reader, first_writer = await asyncio.open_unix_connection(first_path)
                writers.append(first_writer)
                _, second_writer = await asyncio.open_unix_connection(second_path)
                writers.append(second_writer)
                for writer in writers:
                    writer.write(b'{"op":"reply","json":"1"}\n')
                await asyncio.gather(*(writer.drain() for writer in writers))
                await asyncio.wait_for(wait_for_listener_to_close(second_path), 3)
                await asyncio.to_thread(agent.cancel)
                assert await asyncio.to_thread(first_cancelled.wait, 3)
                finish_validation.set()
                assert await asyncio.wait_for(first_reader.read(), 3) == b""
                assert not first_replied.is_set()
                assert result.status is Status.RUNNING
            finally:
                finish_validation.set()
                finish_reply.set()
                try:
                    await asyncio.wait_for(asyncio.wrap_future(observe(result.join)), 5)
                finally:
                    for writer in writers:
                        writer.close()
                        await writer.wait_closed()
            assert result.status is Status.CANCELLED
            first = ValidatingTool.fetch(result)
            second = ReplyingTool.fetch(result)
            assert first.status is second.status is Status.CANCELLED
            assert (first.calls, first.answers, second.calls, second.answers) == (1, [], 1, [1])
            assert not list(socket_dir.iterdir())

    asyncio.run(exercise())


@pytest.mark.integration
@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["clean-stop", "cleanup-failure"])
def test_round_drains_an_in_flight_null_reply(builder, monkeypatch, block_socket_unlink, cleanup_fails):
    entered, finish = Event(), Event()
    harness_ready = Event()

    class BlockingSubmit(Submit):
        def schema(self):
            return {"type": "null"}

        def hookReply(self, data):
            entered.set()
            if not finish.wait(5):
                raise TimeoutError("test did not release reply")
            return super().hookReply(data)

    class IndependentClientProduct(Product):
        def run(self, execution, hctx, emit):
            harness_ready.set()
            return Status.SUCCEEDED if entered.wait(5) else Status.TIMEOUT

    monkeypatch.setattr(Factory, "getHarness", lambda cfg: IndependentClientProduct(cfg, Serializer()))

    async def exercise_round(agent, socket_path):
        result = agent.arun(AgentContext(), "1")
        writer = None
        readers = [asyncio.wrap_future(observe(list, result.getClitsIter(Submit.name))) for _ in range(2)]
        try:
            assert await asyncio.to_thread(harness_ready.wait, 3)
            reader, writer = await asyncio.open_unix_connection(socket_path)
            writer.write(b'{"op":"reply","json":"null"}\n')
            await writer.drain()
            await asyncio.wait_for(wait_for_listener_to_close(socket_path), 3)
            assert result.status is Status.RUNNING
            assert all(not task.done() for task in readers)
            finish.set()
            response = Json.loads((await asyncio.wait_for(reader.readline(), 3)).decode("utf-8"))
            assert response["ok"] is True
        finally:
            finish.set()
            try:
                streamed = await asyncio.wait_for(asyncio.gather(*readers), 5)
                await asyncio.wait_for(asyncio.wrap_future(observe(result.join)), 5)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
        assert result.status is (Status.FAILED if cleanup_fails else Status.SUCCEEDED)
        record = Submit.fetch(result)
        assert record.status is (Status.FAILED_CLEANUP if cleanup_fails else Status.SUCCEEDED)
        assert record.answers == [None]
        assert streamed == [[None], [None]]
        assert socket_path.is_socket() is cleanup_fails

    with Agent(builder.clits.add(BlockingSubmit)) as agent:
        socket_path = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"]) / f"{Submit.name}.sock"
        with block_socket_unlink(socket_path) if cleanup_fails else nullcontext():
            asyncio.run(exercise_round(agent, socket_path))


@pytest.mark.integration
def test_parallel_cli_submissions_publish_independent_results(builder, monkeypatch):
    first_entered, release_first = Event(), Event()
    harness_ready, release_harness = Event(), Event()
    inbox = Queue()

    class BlockingSubmit(Submit):
        def hookReply(self, data):
            first_entered.set()
            if not release_first.wait(8):
                raise TimeoutError("test did not release first reply")
            return super().hookReply(data)

    class ParallelSubmit(Submit):
        name = "parallel_submit"

        def hookReply(self, data):
            inbox.put(data)
            return super().hookReply(data)

    class WaitingProduct(Product):
        def run(self, execution, hctx, emit):
            harness_ready.set()
            return Status.SUCCEEDED if release_harness.wait(10) else Status.TIMEOUT

    monkeypatch.setattr(Factory, "getHarness", lambda cfg: WaitingProduct(cfg, Serializer()))

    async def exercise():
        context = AgentContext()
        before = context.toJson()
        with Agent(builder.clits.add(BlockingSubmit).clits.add(ParallelSubmit)) as agent:
            env = agent.cfg.env.getEnv()
            result = agent.arun(context, "publish from two clients")

            def submit(tool, value):
                return subprocess.run(
                    [env["AGENTRIG_TOOL"], tool.name, json.dumps(value)],
                    env=env, capture_output=True, text=True, timeout=5,
                )

            first = None
            try:
                assert await asyncio.to_thread(harness_ready.wait, 3)
                first = asyncio.create_task(asyncio.to_thread(submit, BlockingSubmit, 11))
                assert await asyncio.to_thread(first_entered.wait, 3)
                second = await asyncio.to_thread(submit, ParallelSubmit, 22)
                assert second.returncode == 0 and Json.loads(second.stdout)["accepted"] is True
                parallel_answers = result.getClitsIter(ParallelSubmit.name)
                read_answer = asyncio.wrap_future(observe(next, parallel_answers, None))
                assert await asyncio.wait_for(read_answer, 3) == 22
                assert inbox.get_nowait() == 22
                assert result.status is Status.RUNNING
                assert not first.done() and not BlockingSubmit.fetch(result).answers
            finally:
                release_first.set()
                try:
                    if first is not None:
                        first_reply = await first
                finally:
                    release_harness.set()
                    await asyncio.wait_for(asyncio.wrap_future(observe(result.join)), 5)

            assert first_reply.returncode == 0 and Json.loads(first_reply.stdout)["accepted"] is True
            assert result.status is Status.SUCCEEDED
            assert context.toJson() == before
            assert BlockingSubmit.fetch(result).answers == [11]
            assert ParallelSubmit.fetch(result).answers == [22]
            assert observe(list, parallel_answers).result(timeout=5) == []
            assert not list(Path(env["AGENTRIG_TOOL_SOCKET_DIR"]).iterdir())

    asyncio.run(exercise())


@pytest.mark.integration
def test_sandbox_grants_exact_paths_and_rejects_permission_conflicts(builder):
    builder.env.mode("sandbox").clits.add(Submit)
    with Agent(builder) as agent:
        env = agent.cfg.env.getEnv()
        clits_dir = Path(env["AGENTRIG_TOOL"]).parent
        socket_dir = Path(env["AGENTRIG_TOOL_SOCKET_DIR"])
        grants = dict(agent.cfg.env.paths)
        assert grants[clits_dir] is False
        assert grants[Path("/bin/sh")] is False
        assert grants[Path(env["AGENTRIG_TOOL_PYTHON"])] is False
        assert grants[socket_dir] is True
        assert dict(agent.cfg.clits.paths)[socket_dir] is True
        assert socket_dir.parent not in grants and clits_dir.parent not in grants
        assert agent.cfg.env.home_cache not in grants
        assert agent.cfg.builder.env.paths() == ()
    builder.env.paths(((clits_dir, True),))
    with pytest.raises(ValueError):
        Agent(builder)
    assert list(socket_dir.parent.iterdir()) == []


@pytest.mark.integration
def test_same_blueprint_isolates_live_tools_and_shares_business_queue(builder):
    inbox = Queue()
    both_running = Barrier(2, timeout=5)

    class StatefulSubmit(Submit):
        def hookInit(self, queue, *, label):
            self.queue = queue
            self.label = label
            self.submissions = 0

        def hookReply(self, data):
            self.submissions += 1
            if self.submissions == 1:
                both_running.wait()
            self.queue.put((self.cfg, self.label, self.submissions, data))
            return super().hookReply(data)

    builder.clits.add(StatefulSubmit, inbox, label="shared")
    with (builder.build() as direct, Agent(builder) as first, Agent(builder) as second,
          AgentConfigBuilder(first.cfg.builder).build() as derived):
        first_dir = Path(first.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        second_dir = Path(second.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        assert first_dir.parent == second_dir.parent == EnvConfigBuilder.HOME_CACHE / "clits"
        assert direct.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"] == str(direct.clits.socket_dir)
        assert derived.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"] == str(derived.clits.socket_dir)
        direct_dir = direct.clits.socket_dir
        derived_dir = derived.clits.socket_dir
        assert direct_dir.is_dir() and derived_dir.is_dir()
        assert S_IMODE(direct_dir.stat().st_mode) == 0o700
        assert S_IMODE(derived_dir.stat().st_mode) == 0o700
        assert not direct.env.owned_paths and direct.env.paths == builder.env.paths()
        for blueprint in (builder, direct.builder, first.cfg.builder, derived.builder):
            assert blueprint.env.env_vals() == builder.env.env_vals()
            assert blueprint.env.paths() == builder.env.paths()
        assert first.cfg is not second.cfg
        first_round = first.arun(AgentContext(), "1")
        second_round = second.run(AgentContext(), "2")
        observe(first_round.join).result(timeout=5)
        assert first_round.status is second_round.status is Status.SUCCEEDED
        assert {inbox.get_nowait(), inbox.get_nowait()} == {
            (first.cfg, "shared", 1, 1), (second.cfg, "shared", 1, 2),
        }
        first_record = StatefulSubmit.fetch(first_round)
        second_record = StatefulSubmit.fetch(second_round)
        first.close()
        assert not first_dir.exists() and second_dir.is_dir()
        result = second.run(AgentContext(), "3")
        assert result.status is Status.SUCCEEDED
        assert inbox.get_nowait() == (second.cfg, "shared", 2, 3)
        latest = StatefulSubmit.fetch(result)
        assert latest is not first_record and latest is not second_record
        assert [record.answers for record in (first_record, second_record, latest)] == [[1], [2], [3]]
    assert not second_dir.exists()
    assert not direct_dir.exists() and not derived_dir.exists()


@pytest.mark.integration
def test_construction_rejects_socket_path_over_byte_limit_and_rolls_back(builder, monkeypatch):
    home = EnvConfigBuilder.HOME / ("界" * 24)
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    with pytest.raises(ValueError, match="CLI tool socket path is too long"):
        Agent(builder.clits.add(Submit))
    assert not home.exists()


@pytest.mark.integration
def test_tool_ipc_through_real_sandbox(builder):
    backend = shutil.which("bwrap")
    if backend is None:
        pytest.skip("bwrap unavailable")
    probe = subprocess.run(
        [backend, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
         "--cap-drop", "ALL", "--ro-bind", "/", "/", "--", "/bin/true"],
        capture_output=True, timeout=5,
    )
    if probe.returncode:
        pytest.skip("sandbox namespaces unavailable")
    builder.env.mode("sandbox")
    with Agent(builder.clits.add(Submit)) as agent:
        result = agent.run(AgentContext(), "6")
        assert result.status is Status.SUCCEEDED
        assert Submit.fetch(result).answers == [6]
        skill = files("agentrig.clits") / "agentrig-cli-tools" / "SKILL.md"
        checked = agent.exe.execute(["/bin/sh", "-c", 'test -r "$1"', "sh", str(skill)], timeout=5)
        assert checked.status is Status.SUCCEEDED


@pytest.mark.integration
def test_construction_failure_reclaims_socket_dir_and_workspace(builder, monkeypatch):
    resources = []

    def fail(config):
        resources.extend((Path(config.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"]), config.env.workspace))
        raise RuntimeError("create Harness failed")

    monkeypatch.setattr(Factory, "getHarness", staticmethod(fail))
    with pytest.raises(RuntimeError):
        Agent(builder.clits.add(Submit))
    assert len(resources) == 2 and all(not path.exists() for path in resources)


@pytest.mark.integration
def test_existing_socket_directory_is_not_deleted_when_preparation_fails(builder, monkeypatch):
    import agentrig.utils.configbuilder as configbuilder_module

    monkeypatch.setattr(configbuilder_module.secrets, "token_hex", lambda length: "fixed")
    socket_dir = EnvConfigBuilder.HOME_CACHE.absolute() / "clits" / "fixed"
    socket_dir.mkdir(parents=True, mode=0o700)
    try:
        with pytest.raises(FileExistsError):
            Agent(builder.clits.add(Submit))
        assert socket_dir.is_dir()
    finally:
        socket_dir.rmdir()


@pytest.mark.integration
@pytest.mark.parametrize("fail_in_hook", [True, False])
def test_tool_construction_rolls_back_only_the_new_agent(builder, fail_in_hook):
    initialized = []
    inbox = Queue()

    class First(Submit):
        def hookInit(self, queue):
            self.queue = queue
            initialized.append((self.name, self.cfg))

        def hookReply(self, data):
            self.queue.put(data)
            return super().hookReply(data)

    class Broken(Secondary):
        def hookInit(self, queue, *, fail):
            assert queue is inbox
            initialized.append((self.name, self.cfg))
            assert self.cfg.env.workspace.is_dir()
            assert Path(self.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"]).is_dir()
            assert tuple(self.cfg.builder.clits.tools()) == (First.name, Broken.name)
            if fail:
                raise RuntimeError("injected hook failure")

        def schema(self):
            return {"type": "invalid"}

    with Agent(builder.clits.add(First, inbox)) as healthy:
        healthy_dir = Path(healthy.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        healthy_workspace = healthy.cfg.env.workspace
        builder.clits.add(Broken, inbox, fail=fail_in_hook)
        error_type = RuntimeError if fail_in_hook else ValueError
        with pytest.raises(error_type):
            Agent(builder)
        assert [name for name, _ in initialized] == [First.name, First.name, Broken.name]
        failed_cfg = initialized[-1][1]
        assert initialized[-2][1] is failed_cfg and failed_cfg is not healthy.cfg
        failed_dir = Path(failed_cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        assert not failed_dir.exists() and failed_cfg.env.workspace is None
        assert healthy_dir.is_dir() and healthy_workspace.is_dir()
        assert tuple(healthy.cfg.builder.clits.tools()) == (First.name,)
        assert healthy.run(AgentContext(), "4").status is Status.SUCCEEDED
        assert inbox.get_nowait() == 4


@pytest.mark.integration
def test_close_retries_removal_of_nonempty_socket_directory(builder):
    agent = Agent(builder.clits.add(Submit))
    workspace = agent.cfg.env.workspace
    socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
    foreign = socket_dir / "caller-file"
    foreign.write_bytes(b"caller-owned")
    try:
        with pytest.raises(OSError):
            agent.close()
        assert foreign.read_bytes() == b"caller-owned" and workspace.exists()
        with pytest.raises(RuntimeError):
            agent.run(AgentContext(), "1")
    finally:
        foreign.unlink(missing_ok=True)
        agent.close()
    assert not socket_dir.exists() and not workspace.exists()
