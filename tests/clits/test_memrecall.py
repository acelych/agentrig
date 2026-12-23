"""End-to-end and boundary tests for the official MemoryRecall CLI example."""

import json

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat, BashToolCall, ModelSpec,
    Prompt, ProviderSpec, Status,
)
from agentrig.clits.examples.memrecall import MemoryRecallTool
from agentrig.harness import Harness, HarnessContext, HarnessFactory, HarnessSerializer
import agentrig.harness as products


pytestmark = pytest.mark.integration


class RoundResult:
    def __init__(self, token_usage=None):
        self.token_usage = token_usage


class MemoryProjection(HarnessContext):
    def __init__(self, prompt=None, turns=(), token_usage=None, instructions=()):
        self.prompt = prompt
        self.turns = list(turns)
        self.token_usage = token_usage
        self.instructions = list(instructions)


class MemorySerializer(HarnessSerializer):
    observed_instructions = []

    def serialize(self, context, workspace):
        self.observed_instructions.append(list(context.persist.instructions))
        return MemoryProjection(
            prompt=context.turns[-1], instructions=context.persist.instructions,
        )

    def deserialize(self, target, source):
        target.turns.extend(source.turns)
        return None, source.turns


class MemoryHarness(Harness):
    def run(self, execution, hctx, emit):
        prompt = hctx.prompt.content
        if prompt == "round-1":
            emit(MemoryProjection(turns=[
                BashToolCall(
                    "bash-round-1", Status.SUCCEEDED, "bwrap --ro-bind /src /dst",
                    "sandbox ready", "sandbox permission denied", exit_code=0,
                ),
                Answer("Round 1 completed"),
            ], token_usage=10))
            return Status.SUCCEEDED
        if prompt == "round-2":
            hctx.token_usage = 80
            emit(MemoryProjection(turns=[Answer("Round 2 completed")]))
            return Status.SUCCEEDED
        if prompt == "round-3":
            response = execution.execute([
                "AGENTRIG_TOOL", MemoryRecallTool.name,
                json.dumps({"query": "bwrap permission", "top_k": 1}, ensure_ascii=False),
            ])
            if response.status is not Status.SUCCEEDED:
                return response.status
            emit(MemoryProjection(turns=[Answer(response.stdout)]))
            return Status.SUCCEEDED
        if prompt == "round-4":
            emit(MemoryProjection(turns=[Answer("Round 4 completed")]))
            return Status.SUCCEEDED
        if isinstance(prompt, str) and prompt == "recall":
            response = execution.execute([
                "AGENTRIG_TOOL", MemoryRecallTool.name,
                json.dumps({"query": "bwrap 权限", "top_k": 2}, ensure_ascii=False),
            ])
            if response.status is not Status.SUCCEEDED:
                return response.status
            emit(MemoryProjection(turns=[Answer(response.stdout)]))
            return Status.SUCCEEDED
        emit(MemoryProjection(turns=[Answer("ordinary response")], token_usage=80))
        return Status.SUCCEEDED


class MemoryFactory(HarnessFactory):
    name = "memrecall-test"

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        pass

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False):
        pass

    @classmethod
    def getHarness(cls, config):
        return MemoryHarness(config, MemorySerializer())


def makeRecord(seq, text):
    return {
        "seq": seq,
        "archived_at": f"2026-12-22T01:30:0{seq}Z",
        "context_id": "old-context",
        "turns": [{"type": "answer", "id": f"turn-{seq}", "content": text}],
        "text": text,
    }


def test_path_modes_and_schema(cli_cfg, tmp_path):
    directory = tmp_path / "memories"
    tool = MemoryRecallTool(cli_cfg, directory)
    assert directory.is_dir() and tool.path.parent == directory and tool.path.suffix == ".jsonl"
    assert tool.path.is_file()

    existing = tmp_path / "history.jsonl"
    existing.write_text(json.dumps(makeRecord(4, "old")) + "\n", encoding="utf-8")
    before = existing.read_text(encoding="utf-8")
    reused = MemoryRecallTool(cli_cfg, existing)
    assert reused.path == existing
    assert existing.read_text(encoding="utf-8") == before
    assert reused.schema() == {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1},
            "top_k": {"type": "integer", "minimum": 1},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    assert reused.working_ratio == 0.30
    assert reused.recall_ratio == 0.30

    valid_ratio = MemoryRecallTool(cli_cfg, tmp_path / "ratio.jsonl", working_ratio=0.4, recall_ratio=0.6)
    assert valid_ratio.working_ratio == 0.4
    assert valid_ratio.recall_ratio == 0.6
    with pytest.raises(ValueError):
        MemoryRecallTool(cli_cfg, tmp_path / "bool-ratio.jsonl", working_ratio=True)
    with pytest.raises(ValueError):
        MemoryRecallTool(cli_cfg, tmp_path / "sum-ratio.jsonl", working_ratio=0.6, recall_ratio=0.5)

    target = tmp_path / "real-history.jsonl"
    target.write_text("", encoding="utf-8")
    symlink = tmp_path / "history-link.jsonl"
    symlink.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        MemoryRecallTool(cli_cfg, symlink)


