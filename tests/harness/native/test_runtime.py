"""Native non-streaming model loop and completed-turn delivery."""

import json
from types import SimpleNamespace
from unittest.mock import patch
import sys
import pytest

from agentrig import Agent, Json
from agentrig.exec.execution import Execution, ExecutionResult
from agentrig.harness.entry.opencode import OpenCodeSerializer
from agentrig.harness.native import NativeHarnessFactory
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, PersistContext, Prompt, Reasoning, ToolDesc,
)
from agentrig.utils.result import AgentResult
from agentrig.utils.misc import Status

pytestmark = pytest.mark.unit


class ScriptedExecution:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def execute(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def run(self, product, source, *, result=None, on_turn=None):
        execution = Execution(product.cfg)
        if result is None:
            result = AgentResult()
        try:
            with patch.object(execution, "execute", self.execute):
                return product.run(execution, source, result, on_turn=on_turn)
        finally:
            execution.close()


def completion(content=None, calls=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [{
        "finish_reason": "tool_calls" if calls else "stop", "message": message}]}}))


def harness(tmp_path, allowed=(), timeout=60):
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), "high")
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    builder = AgentConfigBuilder().env.workspace(tmp_path)
    builder.harness.options({"allowedTools": list(allowed), "requestTimeout": timeout})
    builder.provider.providers([spec]).provider.model(model)
    return NativeHarnessFactory.createHarness(builder.build())


def call(id="c", arguments='{"argv":["false"]}'):
    return {"id": id, "type": "function", "function": {"name": "run_command", "arguments": arguments}}


def test_lossy_custom_command_history_is_unsupported_before_execution(tmp_path, monkeypatch):
    product = harness(tmp_path)
    execution = Execution(product.cfg)
    command = ScriptedExecution([completion("done")])
    monkeypatch.setattr(execution, "execute", command.execute)
    turn = CustomToolCall("c", Status.FAILED, "native", "run_command", {"argv": ["false"]},
                          {"status": "failed", "returncode": 1, "stdout": "", "stderr": ""})
    source = AgentContext(turns=[Prompt("work"), turn, Prompt("continue")])

    result = AgentResult()
    status = product.run(execution, source, result)

    assert status is Status.UNSUPPORTED
    assert result.status is Status.PENDING and result.events == []
    assert not command.calls


def test_compacted_opencode_history_cannot_be_counted_by_native(tmp_path):
    old_prompt, old_answer = Prompt("earlier"), Answer("prior response")
    summary = Compaction("brief summary", old_answer.id, "continue after compaction")
    source = AgentContext(turns=[old_prompt, old_answer, summary, Prompt("next")])
    expected = source.toJson()
    projected = OpenCodeSerializer().serialize(source, tmp_path)
    assert any(message["info"].get("summary") for message in projected.document["messages"])

    product = harness(tmp_path)
    execution = ScriptedExecution([])
    assert product.tokenUsage(source, "tokens") is None
    assert execution.run(product, source) is Status.UNSUPPORTED
    assert not execution.calls and source.toJson() == expected

    summary.replaces_through = "unknown"
    with pytest.raises(ValueError, match="earlier turn"):
        product.tokenUsage(source, "tokens")


def test_native_token_usage_still_validates_projected_material(tmp_path):
    product = harness(tmp_path)
    assert product.tokenUsage(AgentContext(turns=[Prompt("work")]), "tokens") is None
    with pytest.raises(ValueError, match="missing"):
        product.tokenUsage(AgentContext(turns=[Prompt("work", ["missing.txt"])]), "tokens")


