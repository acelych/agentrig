"""Native API-format projection and response translation."""

import json
from pathlib import Path
import pytest

from agentrig import Json
from agentrig.harness.native import NativeSerializer
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, CustomToolCall, PersistContext, Prompt, Reasoning,
    ReasoningState, SystemContext,
)
from agentrig.utils.misc import Status

pytestmark = pytest.mark.unit


def test_skills_and_files_use_workspace_and_reject_unknown(tmp_path):
    (tmp_path / "material.txt").write_text("material", encoding="utf-8")
    (tmp_path / "skill.md").write_text("skill", encoding="utf-8")
    system = SystemContext(skills={"review": ("check", "skill.md")})
    context = AgentContext(persist=PersistContext(system=system), turns=[
        Prompt("work", ["material.txt"], ["review"]),
    ])
    serializer = NativeSerializer()
    message = Json.loads(serializer.serialize(context, tmp_path).messages[1]["content"])
    assert message["files"][0]["content"] == "material"
    assert message["skills"] == [{"name": "review", "cue": "check", "path": str(tmp_path / "skill.md")}]
    context.turns.append(Prompt("bad", skills=["missing"]))
    with pytest.raises(ValueError):
        serializer.serialize(context, tmp_path)
    context.turns.pop()
    context.persist.system.skills["broken"] = ("missing", Path("missing-skill"))
    with pytest.raises(ValueError, match="Skill path is missing or invalid"):
        serializer.serialize(context, tmp_path)


def test_stateless_translation_and_command_replay(tmp_path):
    serializer = NativeSerializer()
    context = AgentContext(turns=[Prompt("work")])
    native = serializer.serialize(context, tmp_path)
    assert vars(native).keys() == {"messages"}
    native.messages.append({"role": "assistant", "reasoning_content": "thinking", "content": "working",
        "tool_calls": [{"id": "c", "type": "function", "function": {"name": "run_command",
            "arguments": json.dumps({"argv": ["printf", "a b"], "input": "data"})}}]})
    first = serializer.deserialize(native)
    assert [type(t) for t in first] == [Reasoning, Answer]
    assert [type(t) for t in serializer.deserialize(native)] == [Reasoning, Answer]
    native.messages.append({"role": "tool", "tool_call_id": "c", "content": json.dumps(
        {"status": "failed", "error": None, "returncode": 3, "stdout": "out", "stderr": "err"})})
    translated = serializer.deserialize(native)
    assert [type(turn) for turn in translated] == [Reasoning, Answer, BashToolCall]
    tool = translated[-1]
    assert isinstance(tool, BashToolCall)
    assert (tool.command, tool.input, tool.exit_code, tool.stdout, tool.stderr, tool.status) == (
        "printf 'a b'", "data", 3, "out", "err", Status.FAILED)
    assert len(context.turns) == 1
    replay = serializer.serialize(AgentContext(turns=[Prompt("work"), *first, tool]), tmp_path)
    assert Json.loads(replay.messages[2]["tool_calls"][0]["function"]["arguments"]) == {
        "argv": ["printf", "a b"], "input": "data"}
    assert [type(turn) for turn in serializer.deserialize(native)] == [Reasoning, Answer, BashToolCall]


def test_unsupported_turn_and_missing_file_fail(tmp_path):
    serializer = NativeSerializer()
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("work"), Reasoning(ReasoningState.SUMMARY, "summary")]), tmp_path)
    with pytest.raises(ValueError):
        serializer.serialize(AgentContext(turns=[Prompt("work", ["missing"])]), tmp_path)


