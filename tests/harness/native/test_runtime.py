"""Native non-streaming model loop and completed-turn delivery."""

import json
import sys
import pytest

from agentrig.exec.execution import ExecutionResult
from agentrig.harness.native import NativeHarnessFactory, NativeSerializer
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import AgentContext, Answer, BashToolCall, CustomToolCall, Prompt, Reasoning, ToolStatus
from agentrig.utils.result import AgentResult, AgentResultStatus

pytestmark = pytest.mark.unit


class ScriptedExecution:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    def execute(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.results.pop(0)


def completion(content=None, calls=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return ExecutionResult("exited", 0, json.dumps({"ok": True, "body": {"choices": [{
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


def test_tool_loop_delivers_completed_turns(tmp_path):
    execution = ScriptedExecution([completion("working", [call()]), ExecutionResult("exited", 3, "out", "err"), completion("done")])
    source = AgentContext(turns=[Prompt("work")])
    native = NativeSerializer().serialize(source, tmp_path)
    result = AgentResult().markRunning()
    turns = []
    assert harness(tmp_path, ["run_command"])._run(execution, native, result, on_turn=turns.append) is result
    assert result.status is AgentResultStatus.SUCCEEDED and result.text == "workingdone"
    assert [type(turn) for turn in turns] == [Answer, BashToolCall, Answer]
    assert turns[1].status == ToolStatus.SUCCEEDED and turns[1].exit_code == 3
    assert (turns[1].stdout, turns[1].stderr) == ("out", "err")
    assert len(source.turns) == 1
    assert execution.calls[1] == (["false"], {"stdin": ""})
    assert execution.calls[0][0][:2] == [sys.executable, "-I"]
    assert json.loads(execution.calls[0][1]["stdin"])["reasoning_effort"] == "high"
    assert [type(turn) for turn in NativeSerializer().deserialize(native)] == [Answer, BashToolCall, Answer]


def test_cancelled_command_completes_pending_pairs(tmp_path):
    execution = ScriptedExecution([completion(calls=[call("a"), call("b")]), ExecutionResult("cancelled", None, "partial", "error")])
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path, ["run_command"])._run(execution, native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.CANCELLED
    assert [turn.call_id for turn in turns] == ["a", "b"]
    assert all(turn.status == ToolStatus.CANCELLED for turn in turns)
    assert turns[0].stdout == "partial"


def test_multiple_tool_calls_execute_and_replay_as_valid_pairs(tmp_path):
    execution = ScriptedExecution([
        completion(calls=[
            call("a", '{"argv":["printf","a"]}'),
            call("b", '{"argv":["printf","b"]}'),
        ]),
        ExecutionResult("exited", 0, "a", ""),
        ExecutionResult("exited", 0, "b", ""),
        completion("done"),
    ])
    native = NativeSerializer().serialize(
        AgentContext(turns=[Prompt("work")]), tmp_path,
    )
    result, turns = AgentResult().markRunning(), []

    harness(tmp_path, ["run_command"])._run(
        execution, native, result, on_turn=turns.append,
    )

    assert result.status is AgentResultStatus.SUCCEEDED
    assert [type(turn) for turn in turns] == [
        BashToolCall, BashToolCall, Answer,
    ]
    assert [turn.call_id for turn in turns[:2]] == ["a", "b"]
    replay = NativeSerializer().serialize(
        AgentContext(turns=[Prompt("work"), *turns]), tmp_path,
    )
    assert [message["role"] for message in replay.messages] == [
        "system", "user", "assistant", "tool", "assistant", "tool",
        "assistant",
    ]
    assert [
        message["tool_calls"][0]["id"]
        for message in replay.messages if "tool_calls" in message
    ] == ["a", "b"]


def test_invalid_arguments_preserved_for_feedback(tmp_path):
    execution = ScriptedExecution([completion(calls=[call(arguments="not-json")]), completion("done")])
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path, ["run_command"])._run(execution, native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.SUCCEEDED
    assert isinstance(turns[0], CustomToolCall) and turns[0].status == ToolStatus.REJECTED
    assert turns[0].request == {"_native_raw_arguments": "not-json"}


def test_worker_failure_is_reported(tmp_path):
    worker = ExecutionResult("exited", 0, json.dumps({"ok": False, "error": "HTTP request failed with status 500"}))
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result = AgentResult().markRunning()
    harness(tmp_path)._run(ScriptedExecution([worker]), native, result)
    assert result.status is AgentResultStatus.FAILED and result.error


@pytest.mark.parametrize("status,returncode,timeout,status_result", [
    ("timed_out", None, 2.5, AgentResultStatus.FAILED),
    ("timed_out", None, 1e-7, AgentResultStatus.FAILED),
    ("exited", 17, 60, AgentResultStatus.FAILED),
    ("failed", None, 60, AgentResultStatus.FAILED),
    ("cancelled", None, 60, AgentResultStatus.CANCELLED),
])
def test_worker_execution_failure_reports_only_safe_facts(tmp_path, status, returncode, timeout, status_result):
    worker = ExecutionResult(status, returncode, "raw model response", "secret stderr", "secret error")
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("private payload")]), tmp_path)
    result = AgentResult().markRunning()
    execution = ScriptedExecution([worker])
    harness(tmp_path, timeout=timeout)._run(execution, native, result)
    assert result.status is status_result
    assert (result.error is None) if status_result is AgentResultStatus.CANCELLED else bool(result.error)
    assert all(secret not in (result.error or "") for secret in ("raw model response", "secret stderr", "secret error", "private payload"))
    assert execution.calls[0][1]["timeout"] == timeout


def test_no_callback_keeps_api_format_response_translatable(tmp_path):
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result = AgentResult().markRunning()
    harness(tmp_path)._run(ScriptedExecution([completion("done")]), native, result)
    turns = NativeSerializer().deserialize(native)
    assert len(turns) == 1 and isinstance(turns[0], Answer) and turns[0].content == "done"


def test_incomplete_response_retains_generated_turns(tmp_path):
    worker = ExecutionResult("exited", 0, json.dumps({"ok": True, "body": {"choices": [{
        "finish_reason": "length", "message": {"role": "assistant", "content": "partial",
                                                    "reasoning_content": "thinking"}}]}}))
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path)._run(ScriptedExecution([worker]), native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.FAILED
    assert result.text == "partial"
    assert [(type(turn), turn.content) for turn in turns] == [(Reasoning, "thinking"), (Answer, "partial")]
    assert [(type(turn), turn.content) for turn in NativeSerializer().deserialize(native)] == [
        (Reasoning, "thinking"), (Answer, "partial"),
    ]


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
    worker = ExecutionResult("exited", 0, json.dumps({"ok": True, "body": {"choices": [
        {"finish_reason": finish, "message": message}]}}))
    execution = ScriptedExecution([worker])
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path, ["run_command"])._run(execution, native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.FAILED
    assert result.text == "partial"
    assert [(type(turn), turn.content) for turn in turns] == [(Reasoning, "thinking"), (Answer, "partial")]
    assert len(execution.calls) == 1
    projected = NativeSerializer().deserialize(native)
    assert [(type(turn), turn.content) for turn in projected] == [(Reasoning, "thinking"), (Answer, "partial")]
    assert [(type(turn), turn.content) for turn in NativeSerializer().deserialize(native)] == [
        (Reasoning, "thinking"), (Answer, "partial"),
    ]


@pytest.mark.parametrize("message,expected", [
    ({"role": "assistant", "content": ["invalid"], "reasoning_content": "valid"}, [(Reasoning, "valid")]),
    ({"role": "assistant", "content": "valid", "reasoning_content": {"invalid": True}}, [(Answer, "valid")]),
    ({"role": "assistant", "content": "valid", "refusal": "unsupported"}, [(Answer, "valid")]),
    ({"role": "assistant", "content": None, "reasoning": "saved thinking"}, [(Reasoning, "saved thinking")]),
    ({"role": "assistant", "content": 1, "reasoning_content": []}, []),
    ({"role": "user", "content": "invalid role", "reasoning_content": "invalid role"}, []),
])
def test_protocol_failure_only_retains_independently_valid_fields(tmp_path, message, expected):
    worker = ExecutionResult("exited", 0, json.dumps({"ok": True, "body": {"choices": [
        {"finish_reason": "stop", "message": message}]}}))
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path)._run(ScriptedExecution([worker]), native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.FAILED
    assert [(type(turn), turn.content) for turn in turns] == expected
    assert [(type(turn), turn.content) for turn in NativeSerializer().deserialize(native)] == expected


def test_reasoning_alias_and_extra_gateway_fields_succeed_end_to_end(tmp_path):
    worker = ExecutionResult("exited", 0, json.dumps({"ok": True, "body": {"choices": [{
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
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt("work")]), tmp_path)
    result, turns = AgentResult().markRunning(), []
    harness(tmp_path)._run(ScriptedExecution([worker]), native, result, on_turn=turns.append)
    assert result.status is AgentResultStatus.SUCCEEDED
    assert result.text == "final answer"
    assert [(type(turn), turn.content) for turn in turns] == [
        (Reasoning, "gateway reasoning"), (Answer, "final answer"),
    ]
    assert [(type(turn), turn.content) for turn in NativeSerializer().deserialize(native)] == [
        (Reasoning, "gateway reasoning"), (Answer, "final answer"),
    ]