def test_tool_loop_delivers_completed_turns(tmp_path):
    execution = ScriptedExecution([completion("working", [call()]), ExecutionResult(Status.FAILED, 3, "out", "err"), completion("done")])
    history = [Prompt("earlier"), Answer("prior response"), Prompt("work")]
    source = AgentContext(persist=PersistContext("base", ["instruction"]), turns=list(history))
    result = AgentResult()
    turns = []

    def observe(turn):
        turns.append(turn)
        assert source.turns[len(history) + len(turns) - 1] is turn

    assert execution.run(harness(tmp_path, ["run_command"]), source, result=result, on_turn=observe) is Status.SUCCEEDED
    assert result.status is Status.PENDING and result.turns == result.events == [] and result.subagent_ctxs == {}
    assert [type(turn) for turn in turns] == [Answer, BashToolCall, Answer]
    assert turns[1].status is Status.FAILED and turns[1].exit_code == 3 and turns[1].error is None
    assert (turns[1].stdout, turns[1].stderr) == ("out", "err")
    assert source.turns == [*history, *turns]
    assert source.persist.instructions == ["instruction"]
    assert execution.calls[1] == (["false"], {"stdin": ""})
    assert execution.calls[0][0][:2] == [sys.executable, "-I"]
    assert Json.loads(execution.calls[0][1]["stdin"])["reasoning_effort"] == "high"
    feedback = Json.loads(Json.loads(execution.calls[2][1]["stdin"])["messages"][-1]["content"])
    assert feedback == {"status": "failed", "error": None, "returncode": 3, "stdout": "out", "stderr": "err"}


@pytest.mark.parametrize("command", [
    ExecutionResult(Status.CANCELLED, -15, "partial", "error"),
    ExecutionResult(Status.FAILED, 1, "partial", "error", "infrastructure failure"),
])
def test_interrupted_command_leaves_unanswered_calls_out_of_context(tmp_path, command):
    execution = ScriptedExecution([completion(calls=[call("a"), call("b")]), command])
    prompt = Prompt("work")
    source = AgentContext(turns=[prompt])
    turns = []
    status = execution.run(harness(tmp_path, ["run_command"]), source, on_turn=turns.append)
    assert status is command.status
    turn, = turns
    assert turn.call_id == "a" and turn.status is command.status
    assert turn.exit_code == command.returncode and turn.stdout == "partial"
    assert source.turns == [prompt, turn]
    assert len(execution.calls) == 2


def test_command_exception_leaves_only_the_notified_prefix(tmp_path):
    prompt = Prompt("work")
    source = AgentContext(turns=[prompt])
    execution = ScriptedExecution([
        completion("working", [call("a"), call("b"), call("c")]),
        ExecutionResult(Status.SUCCEEDED, 0, "completed", ""),
        RuntimeError("execution failed"),
    ])
    turns = []
    status = execution.run(harness(tmp_path, ["run_command"]), source, on_turn=turns.append)
    assert status is Status.FAILED
    answer, tool = turns
    assert isinstance(answer, Answer) and answer.content == "working"
    assert isinstance(tool, BashToolCall) and tool.call_id == "a" and tool.stdout == "completed"
    assert source.turns == [prompt, answer, tool]
    assert len(execution.calls) == 3


def test_multiple_tool_calls_execute_and_replay_as_valid_pairs(tmp_path):
    execution = ScriptedExecution([
        completion(calls=[
            call("a", '{"argv":["printf","a"]}'),
            call("b", '{"argv":["printf","b"]}'),
        ]),
        ExecutionResult(Status.SUCCEEDED, 0, "a", ""),
        ExecutionResult(Status.SUCCEEDED, 0, "b", ""),
        completion("done"),
    ])
    source = AgentContext(turns=[Prompt("work")])
    product = harness(tmp_path, ["run_command"])
    turns = []

    status = execution.run(product, source, on_turn=turns.append)

    assert status is Status.SUCCEEDED
    assert [type(turn) for turn in turns] == [
        BashToolCall, BashToolCall, Answer,
    ]
    assert [turn.call_id for turn in turns[:2]] == ["a", "b"]
    assert source.turns[1:] == turns and turns[-1].content == "done"
    replay = product.serializer.serialize(source, tmp_path)
    assert [message["role"] for message in replay.messages] == [
        "user", "assistant", "tool", "assistant", "tool",
        "assistant",
    ]
    assert [
        message["tool_calls"][0]["id"]
        for message in replay.messages if "tool_calls" in message
    ] == ["a", "b"]


def test_invalid_arguments_preserved_for_feedback(tmp_path):
    execution = ScriptedExecution([completion(calls=[call(arguments="not-json")]), completion("done")])
    source = AgentContext(turns=[Prompt("work")])
    status = execution.run(harness(tmp_path, ["run_command"]), source)
    assert status is Status.SUCCEEDED
    _, tool, _ = source.turns
    assert isinstance(tool, CustomToolCall) and tool.status is Status.FAILED
    assert tool.request == {"_native_raw_arguments": "not-json"}