def test_archive_is_token_triggered_and_keeps_complete_tool_round(cli_cfg, tmp_path):
    cli_cfg.provider.model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100)
    history = tmp_path / "history.jsonl"
    tool = MemoryRecallTool(cli_cfg, history, working_ratio=0.30, keep_recent_rounds=1)
    first_prompt = Prompt("old prompt")
    first_bash = BashToolCall("bash-1", Status.SUCCEEDED, "printf old", "old output", "", exit_code=0)
    first_answer = Answer("old answer")
    second_prompt = Prompt("new prompt")
    second_answer = Answer("new answer")
    context = AgentContext(turns=[first_prompt, first_bash, first_answer, second_prompt, second_answer])

    tool.hookOutRun(context, RoundResult(80), lambda: Status.SUCCEEDED)

    [line] = history.read_text(encoding="utf-8").splitlines()
    archived = json.loads(line)
    assert archived["seq"] == 1
    assert [turn["type"] for turn in archived["turns"]] == ["prompt", "bash", "answer"]
    assert "old prompt" in archived["text"]
    assert "command: printf old" in archived["text"]
    assert "stdout: old output" in archived["text"]
    assert first_prompt.id not in archived["text"]
    assert first_bash.id not in archived["text"]
    assert first_answer.id not in archived["text"]
    assert context.turns == [second_prompt, second_answer]


def test_default_1m_window_and_recall_budget_supports_english_and_chinese(cli_cfg, tmp_path):
    history = tmp_path / "history.jsonl"
    history.write_text(
        "\n".join(json.dumps(makeRecord(seq, text), ensure_ascii=False)
                  for seq, text in ((1, "bwrap sandbox permission error"), (2, "构建失败 权限拒绝"), (3, "unrelated database note")))
        + "\n",
        encoding="utf-8",
    )
    # No context_window on ModelSpec -> defaults to 1M (working budget = 300k tokens).
    tool = MemoryRecallTool(cli_cfg, history, keep_recent_rounds=1)
    assert tool._contextWindow() == 1_000_000
    context = AgentContext(turns=[Prompt("one"), Answer("one"), Prompt("two"), Answer("two")])
    tool.hookOutRun(context, RoundResult(999), lambda: Status.SUCCEEDED)
    assert len(context.turns) == 4

    # Exceeding 30% of default 1M window triggers archiving even without ModelSpec.context_window.
    tool.hookOutRun(context, RoundResult(400_000), lambda: Status.SUCCEEDED)
    assert [turn.content for turn in context.turns] == ["two", "two"]

    english = tool.hookReply({"query": "sandbox permission", "top_k": 1})
    chinese = tool.hookReply({"query": "构建失败", "top_k": 1})
    assert english["matches"][0]["seq"] == 1
    assert chinese["matches"][0]["seq"] == 2
    refreshed = tool.hookReply({"query": "sandbox", "top_k": 1})
    assert refreshed["matches"][0]["seq"] == 1
    context.persist.instructions.append("caller instruction")

    def check_injected():
        injected = context.persist.instructions[-1]
        assert "seq=2" in injected and "seq=1" in injected and "archived_at=" in injected
        return Status.SUCCEEDED

    tool.hookOutRun(context, RoundResult(), check_injected)
    assert context.persist.instructions == ["caller instruction"]


