"""Agent lifecycle against a product-family test double."""

from contextlib import closing
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, CliTool, Compaction, EnvConfigBuilder,
    ModelSpec, Prompt, ProviderSpec, Reasoning, ReasoningState, Status,
)
import agentrig.agent as agent_module
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer, HarnessState
import agentrig.harness as products


pytestmark = pytest.mark.integration


class ProductContext(HarnessContext):
    pass


class Serializer(HarnessSerializer):
    def serialize(self, context, workspace):
        return ProductContext()

    def deserialize(self, target, source):
        return None, None

    def tokenUsage(self, context, unit):
        return 7


class Product(Harness):
    @staticmethod
    def deliver(context, on_turn, turn):
        context.turns.append(turn)
        if on_turn is not None:
            on_turn(turn)

    def _run(self, execution, actx, hctx, result, on_turn=None):
        self.deliver(actx, on_turn, Answer(self.cfg.env.getEnv().get("TEST_VALUE", "reply")))
        return Status.SUCCEEDED


class Factory(HarnessFactory):
    name = "test-product"

    @classmethod
    def validate(cls, builder):
        pass

    @classmethod
    def default(cls, builder):
        pass

    @classmethod
    def canExecuteCommands(cls, builder):
        return True

    @classmethod
    def createHarness(cls, config):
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


def test_run_result_survives_later_round_and_agent_close(agent, tmp_path):
    context = AgentContext()
    agent.cfg.env.setEnv("TEST_VALUE", "first")
    first = agent.run(context, ("hello", ["relative.txt"]))
    assert first.status is Status.SUCCEEDED
    prompt, answer = first.turns
    assert isinstance(prompt, Prompt) and prompt.files == [Path("relative.txt")]
    assert isinstance(answer, Answer) and answer.content == "first"
    assert prompt is context.turns[0] and answer is context.turns[1]

    agent.cfg.env.setEnv("TEST_VALUE", "second")
    second = agent.run(context, "again")
    assert second.status is Status.SUCCEEDED
    next_prompt, next_answer = second.turns
    assert next_prompt is context.turns[2] and next_answer is context.turns[3]
    assert next_answer.content == "second"
    answer.content = "edited"
    assert agent.tokenUsage(context) == 7
    context.save(tmp_path)
    agent.close()
    assert AgentContext.load(context.id, tmp_path).toJson() == context.toJson()
    original_prompt, original_answer = first.getTurnsIter()
    assert original_prompt is prompt and original_answer is answer
    assert original_answer.content == "edited"


def test_background_failure_keeps_first_reasoning_and_wakes_independent_readers(agent, monkeypatch):
    release = Event()
    projected, emit = Event(), Event()
    reasoning = Reasoning(ReasoningState.FULL, "first")
    prompt = Prompt("prompt")
    context = AgentContext()

    def run(self, execution, actx, hctx, result, on_turn=None):
        assert actx is context
        assert actx.turns[-1] is prompt
        projected.set()
        assert emit.wait(5)
        self.deliver(actx, on_turn, reasoning)
        assert release.wait(5)
        raise RuntimeError

    monkeypatch.setattr(Product, "_run", run)
    result = agent.arun(context, prompt)
    observed = Queue()

    def observe(reader):
        for turn in reader:
            observed.put((reader, turn))

    readers = [result.getTurnsIter(), result.getTurnsIter()]
    observers = [Thread(target=observe, args=(reader,), daemon=True) for reader in readers]
    for observer in observers:
        observer.start()
    try:
        assert projected.wait(3)
        assert not result.turns
        assert result.events == [(Status.RUNNING, None)]
        emit.set()
        received = {reader: [] for reader in readers}
        for _ in range(4):
            reader, turn = observed.get(timeout=3)
            received[reader].append(turn)
        assert result.events == [(Status.RUNNING, None), (Status.UPDATED, None)]
        assert result.status is Status.RUNNING
        for turns in received.values():
            first, second = turns
            assert first is prompt and second is reasoning
        with closing(result.getTurnsIter()) as early_reader:
            assert next(early_reader) is prompt
        assert not agent.exe.cancellationRequested()
    finally:
        emit.set()
        release.set()
        for observer in observers:
            observer.join(5)

    assert all(not observer.is_alive() for observer in observers)
    assert observed.empty()
    assert result.status is Status.FAILED
    assert result.events == [(Status.RUNNING, None), (Status.UPDATED, None), (Status.FAILED, None)]
    first, second = context.turns
    assert first is prompt and second is reasoning