@pytest.mark.parametrize("name, status", [("run_command", Status.REJECTED), ("other", Status.UNSUPPORTED)])
def test_unavailable_tool_feedback_does_not_launch_command(tmp_path, name, status):
    request = call()
    request["function"]["name"] = name
    execution = ScriptedExecution([completion(calls=[request]), completion("done")])
    source = AgentContext(persist=PersistContext(tools=[ToolDesc(name)]), turns=[Prompt("work")])
    outcome = execution.run(harness(tmp_path), source)
    assert outcome is Status.SUCCEEDED
    _, tool, _ = source.turns
    assert isinstance(tool, CustomToolCall) and tool.status is status
    assert len(execution.calls) == 2
    payload = json.loads(execution.calls[0][1]["stdin"])
    assert payload["tools"] == []
    assert json.loads(payload["messages"][0]["content"])["agentrig"]["tools"][0]["name"] == name


def test_worker_failure_is_reported(tmp_path):
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": False, "error": "HTTP request failed with status 500"}))
    source = AgentContext(turns=[Prompt("work")])
    assert ScriptedExecution([worker]).run(harness(tmp_path), source) is Status.FAILED


@pytest.mark.parametrize("stdout", [b'{"ok": true}', '{"ok": true, "body": {"n": 1e999}}'])
def test_invalid_worker_output_fails_the_model_turn(tmp_path, stdout):
    worker = SimpleNamespace(status=Status.SUCCEEDED, returncode=0, stdout=stdout)
    source = AgentContext(turns=[Prompt("work")])
    execution = ScriptedExecution([worker])
    assert execution.run(harness(tmp_path), source) is Status.FAILED
    assert len(execution.calls) == 1


@pytest.mark.parametrize("status,returncode,error,timeout,status_result", [
    (Status.TIMEOUT, None, "secret error", 2.5, Status.TIMEOUT),
    (Status.TIMEOUT, None, "secret error", 1e-7, Status.TIMEOUT),
    (Status.FAILED, 17, None, 60, Status.FAILED),
    (Status.FAILED, None, "secret error", 60, Status.FAILED),
    (Status.CANCELLED, None, None, 60, Status.CANCELLED),
])
def test_worker_execution_failure_returns_terminal_status(tmp_path, status, returncode, error, timeout, status_result):
    worker = ExecutionResult(status, returncode, "raw model response", "secret stderr", error)
    source = AgentContext(turns=[Prompt("private payload")])
    execution = ScriptedExecution([worker])
    assert execution.run(harness(tmp_path, timeout=timeout), source) is status_result
    assert execution.calls[0][1]["timeout"] == timeout


def test_no_callback_still_appends_answer_to_caller_context(tmp_path):
    prompt = Prompt("work")
    source = AgentContext(turns=[prompt])
    assert ScriptedExecution([completion("done")]).run(harness(tmp_path), source) is Status.SUCCEEDED
    original, answer = source.turns
    assert original is prompt and isinstance(answer, Answer) and answer.content == "done"


def test_incomplete_response_retains_generated_turns(tmp_path):
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [{
        "finish_reason": "length", "message": {"role": "assistant", "content": "partial",
                                                    "reasoning_content": "thinking"}}]}}))
    source = AgentContext(turns=[Prompt("work")])
    turns = []
    status = ScriptedExecution([worker]).run(harness(tmp_path), source, on_turn=turns.append)
    assert status is Status.FAILED
    assert [(type(turn), turn.content) for turn in turns] == [(Reasoning, "thinking"), (Answer, "partial")]
    assert source.turns[1:] == turns


