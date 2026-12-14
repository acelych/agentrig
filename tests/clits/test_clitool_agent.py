"""Agent integration through the public tool and Harness contracts."""

import asyncio
import json
from pathlib import Path
from queue import Queue
import shutil
import socket
from stat import S_IMODE
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from weakref import ref

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, CliTool, EnvConfigBuilder, Json, Prompt,
    Reasoning, ReasoningState, Status,
)
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products


class Submit(CliTool):
    name = "submit"
    desc = "Submit a numeric value."

    def schema(self):
        return {"type": "integer"}


class StartFailsOnce(Submit):
    name = "start_failure"

    def hookInit(self, attempted, release):
        self.fail = True
        self.attempted = attempted
        self.release = release

    def start(self, socket_path):
        if self.fail:
            self.fail = False
            self.attempted.set()
            assert self.release.wait(5)
            raise OSError("cannot bind")
        return super().start(socket_path)


class Secondary(Submit):
    name = "stop_failure"


class Projection(HarnessContext):
    def __init__(self, skills, request):
        self.skills = skills
        self.request = request


class Serializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return Projection(dict(context.persist.skills), context.turns[-1].content if context.turns else None)

    def deserialize(self, target, source):
        return None, None

    def tokenUsage(self, context, unit):
        return len(context.skills)


class Product(Harness):
    @staticmethod
    def publishTurn(actx, on_turn, turn):
        actx.turns.append(turn)
        if on_turn is not None:
            on_turn(turn)

    @classmethod
    def publishAnswer(cls, actx, on_turn, content):
        cls.publishTurn(actx, on_turn, Answer(content))

    def _run(self, execution, actx, hctx, result, on_turn=None):
        assert isinstance(actx.turns[-1], Prompt)
        assert actx.persist.skills == hctx.skills
        if "agentrig-cli-tools" not in hctx.skills:
            return Status.FAILED
        if hctx.request != "idle":
            response = execution.execute(["AGENTRIG_TOOL", "submit", hctx.request])
            if response.status is not Status.SUCCEEDED:
                return response.status
            self.publishAnswer(actx, on_turn, "accepted")
        else:
            self.publishTurn(actx, on_turn, Reasoning(ReasoningState.FULL, "Waiting for cancellation"))
            if execution.waitForCancellation(timeout=5):
                return Status.CANCELLED
        return Status.SUCCEEDED