def test_recall_fifo_evicts_oldest_by_recall_ratio_budget(cli_cfg, tmp_path):
    # Each 40-char ASCII record is ~10 tokens; context_window=100 * recall_ratio=0.25 = 25 tokens -> fits 2 records.
    cli_cfg.provider.model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100)
    history = tmp_path / "fifo.jsonl"
    history.write_text(
        "\n".join(json.dumps(makeRecord(seq, text), ensure_ascii=False)
                  for seq, text in (
                      (1, "alpha memory " + "a" * 27),
                      (2, "beta memory  " + "b" * 27),
                      (3, "gamma memory " + "c" * 27),
                  ))
        + "\n",
        encoding="utf-8",
    )
    tool = MemoryRecallTool(cli_cfg, history, recall_ratio=0.25)

    for query in ("alpha", "beta", "gamma"):
        tool.hookReply({"query": query, "top_k": 1})
    assert [record["seq"] for record in tool._recall] == [2, 3]

    tool.hookReply({"query": "beta", "top_k": 1})
    assert [record["seq"] for record in tool._recall] == [3, 2]


def test_archive_write_failure_keeps_context_turns_intact(cli_cfg, tmp_path, monkeypatch):
    cli_cfg.provider.model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100)
    tool = MemoryRecallTool(cli_cfg, tmp_path / "failure.jsonl", keep_recent_rounds=1)
    context = AgentContext(turns=[Prompt("old"), Answer("old answer"), Prompt("new"), Answer("new answer")])
    original_turns = list(context.turns)

    def fail(records):
        raise OSError("disk full")

    monkeypatch.setattr(tool, "_appendRecords", fail)
    with pytest.raises(OSError, match="disk full"):
        tool.hookOutRun(context, RoundResult(80), lambda: Status.SUCCEEDED)
    assert context.turns == original_turns


def test_agent_invokes_memrecall_through_agentrig_tool_and_cleans_projection(
    monkeypatch, cli_home, tmp_path,
):
    monkeypatch.setattr(products, "MemoryFactory", MemoryFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "MemoryFactory"])
    history = tmp_path / "history.jsonl"
    history.write_text(json.dumps(makeRecord(1, "bwrap 权限错误"), ensure_ascii=False) + "\n", encoding="utf-8")
    builder = AgentConfigBuilder().env.workspace(tmp_path).harness.name(MemoryFactory.name)
    builder.provider.provider(ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "key"))
    builder.provider.model(ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100))
    builder.clits.add(MemoryRecallTool, history, keep_recent_rounds=1)
    context = AgentContext()
    context.persist.instructions.append("caller instruction")

    with Agent(builder) as agent:
        result = agent.run(context, "recall")

    assert result.status is Status.SUCCEEDED
    response = json.loads(context.turns[-1].content)
    assert response["matches"][0]["seq"] == 1
    assert set(response["matches"][0]) == {"seq", "archived_at", "context_id", "text"}
    assert "turns" not in response["matches"][0]
    assert "turn-1" not in response["matches"][0]["text"]
    assert context.persist.instructions == ["caller instruction"]


def test_agent_memrecall_round_trip_archives_recalls_and_projects_across_four_rounds(
    monkeypatch, cli_home, tmp_path,
):
    monkeypatch.setattr(products, "MemoryFactory", MemoryFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "MemoryFactory"])
    MemorySerializer.observed_instructions.clear()
    history = tmp_path / "round-trip.jsonl"
    builder = AgentConfigBuilder().env.workspace(tmp_path).harness.name(MemoryFactory.name)
    builder.provider.provider(ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "key"))
    builder.provider.model(ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100))
    builder.clits.add(
        MemoryRecallTool, history, working_ratio=0.30, recall_ratio=0.30, keep_recent_rounds=1,
    )
    context = AgentContext()
    context.persist.instructions.append("caller instruction")

    with Agent(builder) as agent:
        first = agent.run(context, "round-1")
        assert first.status is Status.SUCCEEDED
        first_ids = [turn.id for turn in context.turns]
        assert any(isinstance(turn, BashToolCall) for turn in context.turns)

        second = agent.run(context, "round-2")
        assert second.status is Status.SUCCEEDED
        assert [turn.content for turn in context.turns if isinstance(turn, Prompt)] == ["round-2"]
        assert [turn.content for turn in context.turns if isinstance(turn, Answer)] == ["Round 2 completed"]
        [archived] = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
        assert [turn["type"] for turn in archived["turns"]] == ["prompt", "bash", "answer"]
        assert all(identifier not in archived["text"] for identifier in first_ids)

        third = agent.run(context, "round-3")
        assert third.status is Status.SUCCEEDED
        recalled = json.loads(context.turns[-1].content)
        assert recalled["matches"][0]["seq"] == 1
        assert set(recalled["matches"][0]) == {"seq", "archived_at", "context_id", "text"}
        assert "turns" not in recalled["matches"][0]
        assert all(identifier not in recalled["matches"][0]["text"] for identifier in first_ids)

        fourth = agent.run(context, "round-4")
        assert fourth.status is Status.SUCCEEDED
        assert any(
            "[memrecall read-only recalled memories]" in instruction
            for instruction in MemorySerializer.observed_instructions[-1]
        )

    assert context.persist.instructions == ["caller instruction"]


