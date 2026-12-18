"""Agent lifecycle against a product-family test double."""

from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, CliTool, Compaction, EnvConfigBuilder, File,
    ModelSpec, Prompt, ProviderSpec, Reasoning, ReasoningState, Status, SubagentToolCall,
)
import agentrig.agent as agent_module
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer, HarnessState
import agentrig.harness as products


pytestmark = pytest.mark.integration


class ProductContext(HarnessContext):
    def __init__(self, *, prompt=None, turns=(), error=None):
        self.prompt = prompt
        self.turns = list(turns)
        self.error = error


class Serializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext(prompt=context.turns[-1] if context.turns else None)

    def deserialize(self, target, source):
        target.turns.extend(source.turns)
        if source.error is not None:
            raise source.error
        return None, source.turns or None

    def tokenUsage(self, context, unit):
        return 7


class Product(Harness):
    def run(self, execution, hctx, emit):
        emit(ProductContext(turns=[Answer("reply")]))
        return Status.SUCCEEDED


class Factory(HarnessFactory):
    name = "test-product"

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        pass

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False):
        pass

    @classmethod
    def canExecuteCommands(cls, builder):
        return True

    @classmethod
    def getHarness(cls, config):
        return Product(config, Serializer())


@pytest.fixture
def builder(monkeypatch):
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    # CLI sockets include the cache path and must fit in a Unix socket address.
    with TemporaryDirectory(prefix="arig-", dir="/tmp") as directory:
        home = Path(directory)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
        yield AgentConfigBuilder().harness.name(Factory.name)


@pytest.fixture
def agent(builder):
    with Agent(builder) as instance:
        yield instance


def test_event_readers_replay_interleaved_sessions_through_main_failure(agent, monkeypatch):
    first_read, finish = Event(), Event()
    context, prompt = AgentContext(), Prompt("new")
    child_answer = Answer("child output")
    receipt = SubagentToolCall(
        call_id="delegate", session_id="child", status=Status.SUCCEEDED, agent_type="worker",
        description="Delegate work", prompt="Do the work", output=child_answer.content,
    )
    reasoning = Reasoning(ReasoningState.FULL, "partial reasoning")
    prefix = Answer("partial answer")

    def run(self, execution, hctx, emit):
        if not first_read.wait(10):
            return Status.TIMEOUT
        emit(ProductContext(turns=[child_answer]), session_id=receipt.session_id)
        emit(ProductContext(turns=[receipt]))
        if not finish.wait(10):
            return Status.TIMEOUT
        emit(ProductContext(turns=[reasoning, prefix], error=ValueError("invalid fragment tail")))
        return Status.SUCCEEDED

    streams = [[], []]
    child_seen = [Event(), Event()]
    joining = Event()
    joined = []

    def observe(events, caught_up):
        for event in result.getEventIter():
            events.append(event)
            if event.status is Status.RUNNING and event.session_id is None:
                first_read.set()
            if event.status is Status.SUCCEEDED and event.session_id == "child":
                caught_up.set()

    def wait_for_result():
        joining.set()
        joined.append(result.join())

    early, late = [Thread(target=observe, args=pair, daemon=True) for pair in zip(streams, child_seen)]
    waiter = Thread(target=wait_for_result, daemon=True)
    with monkeypatch.context() as fault:
        fault.setattr(Product, "run", run)
        result = agent.arun(context, prompt)
        early.start()
        waiter.start()
        try:
            assert child_seen[0].wait(3)
            late.start()
            assert child_seen[1].wait(3) and joining.wait(3)
            assert result.status is Status.RUNNING
            for thread in (early, late, waiter):
                thread.join(0.1)
                assert thread.is_alive()
        finally:
            first_read.set()
            finish.set()
            for thread in (early, late, waiter):
                if thread.ident is not None:
                    thread.join(5)

    assert all(not thread.is_alive() for thread in (early, late, waiter))
    assert joined == [result]
    assert result.status is Status.FAILED
    terminal = result.events[-1]
    assert terminal.status is Status.FAILED and terminal.session_id is None
    published = [id(event) for event in result.events]
    for events in streams:
        assert [id(event) for event in events] == published

    assert context.turns == [prompt, receipt, reasoning, prefix]
    assert [id(turn) for turn in result.getTurns()] == [id(turn) for turn in context.turns]

    assert agent.run(context, "retry").status is Status.SUCCEEDED