class Factory(HarnessFactory):
    name = "cli-tool-test"

    @classmethod
    def validate(cls, builder):
        pass

    @classmethod
    def default(cls, builder):
        pass

    @classmethod
    def canExecuteCommands(cls, builder):
        return builder.harness.options().get("commands") is True

    @classmethod
    def createHarness(cls, config):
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


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.setattr(products, "CliToolTestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "CliToolTestFactory"])
    with TemporaryDirectory(prefix="arig-", dir="/tmp") as directory:
        home = Path(directory)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
        yield AgentConfigBuilder().harness.name(Factory).harness.options({"commands": True})


@pytest.mark.unit
def test_agent_requires_builder_and_checks_permission_before_allocating(builder, monkeypatch):
    with builder.build() as config:
        with pytest.raises(TypeError, match="AgentConfigBuilder"):
            Agent(config)
    with pytest.raises(TypeError):
        Agent(builder, Submit)
    with pytest.raises(TypeError):
        Agent(builder, cli_tools=Submit)

    def unexpected(*args):
        pytest.fail("Unauthorized tools should not allocate runtime resources")

    monkeypatch.setattr(AgentConfigBuilder, "build", unexpected)
    monkeypatch.setattr(Submit, "hookInit", unexpected)
    builder.harness.options({})
    with pytest.raises(ValueError, match="command execution permission"):
        Agent(builder.clits.add(Submit))
    assert not EnvConfigBuilder.HOME_CACHE.exists()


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
        assert agent.tokenUsage(context) == 2
        assert not context.turns and context.persist.toJson() == persist
        for value in (1, 2):
            prompt = Prompt(json.dumps(value))
            result = agent.run(context, prompt)
            assert result.status is Status.SUCCEEDED
            assert result.turns[0] is context.turns[-2] is prompt
            assert result.turns[1] is context.turns[-1]
            record = Submit.fetch(result)
            assert record is result.clits[Submit.name]
            assert record.calls == 1 and record.answers == [value]
            assert not list(socket_dir.iterdir())
        assert context.persist.toJson() == persist
        agent.cfg.builder.save(after)
        assert Json.readFile(before) == Json.readFile(after)

    assert not socket_dir.exists()
    assert len(context.turns) == 4


@pytest.mark.integration
def test_start_failure_reaps_started_tools_and_context_can_retry(builder):
    previous = Answer("earlier answer")
    context = AgentContext(turns=[Prompt("earlier request"), previous])
    before = context.toJson()
    attempted, release = Event(), Event()
    with Agent(builder.clits.add(Submit).clits.add(StartFailsOnce, attempted, release)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        prompt = Prompt("1")
        result = agent.arun(context, prompt)
        try:
            assert attempted.wait(3)
            assert result.turns == []
            waiting_for_start = result.getClitsIter(StartFailsOnce.name)
            assert Submit.fetch(result).status is Status.RUNNING
            assert StartFailsOnce.name not in result.clits
            with pytest.raises(KeyError):
                next(result.getClitsIter("unknown"))
        finally:
            release.set()
            streamed = list(result.getTurnsIter())
        assert result.status is Status.FAILED
        assert streamed == result.turns == []
        assert context.toJson() == before
        assert context.turns[-1] is previous
        assert Submit.fetch(result).calls == 0
        assert list(result.getClitsIter(Submit.name)) == []
        assert list(waiting_for_start) == []
        with pytest.raises(KeyError):
            StartFailsOnce.fetch(result)
        assert not list(socket_dir.iterdir())
        retry = agent.run(context, "2")
        assert retry.status is Status.SUCCEEDED
        assert context.turns[1] is previous
        assert len(context.turns) == 4
        assert Submit.fetch(retry).answers == [2]
        assert StartFailsOnce.fetch(retry).calls == 0


@pytest.mark.integration
def test_start_rollback_failure_blocks_new_round_until_close(builder, monkeypatch):
    builder.clits.add(Submit)
    with Agent(builder) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        listen = socket.socket.listen
        unlink = Path.unlink

        def fail_listen(listener, *args):
            if listener.family == socket.AF_UNIX and listener.getsockname() == str(socket_path):
                raise OSError("injected listen failure")
            return listen(listener, *args)

        def fail_unlink(path, *args, **kwargs):
            if path == socket_path:
                raise OSError("injected unlink failure")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(socket.socket, "listen", fail_listen)
            fault.setattr(Path, "unlink", fail_unlink)
            context, prompt = AgentContext(), Prompt("1")
            before = context.toJson()
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            assert list(result.getTurnsIter()) == result.turns == []
            assert context.toJson() == before
            assert socket_path.is_socket()
            with pytest.raises(RuntimeError):
                agent.run(AgentContext(), "2")
            with pytest.raises(RuntimeError):
                agent.close()
            assert socket_path.is_socket()

        agent.close()

    assert not socket_dir.exists()
    with Agent(builder) as next_agent:
        recovered = next_agent.run(AgentContext(), "3")
        assert recovered.status is Status.SUCCEEDED
        assert Submit.fetch(recovered).answers == [3]


@pytest.mark.integration
def test_stop_error_fails_round_but_collects_other_results_and_retains_turns(builder, monkeypatch):
    context = AgentContext()
    builder.clits.add(Submit).clits.add(Secondary)
    with Agent(builder) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        unlink = Path.unlink
        blocked = True

        def fail_until_unblocked(path, *args, **kwargs):
            if blocked and path == socket_dir / f"{Secondary.name}.sock":
                raise OSError("socket unlink failed")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_until_unblocked)
        try:
            prompt = Prompt("1")
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            saved_prompt, answer = result.turns
            assert saved_prompt is prompt
            assert isinstance(answer, Answer) and answer.content == "accepted"
            assert len(context.turns) == 2
            assert context.turns[0] is prompt and context.turns[1] is answer
            assert Submit.fetch(result).answers == [1]
            failed = Secondary.fetch(result)
            assert failed.status is Status.FAILED and failed.errors
            with pytest.raises(RuntimeError):
                agent.run(context, "2")
            with pytest.raises(RuntimeError):
                agent.close()
            assert (socket_dir / f"{Secondary.name}.sock").exists()
        finally:
            blocked = False
    assert not socket_dir.exists()
    assert Secondary.fetch(result) is failed
    assert failed.status is Status.SUCCEEDED and failed.errors == []
    assert result.status is Status.FAILED
    with Agent(builder) as next_agent:
        assert next_agent.run(context, "2").status is Status.SUCCEEDED


@pytest.mark.integration
def test_close_after_tool_service_failure_preserves_session_failure(builder, monkeypatch):
    context = AgentContext()
    before = context.toJson()
    builder.clits.add(Submit)
    agent = Agent(builder)
    with agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        workspace = agent.cfg.env.workspace
        accept = socket.socket.accept

        def fail_tool_accept(listener):
            if listener.family == socket.AF_UNIX and listener.getsockname() == str(socket_path):
                raise OSError("injected accept failure")
            return accept(listener)

        with monkeypatch.context() as fault:
            fault.setattr(socket.socket, "accept", fail_tool_accept)
            result = agent.run(context, "1")

        record = Submit.fetch(result)
        diagnostics = record.errors.copy()
        assert result.status is Status.FAILED
        assert list(result.getTurnsIter()) == result.turns == []
        assert context.toJson() == before
        assert record.status is Status.FAILED and record.calls == 0 and diagnostics
        assert not socket_path.exists()
        agent.close()

    assert not socket_dir.exists() and not workspace.exists()
    assert result.status is Status.FAILED
    assert Submit.fetch(result) is record
    assert record.status is Status.SUCCEEDED and record.errors == diagnostics
    with Agent(builder) as next_agent:
        next_result = next_agent.run(AgentContext(), "2")
        assert next_result.status is Status.SUCCEEDED
        assert Submit.fetch(next_result).answers == [2]


@pytest.mark.integration
def test_async_cancellation_collects_results_and_releases_resources(builder):
    context = AgentContext()
    with Agent(builder.clits.add(Submit)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        prompt = Prompt("idle")
        result = agent.arun(context, prompt)
        try:
            turns = result.getTurnsIter()
            assert next(turns) is prompt
            reasoning = next(turns)
            assert isinstance(reasoning, Reasoning)
            record = Submit.fetch(result)
            assert record.status is Status.RUNNING
        finally:
            agent.cancel()
            assert list(result.getClitsIter(Submit.name)) == []
            list(result.getTurnsIter())
        assert result.status is Status.CANCELLED
        assert result.turns == [prompt, reasoning]
        assert len(context.turns) == 2
        assert context.turns[0] is prompt and context.turns[1] is reasoning
        assert not context.persist.skills
        assert record.status is Status.CANCELLED and record.calls == 0
        assert not list(socket_dir.iterdir())
        retry = agent.run(context, "3")
        assert retry.status is Status.SUCCEEDED and Submit.fetch(retry).answers == [3]
        assert Submit.fetch(retry) is not record
        assert record.status is Status.CANCELLED and record.answers == []


@pytest.mark.integration
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_cancel_stops_ipc_before_harness_returns(builder, monkeypatch, cleanup_fails):
    class ClientProduct(Product):
        def _run(self, execution, actx, hctx, result, on_turn=None):
            socket_dir = Path(self.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(socket_dir / f"{Submit.name}.sock"))
                client.sendall(b"{")
                self.publishAnswer(actx, on_turn, "connected")
                try:
                    if client.recv(1) != b"":
                        return Status.FAILED
                except ConnectionResetError:
                    pass  # A connection with unread bytes may reset instead of returning EOF.
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "createHarness", lambda config: ClientProduct(config, Serializer()))
    with Agent(builder.clits.add(Submit)) as agent:
        socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        socket_path = socket_dir / f"{Submit.name}.sock"
        blocked = cleanup_fails
        if cleanup_fails:
            unlink = Path.unlink

            def fail_until_unblocked(path, *args, **kwargs):
                if blocked and path == socket_path:
                    raise OSError("socket unlink failed")
                return unlink(path, *args, **kwargs)

            monkeypatch.setattr(Path, "unlink", fail_until_unblocked)

        try:
            result = agent.arun(AgentContext(), "1")
            try:
                turns = result.getTurnsIter()
                next(turns)
                assert isinstance(next(turns), Answer)
            finally:
                agent.cancel()
                assert list(result.getClitsIter(Submit.name)) == []
                list(result.getTurnsIter())
            expected = Status.FAILED if cleanup_fails else Status.CANCELLED
            assert result.status is expected
            record = Submit.fetch(result)
            assert record.status is expected and record.calls == 0
        finally:
            blocked = False
    assert not socket_dir.exists()
    assert Submit.fetch(result) is record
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
                assert finish.wait(5)
            return True

        def hookReply(self, data):
            if data == 1:
                if not cancel_before_callback:
                    entered.set()
                    assert finish.wait(5)
                replied.set()
            return super().hookReply(data)

    async def run():
        context = AgentContext()
        before = context.toJson()
        with Agent(builder.clits.add(BlockingSubmit)) as agent:
            socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            socket_path = socket_dir / f"{Submit.name}.sock"
            result = agent.arun(context, "1")
            answers = asyncio.create_task(asyncio.to_thread(list, result.getClitsIter(Submit.name)))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                await asyncio.to_thread(agent.cancel)
                await asyncio.wait_for(wait_for_listener_to_close(socket_path), 3)
                assert not answers.done()
                assert result.status is Status.RUNNING
                assert result.turns == []
            finally:
                finish.set()
                accepted = await asyncio.wait_for(answers, 3)
                streamed = await asyncio.wait_for(asyncio.to_thread(list, result.getTurnsIter()), 3)
            assert result.status is Status.CANCELLED
            assert streamed == result.turns == []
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
            assert finish_reply.wait(5)
            return super().hookReply(data)

    class IndependentClients(Product):
        def _run(self, execution, actx, hctx, result, on_turn=None):
            self.publishAnswer(actx, on_turn, "ready")
            assert validating.wait(5) and replying.wait(5)
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "createHarness", lambda cfg: IndependentClients(cfg, Serializer()))

    async def exercise():
        with Agent(builder.clits.add(ValidatingTool).clits.add(ReplyingTool)) as agent:
            socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            first_path = socket_dir / f"{ValidatingTool.name}.sock"
            second_path = socket_dir / f"{ReplyingTool.name}.sock"
            result = agent.arun(AgentContext(), "1")
            turns = result.getTurnsIter()
            writers = []
            try:
                await asyncio.wait_for(asyncio.to_thread(next, turns, None), 3)
                assert isinstance(await asyncio.wait_for(asyncio.to_thread(next, turns, None), 3), Answer)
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
                    await asyncio.wait_for(asyncio.to_thread(list, result.getTurnsIter()), 5)
                finally:
                    for writer in writers:
                        writer.close()
                        await writer.wait_closed()
            assert result.status is Status.CANCELLED
            first = ValidatingTool.fetch(result)
            second = ReplyingTool.fetch(result)
            assert first.status is second.status is Status.CANCELLED
            assert (first.calls, first.answers, second.calls, second.answers) == (1, [], 1, [1])
            assert list(result.getClitsIter(first.name)) == []
            assert list(result.getClitsIter(second.name)) == [1]
            assert not list(socket_dir.iterdir())

    asyncio.run(exercise())


