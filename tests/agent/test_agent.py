"""Agent lifecycle against a product-family test double."""

from contextlib import closing
from pathlib import Path
from threading import Event, Thread

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, Compaction, EnvConfigBuilder,
    ModelSpec, Prompt, ProviderSpec, Status,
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
    def _run(self, execution, context, result, on_turn=None):
        if on_turn is not None:
            on_turn(Answer(self.cfg.env.getEnv().get("TEST_VALUE", "")))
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
    def createHarness(cls, config):
        return Product(config, Serializer())


@pytest.fixture
def builder(tmp_path, monkeypatch):
    monkeypatch.setattr(products, "TestFactory", Factory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "TestFactory"])
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "cache")
    return AgentConfigBuilder().harness.name(Factory.name)


@pytest.fixture
def agent(builder):
    with Agent(builder) as instance:
        yield instance


def test_run_result_shares_turns_and_keeps_its_round_boundary(agent):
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
    assert len(first.turns) == 2 and first.turns[1].content == "edited"
    assert agent.tokenUsage(context) == 7


def test_background_run_delivers_independent_turn_and_event_readers(agent, monkeypatch):
    delivered, release, read_live = Event(), Event(), Event()
    answer = Answer("first")

    def run(self, execution, candidate, result, on_turn=None):
        on_turn(answer)
        delivered.set()
        assert release.wait(5)
        on_turn(Answer("second"))
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    context = AgentContext()
    result = agent.arun(context, "prompt")
    seen = []

    def observe():
        with closing(result.getTurnsIter()) as early:
            next(early)
        for reader in (result.getTurnsIter(), result.getTurnsIter()):
            seen.append((next(reader), next(reader), reader))
        read_live.set()

    observer = Thread(target=observe, daemon=True)
    observer.start()
    try:
        assert delivered.wait(3) and read_live.wait(3)
        assert result.status is Status.RUNNING
        assert all(turn is answer for _, turn, _ in seen)
        assert seen[0][0] is seen[1][0]
        events_a, events_b = result.getEventIter(), result.getEventIter()
        assert next(events_a) == next(events_b) == (Status.RUNNING, None)
        assert (Status.UPDATED, None) in result.events
    finally:
        release.set()
        observer.join(5)
        final_turns = list(result.getTurnsIter())

    assert result.status is Status.SUCCEEDED
    assert len(final_turns) == len(context.turns) == 3
    assert all(turn is recorded for turn, recorded in zip(final_turns, context.turns))
    for _, _, reader in seen:
        remaining, = reader
        assert remaining is final_turns[-1]
    assert result.events[-1] == (Status.SUCCEEDED, None)
    assert [next(events_a) for _ in result.events[1:]] == result.events[1:]
    assert [next(events_b) for _ in result.events[1:]] == result.events[1:]

    events_a.close()
    events_b.close()


@pytest.mark.parametrize("entry", ["run", "arun"])
def test_context_and_agent_reentry_are_rejected_until_completion(builder, monkeypatch, entry):
    started, release = Event(), Event()
    original = Product._run

    def run(self, execution, candidate, result, on_turn=None):
        if self is blocked_product:
            started.set()
            assert release.wait(5)
        return original(self, execution, candidate, result, on_turn)

    create = Factory.createHarness
    instances = []

    def create_product(config):
        product = create(config)
        instances.append(product)
        return product

    monkeypatch.setattr(Factory, "createHarness", create_product)
    monkeypatch.setattr(Product, "_run", run)
    with Agent(builder) as first, Agent(builder) as second:
        blocked_product = instances[0]
        context = AgentContext()
        results = []
        worker = Thread(target=lambda: results.append(getattr(first, entry)(context, "first")), daemon=True)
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


def test_context_persistence_is_independent_of_agent_lifecycle(tmp_path, agent):
    ctx_dir = tmp_path / "contexts"
    context = AgentContext()
    result = agent.run(context, "save this")
    context.save(ctx_dir)
    agent.close()
    assert AgentContext.load(context.id, ctx_dir).toJson() == context.toJson()
    assert list(result.getTurnsIter()) == context.turns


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
    assert list(result.getTurnsIter()) == []
    assert context.toJson() == before


@pytest.mark.parametrize("error, expected", [(NotImplementedError, Status.UNSUPPORTED), (ValueError, Status.FAILED)])
def test_projection_failure_leaves_history_reusable(agent, monkeypatch, error, expected):
    existing = Prompt("old")
    context = AgentContext(turns=[existing])

    def fail(self, candidate, workspace):
        raise error

    with monkeypatch.context() as fault:
        fault.setattr(Serializer, "serialize", fail)
        result = agent.run(context, "new prompt")
    assert result.status is expected
    assert list(result.getTurnsIter()) == [] and context.turns == [existing]
    assert result.events[-1] == (expected, None)
    assert agent.run(context, "retry").status is Status.SUCCEEDED


@pytest.mark.parametrize("case", ["type", "content", "history_id", "prompt_id", "missing_reference"])
def test_invalid_harness_output_does_not_record_prompt(agent, monkeypatch, case):
    existing, prompt = Prompt("old"), Prompt("new")
    context = AgentContext(turns=[existing])

    def run(self, execution, product, result, on_turn=None):
        if case == "type":
            item = object()
        elif case == "content":
            item = Answer("invalid")
            item.content = object()
        elif case == "missing_reference":
            item = Compaction("summary", "missing")
        else:
            item = Answer("collision", id=existing.id if case == "history_id" else prompt.id)
        on_turn(item)
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    result = agent.run(context, prompt)
    assert result.status is Status.FAILED
    assert list(result.getTurnsIter()) == [] and context.turns == [existing]


@pytest.mark.parametrize("case", ["zero_output", "partial", "duplicate", "fatal"])
def test_runtime_error_preserves_only_verified_turns(agent, monkeypatch, case):
    old, prompt, answer = Prompt("old"), Prompt("new"), Answer("partial")
    context = AgentContext(turns=[old])

    def run(self, execution, product, result, on_turn=None):
        if case != "zero_output":
            on_turn(answer)
        if case == "duplicate":
            on_turn(answer)
            return Status.SUCCEEDED
        if case == "fatal":
            raise SystemExit
        raise RuntimeError

    with monkeypatch.context() as fault:
        fault.setattr(Product, "_run", run)
        if case == "fatal":
            with pytest.raises(SystemExit):
                agent.run(context, prompt)
        else:
            result = agent.run(context, prompt)
            assert result.status is Status.FAILED
            assert list(result.getTurnsIter()) == context.turns[1:]

    assert context.turns == ([old] if case == "zero_output" else [old, prompt, answer])
    assert agent.run(context, "retry").status is Status.SUCCEEDED


@pytest.mark.parametrize("include_answer", [False, True], ids=["current-prompt", "earlier-answer"])
def test_compaction_can_reference_a_turn_from_the_current_run(agent, monkeypatch, include_answer):
    prompt = Prompt("prompt")
    earlier = [Answer("answer")] if include_answer else []
    summary = Compaction("summary", (earlier[0] if earlier else prompt).id)

    def run(self, execution, product, result, on_turn=None):
        for turn in [*earlier, summary]:
            on_turn(turn)
        return Status.SUCCEEDED

    monkeypatch.setattr(Product, "_run", run)
    context = AgentContext()
    result = agent.run(context, prompt)
    assert result.status is Status.SUCCEEDED
    assert list(result.getTurnsIter()) == context.turns == [prompt, *earlier, summary]
    context.validate()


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