@pytest.mark.parametrize("finish,calls", [
    ("unknown", None),
    (["invalid"], None),
    ("stop", [call()]),
    ("tool_calls", [{"invalid": "request"}]),
    ("tool_calls", []),
])
def test_protocol_failure_preserves_text_without_executing_tools(tmp_path, finish, calls):
    message = {"role": "assistant", "content": "partial", "reasoning_content": "thinking"}
    if calls is not None:
        message["tool_calls"] = calls
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [
        {"finish_reason": finish, "message": message}]}}))
    execution = ScriptedExecution([worker])
    source = AgentContext(turns=[Prompt("work")])
    turns = []
    assert execution.run(harness(tmp_path, ["run_command"]), source, on_turn=turns.append) is Status.FAILED
    assert [(type(turn), turn.content) for turn in turns] == [(Reasoning, "thinking"), (Answer, "partial")]
    assert len(execution.calls) == 1
    assert source.turns[1:] == turns


@pytest.mark.parametrize("message,expected", [
    ({"role": "assistant", "content": ["invalid"], "reasoning_content": "valid"}, [(Reasoning, "valid")]),
    ({"role": "assistant", "content": "valid", "reasoning_content": {"invalid": True}}, [(Answer, "valid")]),
    ({"role": "assistant", "content": "valid", "refusal": "unsupported"}, [(Answer, "valid")]),
    ({"role": "assistant", "content": None, "reasoning": "saved thinking"}, [(Reasoning, "saved thinking")]),
    ({"role": "assistant", "content": 1, "reasoning_content": []}, []),
    ({"role": "user", "content": "invalid role", "reasoning_content": "invalid role"}, []),
])
def test_protocol_failure_only_retains_independently_valid_fields(tmp_path, message, expected):
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [
        {"finish_reason": "stop", "message": message}]}}))
    source = AgentContext(turns=[Prompt("work")])
    turns = []
    assert ScriptedExecution([worker]).run(harness(tmp_path), source, on_turn=turns.append) is Status.FAILED
    assert [(type(turn), turn.content) for turn in turns] == expected
    assert source.turns[1:] == turns


def test_reasoning_alias_and_extra_gateway_fields_succeed_end_to_end(tmp_path):
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [{
        "finish_reason": "stop",
        "message": {
            "role": "assistant",
            "content": "final answer",
            "refusal": None,
            "annotations": [],
            "audio": None,
            "function_call": None,
            "provider_specific_fields": {},
            "reasoning": "gateway reasoning",
        },
    }]}}))
    source = AgentContext(turns=[Prompt("work")])
    assert ScriptedExecution([worker]).run(harness(tmp_path), source) is Status.SUCCEEDED
    assert [(type(turn), turn.content) for turn in source.turns[1:]] == [
        (Reasoning, "gateway reasoning"), (Answer, "final answer"),
    ]


def test_agent_owns_prompt_commit_and_main_terminal_status(tmp_path, monkeypatch):
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m")
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    builder = AgentConfigBuilder().env.workspace(tmp_path).provider.providers([spec]).provider.model(model)
    timeout = ExecutionResult(Status.TIMEOUT, None, error="deadline")
    execution = ScriptedExecution([timeout, completion("one"), completion("two")])
    context = AgentContext()
    with Agent(builder) as agent:
        monkeypatch.setattr(agent.exe, "execute", execution.execute)
        timed_out = Prompt("timeout")
        failed = agent.run(context, timed_out)
        assert failed.status is Status.TIMEOUT
        assert failed.events == [(Status.RUNNING, None), (Status.TIMEOUT, None)]
        assert failed.turns == context.turns == []
        prompt = Prompt("work")
        first = agent.run(context, prompt)
        second = agent.run(context, "continue")
    assert first.status is second.status is Status.SUCCEEDED
    assert failed.turns == []
    assert len(first.turns) == len(second.turns) == 2 and len(context.turns) == 4
    assert first.turns[0] is context.turns[0] is prompt
    assert first.turns[1] is context.turns[1] and first.turns[1].content == "one"
    assert second.turns[0] is context.turns[2]
    assert second.turns[1] is context.turns[3] and second.turns[1].content == "two"
    assert first.events == [(Status.RUNNING, None), (Status.UPDATED, None), (Status.SUCCEEDED, None)]
    first_sent = json.loads(execution.calls[1][1]["stdin"])["messages"]
    assert first_sent == [{"role": "user", "content": "work"}]
    sent = json.loads(execution.calls[-1][1]["stdin"])["messages"]
    assert sent == [{"role": "user", "content": "work"},
                    {"role": "assistant", "content": "one"},
                    {"role": "user", "content": "continue"}]