@pytest.mark.integration
def test_normal_round_drains_an_in_flight_reply(builder, monkeypatch):
    entered, finish = Event(), Event()

    class BlockingSubmit(Submit):
        def schema(self):
            return {"type": "null"}

        def hookReply(self, data):
            entered.set()
            assert finish.wait(5)
            return super().hookReply(data)

    class IndependentClientProduct(Product):
        def _run(self, execution, actx, hctx, result, on_turn=None):
            self.publishAnswer(actx, on_turn, "ready")
            assert entered.wait(5)
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "createHarness", lambda cfg: IndependentClientProduct(cfg, Serializer()))

    async def exercise():
        with Agent(builder.clits.add(BlockingSubmit)) as agent:
            socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
            socket_path = socket_dir / f"{Submit.name}.sock"
            result = agent.arun(AgentContext(), "1")
            turns = result.getTurnsIter()
            writer = None
            readers = [asyncio.create_task(asyncio.to_thread(list, result.getClitsIter(Submit.name))) for _ in range(2)]
            try:
                await asyncio.wait_for(asyncio.to_thread(next, turns, None), 3)
                assert isinstance(await asyncio.wait_for(asyncio.to_thread(next, turns, None), 3), Answer)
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
                    await asyncio.wait_for(asyncio.to_thread(list, result.getTurnsIter()), 5)
                finally:
                    if writer is not None:
                        writer.close()
                        await writer.wait_closed()
            assert result.status is Status.SUCCEEDED
            record = Submit.fetch(result)
            assert record.status is Status.SUCCEEDED and record.answers == [None]
            assert streamed == [[None], [None]]
            assert not list(socket_dir.iterdir())

    asyncio.run(exercise())