def test_memrecall_preserves_compaction_reference_integrity(tmp_path):
    from agentrig.utils.context import Compaction
    from agentrig.utils.result import AgentResult

    history = tmp_path / "compaction.jsonl"
    builder = AgentConfigBuilder().env.workspace(tmp_path)
    builder.provider.provider(ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "key"))
    builder.provider.model(ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100))
    with builder.build() as cfg:
        tool = MemoryRecallTool(cfg, history, working_ratio=0.30, keep_recent_rounds=2)

    p1 = Prompt("r1")
    a1 = Answer("a1")
    p2 = Prompt("r2")
    a2 = Answer("a2")
    p3 = Prompt("r3")
    c3 = Compaction("summary", a2.id)
    a3 = Answer("a3")
    p4 = Prompt("r4")
    a4 = Answer("a4")

    context = AgentContext(turns=[p1, a1, p2, a2, p3, c3, a3, p4, a4])
    result = AgentResult()
    result.token_usage = 90

    tool.hookOutRun(context, result, lambda: Status.SUCCEEDED)
    context.validate()
    # Round 1 is archived safely; round 2 is retained because round 3's Compaction references a2.
    assert [turn.content for turn in context.turns if isinstance(turn, Prompt)] == ["r2", "r3", "r4"]
    records = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert [turn["id"] for turn in records[0]["turns"]] == [p1.id, a1.id]

    # When Compaction references round 1 directly, archiving cannot cut round 1 without breaking validate().
    history2 = tmp_path / "compaction2.jsonl"
    with builder.build() as cfg:
        tool2 = MemoryRecallTool(cfg, history2, working_ratio=0.30, keep_recent_rounds=2)
    c2 = Compaction("summary", a1.id)
    context2 = AgentContext(turns=[p1, a1, p2, c2, a2, p3, a3])
    tool2.hookOutRun(context2, result, lambda: Status.SUCCEEDED)
    context2.validate()
    assert [turn.content for turn in context2.turns if isinstance(turn, Prompt)] == ["r1", "r2", "r3"]
    assert not history2.exists()