@pytest.mark.parametrize("entry", ["run", "arun"])
def test_context_and_agent_reentry_are_rejected_until_completion(builder, monkeypatch, entry):
    started, release = Event(), Event()
    original = Product.run
    prompt = Prompt("first")

    def run(self, execution, hctx, emit):
        if hctx.prompt is prompt:
            started.set()
            if not release.wait(5):
                return Status.TIMEOUT
        return original(self, execution, hctx, emit)

    monkeypatch.setattr(Product, "run", run)
    with Agent(builder) as first, Agent(builder) as second:
        context = AgentContext()
        results = []
        worker = Thread(target=lambda: results.append(getattr(first, entry)(context, prompt)), daemon=True)
        worker.start()
        try:
            assert started.wait(3)
            if entry == "arun":
                worker.join(3)
                assert not worker.is_alive() and results[0].status is Status.RUNNING
                pending = results[0].getTurns()
                assert pending == []
            for submit in (second.run, second.arun):
                with pytest.raises(RuntimeError):
                    submit(context, "same context")
            with pytest.raises(RuntimeError):
                first.arun(AgentContext(), "same agent")
            with pytest.raises(RuntimeError):
                first.tokenUsage(AgentContext())
            with pytest.raises(RuntimeError):
                second.tokenUsage(context)
            with pytest.raises(RuntimeError):
                context.fork()
            with pytest.raises(RuntimeError):
                first.close()
            assert second.run(AgentContext(), "independent").status is Status.SUCCEEDED
        finally:
            release.set()
            worker.join(5)
            if results:
                results[0].join()
        assert not worker.is_alive() and results[0].status is Status.SUCCEEDED
        if entry == "arun":
            assert pending == []
            assert results[0].getTurns()[0] is prompt
        assert second.run(context, "handoff").status is Status.SUCCEEDED


def test_input_validation_precedes_append_and_releases_context(agent):
    existing = Prompt("old")
    context = AgentContext(turns=[existing])
    for bad_prompt in (existing, object(), ("old tuple", []), [set()]):
        with pytest.raises(ValueError):
            agent.run(context, bad_prompt)
        assert context.turns == [existing]
    with context.lock:
        with pytest.raises(RuntimeError):
            agent.arun(context, "locked")
    assert agent.run(context, "recovered").status is Status.SUCCEEDED