@pytest.mark.integration
def test_parallel_cli_submissions_publish_independent_results(builder, monkeypatch):
    first_entered, release_first = Event(), Event()
    harness_ready, release_harness = Event(), Event()
    inbox = Queue()

    class BlockingSubmit(Submit):
        def hookReply(self, data):
            first_entered.set()
            assert release_first.wait(8)
            return super().hookReply(data)

    class ParallelSubmit(Submit):
        name = "parallel_submit"

        def hookReply(self, data):
            inbox.put(data)
            return super().hookReply(data)

    class WaitingProduct(Product):
        def _run(self, execution, actx, hctx, result, on_turn=None):
            harness_ready.set()
            assert release_harness.wait(10)
            return Status.SUCCEEDED

    monkeypatch.setattr(Factory, "createHarness", lambda cfg: WaitingProduct(cfg, Serializer()))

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
                assert await asyncio.wait_for(asyncio.to_thread(next, parallel_answers, None), 3) == 22
                assert inbox.get_nowait() == 22
                assert result.status is Status.RUNNING and result.turns == []
                assert not first.done() and not BlockingSubmit.fetch(result).answers
            finally:
                release_first.set()
                try:
                    if first is not None:
                        first_reply = await first
                finally:
                    release_harness.set()
                    streamed = await asyncio.wait_for(asyncio.to_thread(list, result.getTurnsIter()), 5)

            assert first_reply.returncode == 0 and Json.loads(first_reply.stdout)["accepted"] is True
            assert result.status is Status.SUCCEEDED
            assert streamed == result.turns == []
            assert context.toJson() == before
            assert list(result.getClitsIter(BlockingSubmit.name)) == [11]
            assert list(result.getClitsIter(ParallelSubmit.name)) == [22]
            assert list(parallel_answers) == []
            assert not list(Path(env["AGENTRIG_TOOL_SOCKET_DIR"]).iterdir())

    asyncio.run(exercise())