def test_bash_tool_call_interoperates_between_native_and_opencode(tmp_path):
    from agentrig.harness.entry.opencode import OpenCodeSerializer

    native = NativeSerializer()
    opencode = OpenCodeSerializer()

    # Native run_command without stdin produces canonical input=None and replays cleanly in OpenCode.
    native_ctx = native.serialize(AgentContext(turns=[Prompt("run tests")]), tmp_path)
    native_ctx.messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "run_command", "arguments": json.dumps({"argv": ["pytest", "-q"]}),
        }}],
    })
    native_ctx.messages.append({
        "role": "tool", "tool_call_id": "c1",
        "content": json.dumps({"returncode": 0, "stdout": "ok\n", "stderr": ""}),
    })
    tool, = native.deserialize(native_ctx)
    assert isinstance(tool, BashToolCall)
    assert tool.input is None and tool.command == "pytest -q"

    shared = AgentContext(turns=[Prompt("run tests"), tool, Prompt("continue")])
    oc_ctx = opencode.serialize(shared, tmp_path)
    tool_parts = [p for m in oc_ctx.document["messages"] for p in m["parts"] if p["type"] == "tool"]
    assert len(tool_parts) == 1 and tool_parts[0]["tool"] == "bash"
    assert tool_parts[0]["state"]["input"] == {"command": "pytest -q"}

    # OpenCode bash output replays cleanly in Native (with input=None).
    exported = opencode.serialize(AgentContext(turns=[Prompt("list")]), tmp_path)
    session = exported.session_id
    exported.readExport({"info": {"id": session}, "messages": [
        {
            "info": {"id": "prompt", "sessionID": session, "role": "user"},
            "parts": [{"id": "prompt-text", "sessionID": session, "messageID": "prompt",
                       "type": "text", "text": "list"}],
        },
        {
            "info": {"id": "reply", "sessionID": session, "role": "assistant", "parentID": "prompt"},
            "parts": [{
                "id": "part", "sessionID": session, "messageID": "reply",
                "type": "tool", "tool": "bash", "callID": "c2",
                "state": {"status": "completed", "input": {"command": "ls -la"},
                          "output": "files\n", "metadata": {"output": "files\n", "exit": 0, "truncated": False}},
            }],
        },
    ]})
    oc_tool, = opencode.deserialize(exported)
    assert isinstance(oc_tool, BashToolCall)
    replayed_native = native.serialize(AgentContext(turns=[Prompt("list"), oc_tool, Prompt("next")]), tmp_path)
    assert Json.loads(replayed_native.messages[2]["tool_calls"][0]["function"]["arguments"]) == {"argv": ["ls", "-la"]}

    # Empty string input="" is treated equivalently to no stdin by OpenCode, while non-empty input/stderr still fail-close.
    empty_in = BashToolCall("c3", Status.SUCCEEDED, "pwd", "/tmp\n", "", input="", exit_code=0)
    assert opencode.serialize(AgentContext(turns=[Prompt("go"), empty_in]), tmp_path) is not None
    with pytest.raises(NotImplementedError):
        opencode.serialize(AgentContext(turns=[Prompt("go"), BashToolCall("c4", Status.SUCCEEDED, "cat", "hi", "", input="hi", exit_code=0)]), tmp_path)
    with pytest.raises(NotImplementedError):
        opencode.serialize(AgentContext(turns=[Prompt("go"), BashToolCall("c5", Status.FAILED, "cmd", "", "err", input=None, exit_code=1)]), tmp_path)


@pytest.mark.parametrize("status", [
    Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.TIMEOUT, Status.REJECTED, Status.UNSUPPORTED,
])
def test_native_terminal_status_roundtrip(tmp_path, status):
    serializer = NativeSerializer()
    turn = BashToolCall("c", status, "pwd", "", "", exit_code=0 if status is Status.SUCCEEDED else None)
    source = serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)
    restored, = serializer.deserialize(source)
    assert restored.status is status


def test_native_custom_response_roundtrip_preserves_original_payload(tmp_path):
    serializer = NativeSerializer()
    turn = CustomToolCall(
        "c", Status.FAILED, "native", "run_command", {"_native_raw_arguments": "{"},
        {"status": "failed", "details": {"offset": 1}},
    )
    source = serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)
    restored, = serializer.deserialize(source)

    assert isinstance(restored, CustomToolCall)
    assert (restored.call_id, restored.status, restored.error) == (turn.call_id, turn.status, turn.error)
    assert restored.request == turn.request
    assert restored.response == turn.response