def test_arun_preserves_input_order_and_does_not_grant_file_access(agent, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    attachment = tmp_path / "figure.png"
    attachment.touch()
    context = AgentContext()
    context.persist.skills["review"] = ("review guidance", "inline guidance")
    grants = agent.cfg.env.paths
    result = agent.arun(context, ["before", Path("figure.png"), {"review"}, "after"]).join()

    assert result.status is Status.SUCCEEDED
    prompt = context.turns[0]
    assert result.getTurns()[0] is prompt
    before, material, skills, after = prompt.content
    assert isinstance(material, File) and material.path == attachment.resolve()
    assert (before, skills, after) == ("before", {"review"}, "after")
    assert agent.cfg.env.paths == grants


@pytest.mark.parametrize("entry", ["run", "arun"])
@pytest.mark.parametrize("field", ["id", "replaces_through"], ids=["duplicate-id", "invalid-compaction"])
def test_run_rejects_caller_edited_history_without_mutation(agent, entry, field):
    old_prompt = Prompt("old")
    summary = Compaction("summary", old_prompt.id)
    context = AgentContext(turns=[old_prompt, summary])
    valid_value = getattr(summary, field)
    setattr(summary, field, old_prompt.id if field == "id" else "missing-turn")
    before = [turn.toJson() for turn in context.turns]

    with pytest.raises(ValueError):
        getattr(agent, entry)(context, "new prompt")

    assert context.turns == [old_prompt, summary]
    assert [turn.toJson() for turn in context.turns] == before
    setattr(summary, field, valid_value)
    assert agent.run(context, "recovered").status is Status.SUCCEEDED


def test_native_run_rejects_compaction_without_replaying_history(tmp_path, monkeypatch):
    api_format = ApiFormat.OPENAI_COMPATIBLE
    model = ModelSpec("test", api_format, "mock-model")
    provider = ProviderSpec("test", api_format, "https://example.test/v1", "test-key")
    builder = AgentConfigBuilder().harness.name("native").env.workspace(tmp_path)
    builder.provider.provider(provider).provider.model(model)
    attachment = tmp_path / "no-longer-present.txt"
    attachment.touch()
    prompt = Prompt(["start", attachment])
    attachment.unlink()
    context = AgentContext(turns=[prompt, Compaction("summary", prompt.id)])
    original_turns = tuple(context.turns)
    next_prompt = Prompt("continue")

    commands = []

    def unexpected_execution(*args, **kwargs):
        commands.append(args)
        raise RuntimeError("unsupported history reached execution")

    with Agent(builder) as native:
        monkeypatch.setattr(native.exe, "execute", unexpected_execution)
        result = native.run(context, next_prompt)

    assert result.status is Status.UNSUPPORTED
    assert not commands
    assert tuple(context.turns) == original_turns


@pytest.mark.parametrize("error, expected", [
    (NotImplementedError(), Status.UNSUPPORTED),
    (NotImplementedError(Status.UNSUPPORTED_IMAGE), Status.UNSUPPORTED_IMAGE),
    (NotImplementedError(Status.UNSUPPORTED_PDF), Status.UNSUPPORTED_PDF),
    (NotImplementedError(Status.FAILED), Status.UNSUPPORTED),
    (ValueError(), Status.FAILED),
])
def test_projection_failure_leaves_history_reusable(agent, monkeypatch, error, expected):
    existing = Prompt("old")
    context = AgentContext(turns=[existing])
    prompt = Prompt("new prompt")

    def fail(self, actx, workspace):
        raise error

    with monkeypatch.context() as fault:
        fault.setattr(Serializer, "serialize", fail)
        if isinstance(error, NotImplementedError):
            assert agent.tokenUsage(context) is None
        result = agent.run(context, prompt)
    assert result.status is expected
    assert result.events[-1].status is expected and result.getTurns() == []
    assert context.turns == [existing]
    retry = agent.run(context, prompt)
    assert retry.status is Status.SUCCEEDED
    assert context.turns[1] is prompt


@pytest.mark.parametrize("status", [Status.UNSUPPORTED_IMAGE, Status.UNSUPPORTED_PDF])
def test_product_modal_terminal_passes_through_harness_to_agent(agent, monkeypatch, status):
    monkeypatch.setattr(Product, "run", lambda self, execution, hctx, emit: status)
    context = AgentContext()
    result = agent.arun(context, "input").join()
    assert result.status is status and result.status.base() is Status.UNSUPPORTED
    assert result.events[-1].status is status and context.turns == []
    assert agent._harness.state is HarnessState.READY


@pytest.mark.parametrize("with_child", [False, True], ids=["no-output", "child-only"])
def test_round_without_main_output_ends_stream_and_discards_prompt(agent, monkeypatch, with_child):
    child_answer = Answer("child output")
    prior = Prompt("old")
    context = AgentContext(turns=[prior])

    def run(self, execution, hctx, emit):
        if with_child:
            emit(ProductContext(turns=[child_answer]), session_id="child")
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "run", run)
    result = agent.arun(context, "new")
    observed = Queue()
    reader = Thread(target=lambda: observed.put(list(result.getEventIter())), daemon=True)
    reader.start()
    events = observed.get(timeout=5)
    assert result.status is Status.SUCCEEDED and context.turns == [prior]
    assert result.getTurns() == []
    expected = [(Status.RUNNING, None)]
    if with_child:
        expected.extend([(Status.RUNNING, "child"), (Status.UPDATED, "child")])
        child_turn, = result.getTurns("child")
        update, = (event for event in events if event.status is Status.UPDATED)
        assert update.turn is child_turn is result.subagent_ctxs["child"].turns[0] is child_answer
        assert result.getTurns("missing") == []
    assert [(event.status, event.session_id) for event in events] == [*expected, (Status.SUCCEEDED, None)]
    assert events[-1].turn is None