@pytest.mark.integration
def test_reserved_skill_is_rejected_without_changing_context(builder, tmp_path):
    context = AgentContext()
    context.persist.skills["agentrig-cli-tools"] = ("Caller skill", tmp_path)
    before = context.toJson()
    with Agent(builder.clits.add(Submit)) as agent:
        with pytest.raises(ValueError):
            agent.tokenUsage(context)
        with pytest.raises(ValueError):
            agent.run(context, "1")
        assert context.toJson() == before
        context.persist.skills.clear()
        assert agent.run(context, "1").status is Status.SUCCEEDED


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
    with Agent(builder) as first, Agent(builder) as second:
        first_dir = Path(first.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        second_dir = Path(second.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        assert first_dir.parent == second_dir.parent == EnvConfigBuilder.HOME_CACHE / "clits"
        assert first_dir != second_dir
        assert first.cfg is not second.cfg
        first_round = first.arun(AgentContext(), "1")
        second_round = second.run(AgentContext(), "2")
        list(first_round.getTurnsIter())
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


@pytest.mark.integration
def test_construction_rejects_socket_path_over_byte_limit_and_rolls_back(builder, monkeypatch):
    home = EnvConfigBuilder.HOME / ("界" * 24)
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    with pytest.raises(ValueError, match="CLI tool socket path is too long"):
        Agent(builder.clits.add(Submit))
    assert list((home / "cache" / "clits").iterdir()) == []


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


@pytest.mark.integration
def test_construction_failure_reclaims_socket_dir_and_workspace(builder, monkeypatch):
    resources = []

    def fail(config):
        resources.extend((Path(config.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"]), config.env.workspace))
        raise RuntimeError("create Harness failed")

    monkeypatch.setattr(Factory, "createHarness", staticmethod(fail))
    with pytest.raises(RuntimeError):
        Agent(builder.clits.add(Submit))
    assert len(resources) == 2 and all(not path.exists() for path in resources)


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

        def stop(self, cancel=False):
            assert self.queue is inbox
            return super().stop(cancel=cancel)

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
def test_close_retries_failed_socket_directory_removal(builder, monkeypatch):
    instances = []

    class Unstarted(Submit):
        def hookInit(self):
            instances.append(ref(self))

        def stop(self, cancel=False):
            pytest.fail("A tool that never started has no IPC service to stop")

    agent = Agent(builder.clits.add(Unstarted))
    workspace = agent.cfg.env.workspace
    socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
    rmtree = shutil.rmtree

    def fail_once(path, *args, **kwargs):
        if path == socket_dir:
            monkeypatch.setattr(shutil, "rmtree", rmtree)
            raise OSError("socket directory busy")
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_once)
    try:
        with pytest.raises(OSError):
            agent.close()
        assert socket_dir.exists() and workspace.exists()
        assert instances[0]() is not None
        with pytest.raises(RuntimeError):
            agent.run(AgentContext(), "1")
    finally:
        agent.close()
    assert not socket_dir.exists() and not workspace.exists()
    assert instances[0]() is None