@pytest.mark.parametrize("entry", ["run", "arun"])
def test_context_and_agent_reentry_are_rejected_until_completion(builder, monkeypatch, entry):
    started, release = Event(), Event()
    original = Product._run
    prompt = Prompt("first")

    def run(self, execution, actx, hctx, result, on_turn=None):
        if actx.turns[-1] is prompt:
            started.set()
            assert release.wait(5)
        return original(self, execution, actx, hctx, result, on_turn)

    monkeypatch.setattr(Product, "_run", run)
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
                list(results[0].getTurnsIter())
        assert not worker.is_alive() and results[0].status is Status.SUCCEEDED
        assert second.run(context, "handoff").status is Status.SUCCEEDED


def test_input_validation_precedes_append_and_releases_context(agent):
    existing = Prompt("old")
    context = AgentContext(turns=[existing])
    for bad_prompt in (existing, object()):
        with pytest.raises(ValueError):
            agent.run(context, bad_prompt)
        assert context.turns == [existing]
    with context.lock:
        with pytest.raises(RuntimeError):
            agent.arun(context, "locked")
    assert agent.run(context, "recovered").status is Status.SUCCEEDED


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
    builder.provider.providers([provider]).provider.model(model)
    prompt = Prompt("start", ["no-longer-present.txt"])
    context = AgentContext(turns=[prompt, Compaction("summary", prompt.id)])
    original_turns = tuple(context.turns)
    next_prompt = Prompt("continue")

    def unexpected_execution(*args, **kwargs):
        pytest.fail("unsupported history reached execution")

    with Agent(builder) as native:
        monkeypatch.setattr(native.exe, "execute", unexpected_execution)
        result = native.run(context, next_prompt)

    assert result.status is Status.UNSUPPORTED
    assert list(result.getTurnsIter()) == []
    assert tuple(context.turns) == original_turns


@pytest.mark.parametrize("error, expected", [(NotImplementedError, Status.UNSUPPORTED), (ValueError, Status.FAILED)])
def test_projection_failure_leaves_history_reusable(agent, monkeypatch, error, expected):
    existing = Prompt("old")
    context = AgentContext(turns=[existing])
    prompt = Prompt("new prompt")

    def fail(self, actx, workspace):
        raise error

    with monkeypatch.context() as fault:
        fault.setattr(Serializer, "serialize", fail)
        result = agent.run(context, prompt)
    assert result.status is expected
    assert list(result.getTurnsIter()) == [] and context.turns == [existing]
    assert result.events[-1] == (expected, None)
    retry = agent.run(context, prompt)
    assert retry.status is Status.SUCCEEDED
    assert retry.turns[0] is context.turns[1] is prompt


def test_child_reader_finishes_before_main_and_child_output_does_not_keep_prompt(agent, monkeypatch):
    child_answer = Answer("child output")
    emit, release = Event(), Event()
    prior, prompt = Prompt("old"), Prompt("new")
    context = AgentContext(turns=[prior])

    def run(self, execution, actx, hctx, result, on_turn=None):
        assert emit.wait(5)
        child = AgentContext()
        result.subagent_ctxs["child"] = child
        result._publish(Status.RUNNING, "child")
        child.turns.append(child_answer)
        result._publish(Status.UPDATED, "child")
        result._publish(Status.SUCCEEDED, "child")
        result._publish(Status.UPDATED)
        assert release.wait(5)
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    result = agent.arun(context, prompt)
    child_read, main_read = Queue(), Queue()
    readers = (
        Thread(target=lambda: child_read.put(list(result.getTurnsIter("child"))), daemon=True),
        Thread(target=lambda: main_read.put(list(result.getTurnsIter())), daemon=True),
    )
    for reader in readers:
        reader.start()
    try:
        emit.set()
        turn, = child_read.get(timeout=3)
        assert turn is child_answer
        assert result.status is Status.RUNNING
        assert result.turns == [] and main_read.empty()
    finally:
        release.set()
        for reader in readers:
            reader.join(5)

    assert main_read.get_nowait() == []
    assert list(result.getTurnsIter("missing")) == []
    assert result.status is Status.SUCCEEDED and context.turns == [prior]