@pytest.mark.parametrize("error, expected, with_output, background", [
    (RuntimeError(), Status.FAILED, False, False),
    (SystemExit(), Status.FAILED_EARLY_EXIT, True, False),
    (SystemExit(None), Status.FAILED_EARLY_EXIT, False, False),
    (SystemExit(0), Status.FAILED_EARLY_EXIT, False, True),
    (SystemExit(1), Status.FAILED, False, False),
    (SystemExit(2), Status.FAILED, False, False),
    (SystemExit(130), Status.FAILED, False, False),
    (SystemExit("exit"), Status.FAILED, False, False),
    (KeyboardInterrupt(), Status.CANCELLED_INTERRUPT, True, True),
])
def test_worker_exception_publishes_status_and_leaves_context_reusable(agent, monkeypatch, error, expected, with_output, background):
    old, prompt, answer = Prompt("old"), Prompt("new"), Answer("partial")
    context = AgentContext(turns=[old])

    def run(self, execution, hctx, emit):
        if with_output:
            emit(ProductContext(turns=[answer]))
        raise error

    with monkeypatch.context() as fault:
        fault.setattr(Product, "run", run)
        result = agent.arun(context, prompt).join() if background else agent.run(context, prompt)
    assert result.status is expected
    preserved = [prompt, answer] if with_output else []
    assert context.turns == [old, *preserved]
    snapshot = result.getTurns()
    assert snapshot == preserved
    if with_output:
        submitted, partial = snapshot
        assert submitted is context.turns[1] is prompt
        assert partial is context.turns[2] is answer
    assert agent.run(context, Prompt("retry") if with_output else prompt).status is Status.SUCCEEDED
    assert snapshot == preserved
    snapshot.clear()
    assert result.getTurns() == preserved


class Report(CliTool):
    name = "report"
    desc = "Submit a report."

    def schema(self):
        return {"type": "object", "properties": {"ready": {"type": "boolean"}}}


@pytest.fixture
def cli_builder(builder):
    return builder.clits.add(Report)


@pytest.mark.parametrize("invalid", ["history", "persist", "skills"])
def test_cli_token_usage_rejects_invalid_context_without_leaking_skill(cli_builder, invalid):
    prompt = Prompt("old")
    summary = Compaction("summary", prompt.id)
    context = AgentContext(turns=[prompt, summary])
    context.persist.skills["local"] = ("local entry", "body")
    before = context.toJson()
    target, field, bad_value = {
        "history": (summary, "replaces_through", "missing-turn"),
        "persist": (context, "persist", None),
        "skills": (context.persist, "skills", None),
    }[invalid]
    valid_value = getattr(target, field)
    setattr(target, field, bad_value)

    with Agent(cli_builder) as instance:
        with pytest.raises(ValueError):
            instance.tokenUsage(context)
        assert getattr(target, field) == bad_value
        setattr(target, field, valid_value)
        assert context.toJson() == before
        assert instance.tokenUsage(context) == 7
        assert context.toJson() == before


