"""Native non-streaming model loop and completed-turn delivery."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentrig import Agent, AgentEvent, Json
from agentrig.exec.execution import Execution, ExecutionResult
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
        if isinstance(result, BaseException):
            raise result
        return result() if callable(result) else result

    def run(self, product, source, result=None):
        execution = Execution(product.cfg)
        if result is None:
            result = AgentResult()
        try:
            with patch.object(execution, "execute", self.execute):
                return product(execution, source, result), result
        finally:
            execution.close()


def completion(content=None, calls=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [{
        "finish_reason": "tool_calls" if calls else "stop", "message": message}]}}))


def harness(tmp_path, allowed=()):
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), "high")
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    builder = AgentConfigBuilder().env.workspace(tmp_path)
    builder.harness.options({"allowedTools": list(allowed)})
    builder.provider.provider(spec).provider.model(model)
    return NativeHarnessFactory.getHarness(builder.build())


def call(id="c", arguments='{"argv":["false"]}'):
    return {"id": id, "type": "function", "function": {"name": "run_command", "arguments": arguments}}


def test_lossy_custom_command_history_is_unsupported_before_execution(tmp_path):
    product = harness(tmp_path)
    command = ScriptedExecution([completion("done")])
    turn = CustomToolCall("c", Status.FAILED, "native", "run_command", {"argv": ["false"]},
                          {"status": "failed", "returncode": 1, "stdout": "", "stderr": ""})
    source = AgentContext(turns=[Prompt("work"), turn, Prompt("continue")])

    status, result = command.run(product, source)
    assert status == Status.UNSUPPORTED and result.events == []
    assert not command.calls


def test_compacted_opencode_history_cannot_be_projected_by_native(tmp_path):
    old_prompt, old_answer = Prompt("earlier"), Answer("prior response")
    summary = Compaction("brief summary", old_answer.id, "continue after compaction")
    source = AgentContext(turns=[old_prompt, old_answer, summary, Prompt("next")])
    expected = source.toJson()
    product = harness(tmp_path)
    execution = ScriptedExecution([])
    status, _ = execution.run(product, source)
    assert status == Status.UNSUPPORTED
    assert not execution.calls and source.toJson() == expected


def test_tool_loop_delivers_completed_turns(tmp_path):
    history = [Prompt("earlier"), Answer("prior response")]
    prompt = Prompt("work")
    source = AgentContext(persist=PersistContext("base", ["instruction"]), turns=[*history, prompt])
    result = AgentResult()
    observed = []

    def finish_command():
        observed.append(tuple(result.events))
        return ExecutionResult(Status.FAILED, 3, "out", "err")

    def finish_model():
        observed.append(tuple(result.events))
        return completion("done")

    execution = ScriptedExecution([completion("working", [call()]), finish_command, finish_model])
    status, _ = execution.run(harness(tmp_path, ["run_command"]), source, result)
    assert status == Status.SUCCEEDED
    turns = result.getTurns()
    current, working, tool, final = turns
    assert current is prompt
    assert isinstance(working, Answer) and working.content == "working"
    assert isinstance(tool, BashToolCall) and tool.call_id == "c"
    assert isinstance(final, Answer) and final.content == "done"
    assert tool.status == Status.FAILED and tool.exit_code == 3 and tool.error is None
    assert (tool.stdout, tool.stderr) == ("out", "err")
    before_command, before_feedback = observed
    assert before_command == (AgentEvent(Status.UPDATED, prompt), AgentEvent(Status.UPDATED, working))
    assert before_feedback == (*before_command, AgentEvent(Status.UPDATED, tool))
    assert len(source.turns) == 6
    assert all(actual is expected for actual, expected in zip(source.turns, [*history, *turns]))
    assert source.persist.instructions == ["instruction"]
    assert execution.calls[1] == (["false"], {"stdin": ""})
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
    status, result = execution.run(harness(tmp_path, ["run_command"]), source)
    assert status == command.status
    current, turn = result.getTurns()
    assert turn.call_id == "a" and turn.status == command.status
    assert turn.exit_code == command.returncode and turn.stdout == "partial"
    assert len(source.turns) == 2 and source.turns[0] is current is prompt
    assert source.turns[1] is turn
    assert len(execution.calls) == 2


def test_command_exception_leaves_only_the_notified_prefix(tmp_path):
    prompt = Prompt("work")
    source = AgentContext(turns=[prompt])
    execution = ScriptedExecution([
        completion("working", [call("a"), call("b"), call("c")]),
        ExecutionResult(Status.SUCCEEDED, 0, "completed", ""),
        RuntimeError("execution failed"),
    ])
    status, result = execution.run(harness(tmp_path, ["run_command"]), source)
    assert status == Status.FAILED
    current, answer, tool = result.getTurns()
    assert isinstance(answer, Answer) and answer.content == "working"
    assert isinstance(tool, BashToolCall) and tool.call_id == "a" and tool.stdout == "completed"
    written_prompt, written_answer, written_tool = source.turns
    assert current is written_prompt is prompt
    assert answer is written_answer and tool is written_tool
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
    status, result = execution.run(product, source)

    assert status == Status.SUCCEEDED
    _, first, second, answer = result.getTurns()
    assert isinstance(first, BashToolCall) and isinstance(second, BashToolCall)
    assert [first.call_id, second.call_id] == ["a", "b"]
    assert isinstance(answer, Answer) and answer.content == "done"
    messages = Json.loads(execution.calls[-1][1]["stdin"])["messages"]
    assert [call["id"] for call in messages[1]["tool_calls"]] == ["a", "b"]
    assert [message["tool_call_id"] for message in messages[2:]] == ["a", "b"]
    restored = AgentContext()
    product.serializer.deserialize(restored, product.serializer.serialize(source, tmp_path))
    assert [turn.toJson() for turn in restored.turns] == [turn.toJson() for turn in source.turns]


def test_invalid_arguments_preserved_for_feedback(tmp_path):
    execution = ScriptedExecution([completion(calls=[call(arguments="not-json")]), completion("done")])
    source = AgentContext(turns=[Prompt("work")])
    status, _ = execution.run(harness(tmp_path, ["run_command"]), source)
    assert status == Status.SUCCEEDED
    assert len(execution.calls) == 2
    _, tool, _ = source.turns
    assert isinstance(tool, CustomToolCall) and tool.status == Status.FAILED
    assert tool.request == {"_native_raw_arguments": "not-json"}
    messages = Json.loads(execution.calls[-1][1]["stdin"])["messages"]
    assert messages[-2]["tool_calls"][0]["function"]["arguments"] == "not-json"
    assert Json.loads(messages[-1]["content"]) == tool.response


@pytest.mark.parametrize("name, status", [("run_command", Status.REJECTED), ("other", Status.UNSUPPORTED)])
def test_unavailable_tool_feedback_does_not_launch_command(tmp_path, name, status):
    request = call()
    request["function"]["name"] = name
    execution = ScriptedExecution([completion(calls=[request]), completion("done")])
    source = AgentContext(persist=PersistContext(tools=[ToolDesc(name)]), turns=[Prompt("work")])
    outcome, _ = execution.run(harness(tmp_path), source)
    assert outcome == Status.SUCCEEDED
    _, tool, _ = source.turns
    assert isinstance(tool, CustomToolCall) and tool.status is status
    assert len(execution.calls) == 2
    payload = json.loads(execution.calls[0][1]["stdin"])
    assert payload["tools"] == []
    assert json.loads(payload["messages"][0]["content"])["agentrig"]["tools"][0]["name"] == name
    messages = json.loads(execution.calls[1][1]["stdin"])["messages"]
    assert messages[-2]["tool_calls"] == [request]
    assert messages[-1]["tool_call_id"] == request["id"]
    assert json.loads(messages[-1]["content"]) == tool.response


def test_worker_failure_is_reported(tmp_path):
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": False, "error": "HTTP request failed with status 500"}))
    source = AgentContext(turns=[Prompt("work")])
    status, result = ScriptedExecution([worker]).run(harness(tmp_path), source)
    assert status == Status.FAILED and result.events == []


@pytest.mark.parametrize("stdout", [b'{"ok": true}', '{"ok": true, "body": {"n": 1e999}}'])
def test_invalid_worker_output_fails_the_model_turn(tmp_path, stdout):
    worker = SimpleNamespace(status=Status.SUCCEEDED, returncode=0, stdout=stdout)
    source = AgentContext(turns=[Prompt("work")])
    execution = ScriptedExecution([worker])
    status, result = execution.run(harness(tmp_path), source)
    assert status == Status.FAILED and result.events == []
    assert len(execution.calls) == 1


@pytest.mark.parametrize("status,returncode", [
    (Status.TIMEOUT, None),
    (Status.FAILED, 17),
    (Status.CANCELLED, None),
])
def test_worker_execution_failure_returns_terminal_status(tmp_path, status, returncode):
    worker = ExecutionResult(status, returncode, error="deadline" if status == Status.TIMEOUT else None)
    source = AgentContext(turns=[Prompt("private payload")])
    execution = ScriptedExecution([worker])
    outcome, result = execution.run(harness(tmp_path), source)
    assert outcome == status and result.events == []
    assert outcome.desc and "stage=transport" in outcome.desc
    assert "timeout" not in execution.calls[0][1]


@pytest.mark.parametrize("finish,calls", [
    ("length", None),
    ("unknown", None),
    (["invalid"], None),
    ("stop", [call()]),
    ("tool_calls", [{"invalid": "request"}]),
    ("tool_calls", []),
    ("tool_calls", [call(), call()]),
])
def test_protocol_failure_preserves_text_without_executing_tools(tmp_path, finish, calls):
    message = {"role": "assistant", "content": "partial", "reasoning_content": "thinking"}
    if calls is not None:
        message["tool_calls"] = calls
    worker = ExecutionResult(Status.SUCCEEDED, 0, json.dumps({"ok": True, "body": {"choices": [
        {"finish_reason": finish, "message": message}]}}))
    execution = ScriptedExecution([worker])
    source = AgentContext(turns=[Prompt("work")])
    status, result = execution.run(harness(tmp_path, ["run_command"]), source)
    assert status == Status.FAILED
    turns = result.getTurns()
    assert [(type(turn), turn.content) for turn in turns] == [
        (Prompt, "work"), (Reasoning, "thinking"), (Answer, "partial"),
    ]
    assert len(execution.calls) == 1
    assert all(actual is delivered for actual, delivered in zip(source.turns, turns, strict=True))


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
    prompt = Prompt("work")
    source = AgentContext(turns=[prompt])
    status, result = ScriptedExecution([worker]).run(harness(tmp_path), source)
    assert status == Status.FAILED
    turns = result.getTurns()
    if expected:
        current, *outputs = turns
        assert current is prompt
        assert [(type(turn), turn.content) for turn in outputs] == expected
        assert all(actual is delivered for actual, delivered in zip(source.turns, turns, strict=True))
    else:
        assert turns == []
        assert len(source.turns) == 1 and source.turns[0] is prompt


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
    status, result = ScriptedExecution([worker]).run(harness(tmp_path), source)
    assert status == Status.SUCCEEDED
    assert [(type(turn), turn.content) for turn in result.getTurns()] == [
        (Prompt, "work"), (Reasoning, "gateway reasoning"), (Answer, "final answer"),
    ]


def test_agent_owns_prompt_commit_and_main_terminal_status(tmp_path, monkeypatch):
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m")
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    builder = AgentConfigBuilder().env.workspace(tmp_path).provider.provider(spec).provider.model(model)
    timeout = ExecutionResult(Status.TIMEOUT, None, error="deadline")
    execution = ScriptedExecution([timeout, KeyboardInterrupt(), completion("one"), completion("two")])
    context = AgentContext()
    with Agent(builder) as agent:
        monkeypatch.setattr(agent.exe, "execute", execution.execute)
        timed_out = Prompt("timeout")
        failed = agent.run(context, timed_out)
        assert failed.status == Status.TIMEOUT
        assert failed.getTurns() == context.turns == []
        interrupted = agent.run(context, "interrupted")
        assert interrupted.status == Status.CANCELLED_INTERRUPT
        assert interrupted.getTurns() == context.turns == []
        prompt = Prompt("work")
        first = agent.run(context, prompt)
        second = agent.run(context, "continue")
    assert first.status == second.status == Status.SUCCEEDED
    first_prompt, first_answer = first.getTurns()
    second_prompt, second_answer = second.getTurns()
    assert first_prompt is prompt
    assert (first_answer.content, second_answer.content) == ("one", "two")
    assert all(actual is expected for actual, expected in zip(
        context.turns, (first_prompt, first_answer, second_prompt, second_answer), strict=True,
    ))
    first_sent = json.loads(execution.calls[-2][1]["stdin"])["messages"]
    assert first_sent == [{"role": "user", "content": "work"}]
    sent = json.loads(execution.calls[-1][1]["stdin"])["messages"]
    assert sent == [{"role": "user", "content": "work"},
                    {"role": "assistant", "content": "one"},
                    {"role": "user", "content": "continue"}]


def test_native_records_latest_response_token_usage(tmp_path):
    def reply_with_usage(content, usage, tool_calls=None):
        message = {"role": "assistant", "content": content}
        if tool_calls is not None:
            message["tool_calls"] = tool_calls
        body = {"choices": [{"finish_reason": "tool_calls" if tool_calls else "stop", "message": message}]}
        if usage is not None:
            body["usage"] = usage
        return ExecutionResult(Status.SUCCEEDED, 0, stdout=json.dumps({"ok": True, "body": json.dumps(body)}))

    # Chat completions usage overwrites across tool loop turns (not accumulated).
    first_call = [{"id": "c1", "type": "function", "function": {"name": "run_command", "arguments": '{"argv":["echo","hi"]}'}}]
    execution = ScriptedExecution([
        reply_with_usage(None, {"prompt_tokens": 10, "completion_tokens": 5}, tool_calls=first_call),
        ExecutionResult(Status.SUCCEEDED, 0, stdout="hi\n"),
        reply_with_usage("done", {"prompt_tokens": 20, "completion_tokens": 8}),
    ])
    status, result = execution.run(harness(tmp_path, allowed=("run_command",)), AgentContext(turns=[Prompt("work")]))
    assert status == Status.SUCCEEDED
    assert result.token_usage == 28

    # Responses-style input_tokens + output_tokens.
    execution_resp = ScriptedExecution([
        reply_with_usage("ok", {"input_tokens": 30, "output_tokens": 12}),
    ])
    status, result = execution_resp.run(harness(tmp_path), AgentContext(turns=[Prompt("work")]))
    assert status == Status.SUCCEEDED
    assert result.token_usage == 42

    # total_tokens takes precedence; missing usage stays None.
    execution_total = ScriptedExecution([
        reply_with_usage("ok", {"total_tokens": 99, "prompt_tokens": 1, "completion_tokens": 2}),
    ])
    status, result = execution_total.run(harness(tmp_path), AgentContext(turns=[Prompt("work")]))
    assert status == Status.SUCCEEDED
    assert result.token_usage == 99

    execution_none = ScriptedExecution([reply_with_usage("ok", None)])
    status, result = execution_none.run(harness(tmp_path), AgentContext(turns=[Prompt("work")]))
    assert status == Status.SUCCEEDED
    assert result.token_usage is None


@pytest.mark.unit
@pytest.mark.parametrize(("http_status", "body", "expected"), [
    (400, {"error": {"code": "context_length_exceeded", "message": "too long"}}, Status.FAILED_CONTEXT_OVERFLOW),
    (413, {"error": {"message": "This model's maximum context length is 4096 tokens."}}, Status.FAILED_CONTEXT_OVERFLOW),
    (400, {"error": {"code": "invalid_request_error", "message": "bad field"}}, Status.FAILED),
    (413, {"error": {"code": "payload_too_large", "message": "request body too large"}}, Status.FAILED),
    (500, {"error": {"code": "context_length_exceeded", "message": "server error"}}, Status.FAILED),
])
def test_native_maps_explicit_context_overflow_errors(tmp_path, http_status, body, expected):
    payload = json.dumps({"ok": False, "error": "http error", "http_status": http_status, "body": json.dumps(body)})
    execution = ScriptedExecution([ExecutionResult(Status.SUCCEEDED, 0, stdout=payload)])
    status, _ = execution.run(harness(tmp_path), AgentContext(turns=[Prompt("work")]))
    assert status == expected


def test_native_surfaces_sanitized_tool_infrastructure_failure(tmp_path):
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), "high")
    spec = ProviderSpec(
        "p", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "sk-super-secret",
        headers={"X-Custom-Auth": "Bearer hdr-secret-token"},
    )
    builder = AgentConfigBuilder().env.workspace(tmp_path)
    builder.harness.options({"allowedTools": ["run_command"]})
    builder.provider.provider(spec).provider.model(model)
    product = NativeHarnessFactory.getHarness(builder.build())

    execution = ScriptedExecution([
        completion("running", [call()]),
        ExecutionResult(
            Status.FAILED, 127, stdout="", stderr="",
            error="sandbox launch failed\nkey=sk-super-secret\thdr=Bearer hdr-secret-token\x07",
        ),
    ])
    status, result = execution.run(product, AgentContext(turns=[Prompt("work")]))
    assert status == Status.FAILED
    tool = next(turn for turn in result.getTurns() if isinstance(turn, BashToolCall))
    assert tool.status == Status.FAILED
    assert tool.error is not None
    assert "stage=tool_execution" in tool.error
    assert "returncode=127" in tool.error
    assert "sandbox launch failed" in tool.error
    assert "sk-super-secret" not in tool.error
    assert "hdr-secret-token" not in tool.error
    assert "\n" not in tool.error and "\t" not in tool.error and "\x07" not in tool.error
    assert "[REDACTED]" in tool.error
