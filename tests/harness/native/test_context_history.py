"""Native projection and incremental history translation."""

import json
import pytest

from agentrig.harness.native import NativeSerializer
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, PersistContext, Prompt, Reasoning,
    ReasoningState, SystemContext, ToolStatus,
)

pytestmark = pytest.mark.unit


def test_skills_and_files_use_workspace_and_reject_unknown(tmp_path):
    (tmp_path / "material.txt").write_text("material", encoding="utf-8")
    (tmp_path / "skill.md").write_text("skill", encoding="utf-8")
    system = SystemContext(skills={"review": ("check", "skill.md")})
    context = AgentContext(persist=PersistContext(system=system), turns=[
        Prompt("work", ["material.txt"], ["review"]),
    ])
    serializer = NativeSerializer()
    message = json.loads(serializer.serialize(context, tmp_path).messages[1]["content"])
    assert message["files"][0]["content"] == "material"
    assert message["skills"] == [{"name": "review", "cue": "check", "path": str(tmp_path / "skill.md")}]
    context.turns.append(Prompt("bad", skills=["missing"]))
    with pytest.raises(ValueError, match="Unregistered skill"):
        serializer.serialize(context, tmp_path)


def test_incremental_translation_and_command_replay(tmp_path):
    serializer = NativeSerializer()
    context = AgentContext(turns=[Prompt("work")])
    native = serializer.serialize(context, tmp_path)
    native.messages.append({"role": "assistant", "reasoning_content": "thinking", "content": "working",
        "tool_calls": [{"id": "c", "type": "function", "function": {"name": "run_command",
            "arguments": json.dumps({"argv": ["printf", "a b"], "input": "data"})}}]})
    first = serializer.deserialize(native)
    assert [type(t) for t in first] == [Reasoning, Answer]
    assert serializer.deserialize(native) == []
    native.messages.append({"role": "tool", "tool_call_id": "c", "content": json.dumps(
        {"returncode": 3, "stdout": "out", "stderr": "err"})})
    tool, = serializer.deserialize(native)
    assert isinstance(tool, BashToolCall)
    assert (tool.command, tool.input, tool.exit_code, tool.stdout, tool.stderr, tool.status) == (
        "printf 'a b'", "data", 3, "out", "err", ToolStatus.SUCCEEDED)
    assert len(context.turns) == 1
    replay = serializer.serialize(AgentContext(turns=[Prompt("work"), *first, tool]), tmp_path)
    assert json.loads(replay.messages[2]["tool_calls"][0]["function"]["arguments"]) == {
        "argv": ["printf", "a b"], "input": "data"}
    assert serializer.deserialize(native) == []


def test_unsupported_turn_and_missing_file_fail(tmp_path):
    serializer = NativeSerializer()
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("work"), Reasoning(ReasoningState.SUMMARY, "summary")]), tmp_path)
    with pytest.raises(ValueError):
        serializer.serialize(AgentContext(turns=[Prompt("work", ["missing"])]), tmp_path)