def test_cli_reader_can_subscribe_before_tool_registration(cli_builder, monkeypatch):
    starting, allow_start = Event(), Event()
    running, finish = Event(), Event()
    subscribed = Event()
    answers = Queue()
    start = Report.start

    def delayed_start(self, socket_path):
        starting.set()
        if not allow_start.wait(5):
            raise TimeoutError("test did not release tool startup")
        return start(self, socket_path)

    def run(self, execution, hctx, emit):
        running.set()
        return Status.FAILED if finish.wait(5) else Status.TIMEOUT

    monkeypatch.setattr(Report, "start", delayed_start)
    monkeypatch.setattr(Product, "run", run)
    with Agent(cli_builder) as agent:
        result = agent.arun(AgentContext(), "report")
        reader = None
        try:
            assert starting.wait(3)
            assert Report.name not in result.clits
            stream = result.getClitsIter(Report.name)

            def observe():
                subscribed.set()
                for answer in stream:
                    answers.put(answer)

            reader = Thread(target=observe, daemon=True)
            reader.start()
            assert subscribed.wait(3)
            allow_start.set()
            assert running.wait(3)
            reply = agent.exe.execute(["AGENTRIG_TOOL", Report.name, '{"ready":true}'], timeout=5)
            assert reply.status is Status.SUCCEEDED
            answer = answers.get(timeout=3)
            record = Report.fetch(result)
            assert answer == {"ready": True}
            assert answer is record.answers[0]
            assert result.status is Status.RUNNING
        finally:
            allow_start.set()
            finish.set()
            result.join()
            if reader is not None:
                reader.join(5)

        assert not reader.is_alive()
        assert answers.empty()
        assert result.status is Status.FAILED


@pytest.mark.parametrize("entry", ["run", "arun", "tokenUsage"], ids=["projection-failure", "cancel", "usage-failure"])
def test_cli_skill_conflict_and_cleanup_after_aborted_round(cli_builder, monkeypatch, entry):
    skill_name = "agentrig-cli-tools"
    context = AgentContext(turns=[Prompt("old")])
    context.persist.skills["local"] = ("local entry", "body")
    before = context.toJson()
    context.persist.skills[skill_name] = ("caller entry", "body")
    with_conflict = context.toJson()
    prompt = Prompt("new")
    projections = []
    running = Event()

    def serialize(self, actx, workspace):
        projections.append(actx.persist.skills[skill_name])
        if entry != "arun":
            raise NotImplementedError
        return ProductContext()

    def run(self, execution, hctx, emit):
        running.set()
        return Status.CANCELLED if execution.waitForCancellation(timeout=5) else Status.TIMEOUT

    with Agent(cli_builder) as instance:
        operation = getattr(instance, entry)
        args = (context,) if entry == "tokenUsage" else (context, prompt)
        with monkeypatch.context() as fault:
            fault.setattr(Serializer, "serialize", serialize)
            fault.setattr(Product, "run", run)
            with pytest.raises(ValueError):
                operation(*args)
            assert context.toJson() == with_conflict
            assert not projections
            del context.persist.skills[skill_name]

            observed = operation(*args)
            if entry == "arun":
                try:
                    assert running.wait(3)
                finally:
                    instance.cancel()
                    observed.join()
                assert observed.status is Status.CANCELLED
            elif entry == "run":
                assert observed.status is Status.UNSUPPORTED
            else:
                assert observed is None

        assert len(projections) == 1
        assert context.toJson() == before
        socket_dir = Path(instance.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
        assert not list(socket_dir.iterdir())
        assert instance.run(context, prompt).status is Status.SUCCEEDED
    assert not socket_dir.exists()


def test_construction_failure_releases_harness_and_workspace(builder, monkeypatch):
    created = []
    create = Factory.getHarness

    def create_product(config):
        harness = create(config)
        created.append((harness, config.env.workspace))
        return harness

    def fail_execution(config):
        assert config.env.workspace.is_dir()
        raise RuntimeError

    monkeypatch.setattr(Factory, "getHarness", create_product)
    monkeypatch.setattr(agent_module, "Execution", fail_execution)
    with pytest.raises(RuntimeError):
        Agent(builder)
    (harness, workspace), = created
    assert harness.state is HarnessState.CLOSED
    assert not workspace.exists()


def test_close_retries_failed_release_without_releasing_dependencies(agent, monkeypatch):
    workspace = agent.cfg.env.workspace

    def fail_close(self):
        raise OSError

    with monkeypatch.context() as fault:
        fault.setattr(Product, "close", fail_close)
        with pytest.raises(OSError):
            agent.close()
        assert workspace.is_dir()
        with pytest.raises(RuntimeError):
            agent.run(AgentContext(), "no")

    agent.close()
    agent.close()
    assert not workspace.exists()