@pytest.mark.parametrize("case", ["not_written", "history", "prompt", "wrong_order", "duplicate"])
def test_invalid_harness_notification_preserves_observed_prefix(agent, monkeypatch, case):
    existing, prompt = Prompt("old"), Prompt("new")
    prefix, tail = Answer("prefix"), Answer("tail")
    context = AgentContext(turns=[existing])

    def run(self, execution, actx, hctx, result, on_turn=None):
        self.deliver(actx, on_turn, prefix)
        if case == "wrong_order":
            later = Answer("later")
            actx.turns.extend((tail, later))
            on_turn(later)
            on_turn(tail)
        else:
            on_turn({"not_written": tail, "history": existing, "prompt": prompt, "duplicate": prefix}[case])
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    result = agent.run(context, prompt)
    assert result.status is Status.FAILED
    submitted, kept = result.getTurnsIter()
    assert submitted is context.turns[1] is prompt
    assert kept is context.turns[2] is prefix
    assert result.events == [(Status.RUNNING, None), (Status.UPDATED, None), (Status.FAILED, None)]


@pytest.mark.parametrize("fatal", [False, True], ids=["no-output", "system-exit-after-output"])
def test_harness_exception_releases_context_for_retry(agent, monkeypatch, fatal):
    old, prompt, answer = Prompt("old"), Prompt("new"), Answer("partial")
    context = AgentContext(turns=[old])

    def run(self, execution, actx, hctx, result, on_turn=None):
        if fatal:
            self.deliver(actx, on_turn, answer)
            raise SystemExit
        raise RuntimeError

    with monkeypatch.context() as fault:
        fault.setattr(Product, "_run", run)
        if fatal:
            with pytest.raises(SystemExit):
                agent.run(context, prompt)
        else:
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            assert list(result.getTurnsIter()) == []
    if fatal:
        assert context.turns == [old, prompt, answer]
        prompt = Prompt("retry")
    else:
        assert context.turns == [old]
    assert agent.run(context, prompt).status is Status.SUCCEEDED


@pytest.mark.parametrize("include_answer", [False, True], ids=["current-prompt", "earlier-answer"])
def test_compaction_can_reference_a_turn_from_the_current_run(agent, monkeypatch, include_answer):
    prompt = Prompt("prompt")
    earlier = [Answer("answer")] if include_answer else []
    summary = Compaction("summary", (earlier[0] if earlier else prompt).id)

    def run(self, execution, actx, hctx, result, on_turn=None):
        for turn in (*earlier, summary):
            self.deliver(actx, on_turn, turn)
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    context = AgentContext()
    result = agent.run(context, prompt)
    assert result.status is Status.SUCCEEDED
    assert list(result.getTurnsIter()) == context.turns == [prompt, *earlier, summary]
    context.validate()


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
        assert allow_start.wait(5)
        return start(self, socket_path)

    def run(self, execution, actx, hctx, result, on_turn=None):
        running.set()
        assert finish.wait(5)
        return Status.FAILED

    monkeypatch.setattr(Report, "start", delayed_start)
    monkeypatch.setattr(Product, "_run", run)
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
            list(result.getTurnsIter())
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

    def run(self, execution, actx, hctx, result, on_turn=None):
        running.set()
        assert execution.waitForCancellation(timeout=5)
        return Status.CANCELLED

    with Agent(cli_builder) as instance:
        operation = getattr(instance, entry)
        args = (context,) if entry == "tokenUsage" else (context, prompt)
        with monkeypatch.context() as fault:
            fault.setattr(Serializer, "serialize", serialize)
            fault.setattr(Product, "_run", run)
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
                    turns = list(observed.getTurnsIter())
                assert turns == []
                assert observed.status is Status.CANCELLED
            elif entry == "run":
                assert observed.status is Status.UNSUPPORTED
                assert list(observed.getTurnsIter()) == []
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
    create = Factory.createHarness

    def create_product(config):
        harness = create(config)
        created.append((harness, config.env.workspace))
        return harness

    def fail_execution(config):
        assert config.env.workspace.is_dir()
        raise RuntimeError

    monkeypatch.setattr(Factory, "createHarness", create_product)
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