def test_memrecall_overflow_recovery_at_head_mid_round_and_exhausted(
    monkeypatch, cli_home, tmp_path,
):
    # 1. Head overflow: first run returns FAILED_CONTEXT_OVERFLOW without emitting -> evict old round & resume with original Prompt.
    head_calls = []

    class HeadOverflowHarness(Harness):
        def run(self, execution, hctx, emit):
            head_calls.append(hctx.prompt.content)
            if len(head_calls) == 1:
                return Status.FAILED_CONTEXT_OVERFLOW
            emit(MemoryProjection(turns=[Answer("recovered after head overflow")], token_usage=10))
            return Status.SUCCEEDED

    class HeadOverflowFactory(HarnessFactory):
        name = "memrecall-head-overflow"

        @classmethod
        def canCfgBuilderWorks(cls, builder):
            pass

        @classmethod
        def setCfgBuilderOptions(cls, cfg_builder, default=False):
            pass

        @classmethod
        def getHarness(cls, config):
            return HeadOverflowHarness(config, MemorySerializer())

    monkeypatch.setattr(products, "HeadOverflowFactory", HeadOverflowFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "HeadOverflowFactory"])
    history1 = tmp_path / "head-overflow.jsonl"
    builder1 = AgentConfigBuilder().env.workspace(tmp_path).harness.name(HeadOverflowFactory.name)
    builder1.provider.provider(ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "key"))
    builder1.provider.model(ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100))
    builder1.clits.add(MemoryRecallTool, history1, keep_recent_rounds=1)
    ctx1 = AgentContext(turns=[Prompt("old-q"), Answer("old-a")])
    ctx1.persist.instructions.append("keep-me")
    with Agent(builder1) as agent:
        res1 = agent.run(ctx1, "new-q")
    assert res1.status is Status.SUCCEEDED
    assert head_calls == ["new-q", "new-q"]
    assert [t.content for t in ctx1.turns if isinstance(t, Prompt)] == ["new-q"]
    assert ctx1.turns[-1].content == "recovered after head overflow"
    assert ctx1.persist.instructions == ["keep-me"]
    archived1 = [json.loads(line) for line in history1.read_text(encoding="utf-8").splitlines()]
    assert len(archived1) == 1 and archived1[0]["turns"][0]["content"] == "old-q"

    # 2. Mid-round overflow: first run emits BashToolCall then overflows -> evict old round + append continuation Prompt.
    mid_calls = []

    class MidOverflowHarness(Harness):
        def run(self, execution, hctx, emit):
            mid_calls.append(hctx.prompt.content)
            if len(mid_calls) == 1:
                emit(MemoryProjection(turns=[
                    BashToolCall("call-mid", Status.SUCCEEDED, "echo hi", "hi", "", exit_code=0),
                ]))
                return Status.FAILED_CONTEXT_OVERFLOW
            emit(MemoryProjection(turns=[Answer("recovered mid-round")], token_usage=10))
            return Status.SUCCEEDED

    class MidOverflowFactory(HarnessFactory):
        name = "memrecall-mid-overflow"

        @classmethod
        def canCfgBuilderWorks(cls, builder):
            pass

        @classmethod
        def setCfgBuilderOptions(cls, cfg_builder, default=False):
            pass

        @classmethod
        def getHarness(cls, config):
            return MidOverflowHarness(config, MemorySerializer())

    monkeypatch.setattr(products, "MidOverflowFactory", MidOverflowFactory, raising=False)
    monkeypatch.setattr(products, "__all__", [*products.__all__, "MidOverflowFactory"])
    history2 = tmp_path / "mid-overflow.jsonl"
    builder2 = AgentConfigBuilder().env.workspace(tmp_path).harness.name(MidOverflowFactory.name)
    builder2.provider.provider(ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "key"))
    builder2.provider.model(ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", context_window=100))
    builder2.clits.add(MemoryRecallTool, history2, keep_recent_rounds=1)
    ctx2 = AgentContext(turns=[Prompt("old-q"), Answer("old-a")])
    ctx2.persist.instructions.append("keep-me")
    with Agent(builder2) as agent:
        res2 = agent.run(ctx2, "big-task")
    assert res2.status is Status.SUCCEEDED
    assert mid_calls == ["big-task", "System: Continue with previous context."]
    assert any(isinstance(t, BashToolCall) and t.call_id == "call-mid" for t in res2.getTurns())
    assert any(isinstance(t, Answer) and t.content == "recovered mid-round" for t in res2.getTurns())
    assert ctx2.persist.instructions == ["keep-me"]

    # 3. Single round remaining: cannot evict further -> returns FAILED_CONTEXT_OVERFLOW cleanly.
    history3 = tmp_path / "exhausted.jsonl"
    with builder1.build() as cfg3:
        tool3 = MemoryRecallTool(cfg3, history3, keep_recent_rounds=1)
    ctx3 = AgentContext(turns=[Prompt("only-round")])
    ctx3.persist.instructions.append("keep-me")
    tool3._recall.append(makeRecord(1, "recalled note"))
    attempts = []

    def always_overflow():
        attempts.append(1)
        return Status.FAILED_CONTEXT_OVERFLOW

    final = tool3.hookOutRun(ctx3, RoundResult(95), always_overflow)
    assert final is Status.FAILED_CONTEXT_OVERFLOW
    assert len(attempts) == 1
    assert not history3.exists()
    assert ctx3.persist.instructions == ["keep-me"]

    # 4. Failed round does not trigger normal archiving even if token_usage exceeds working_ratio.
    history4 = tmp_path / "no-archive-on-fail.jsonl"
    with builder1.build() as cfg4:
        tool4 = MemoryRecallTool(cfg4, history4, working_ratio=0.5, keep_recent_rounds=1)
    ctx4 = AgentContext(turns=[Prompt("r1"), Answer("a1"), Prompt("r2"), Answer("a2")])
    assert tool4.hookOutRun(ctx4, RoundResult(95), lambda: Status.FAILED) is Status.FAILED
    assert not history4.exists()
    assert len(ctx4.turns) == 4
