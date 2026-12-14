"""Native API-format projection and response translation."""

import json
from pathlib import Path
import pytest

from agentrig import Json
from agentrig.harness.native import NativeContext, NativeSerializer
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, CustomToolCall, CustomToolDesc, PersistContext, Prompt,
    Reasoning, ReasoningState, ToolDesc,
)
from agentrig.utils.misc import Status

pytestmark = pytest.mark.unit


def test_skills_and_files_use_workspace_and_reject_unknown(tmp_path):
    (tmp_path / "material.txt").write_text("material", encoding="utf-8")
    (tmp_path / "skill.md").write_text("skill", encoding="utf-8")
    persist = PersistContext(system="base", instructions=["material.txt", Path("material.txt"), "last"],
                             tools=[ToolDesc("read", parameters={"type": "object"}, strict=False)],
                             skills={"review": ("check", Path("skill.md")), "inline": ("cue", "skill.md")})
    context = AgentContext(persist=persist, turns=[
        Prompt("work", ["material.txt"], ["review", "inline"]),
    ])
    serializer = NativeSerializer()
    native = serializer.serialize(context, tmp_path)
    message = Json.loads(native.messages[1]["content"])["agentrig"]
    assert message["files"][0]["content"] == "material"
    path_skill, inline_skill = message["skills"]
    assert path_skill["path"] == str(tmp_path / "skill.md")
    assert inline_skill == {"name": "inline", "cue": "cue", "content": "skill.md"}
    target = AgentContext()
    fragment, (prompt,) = serializer.deserialize(target, native)
    assert target.persist.toJson() == fragment.toJson() == context.persist.toJson()
    assert target.persist.tools[0] is fragment.tools[0]
    assert target.turns[0] is prompt and prompt.toJson() == context.turns[0].toJson()
    context.turns.append(Prompt("bad", skills=["missing"]))
    with pytest.raises(ValueError):
        serializer.serialize(context, tmp_path)
    context.turns.pop()
    context.persist.skills["broken"] = ("missing", Path("missing-skill"))
    with pytest.raises(ValueError):
        serializer.serialize(context, tmp_path)


def test_stateless_translation_and_command_replay(tmp_path):
    serializer = NativeSerializer()
    context = AgentContext(turns=[Prompt("work")])
    native = serializer.serialize(context, tmp_path)
    native.messages.append({"role": "assistant", "reasoning_content": "thinking", "content": "working",
        "tool_calls": [{"id": "c", "type": "function", "function": {"name": "run_command",
            "arguments": json.dumps({"argv": ["printf", "a b"], "input": "data"})}}]})
    target = AgentContext(persist=PersistContext(system="existing"))
    _, (prompt,) = serializer.deserialize(target, NativeContext(native.messages[:1]))
    with pytest.raises(ValueError):
        serializer.deserialize(target, NativeContext(native.messages[1:]))
    assert target.turns == [prompt] and target.persist.system == "existing"
    native.messages.append({"role": "tool", "tool_call_id": "c", "content": json.dumps(
        {"status": "failed", "error": None, "returncode": 3, "stdout": "out", "stderr": "err"})})
    persist, translated = serializer.deserialize(target, NativeContext(native.messages[1:]))
    assert persist is None
    assert all(turn is target.turns[index + 1] for index, turn in enumerate(translated))
    assert [type(turn) for turn in translated] == [Reasoning, Answer, BashToolCall]
    tool = translated[-1]
    assert isinstance(tool, BashToolCall)
    assert (tool.command, tool.input, tool.exit_code, tool.stdout, tool.stderr, tool.status) == (
        "printf 'a b'", "data", 3, "out", "err", Status.FAILED)
    assert len(context.turns) == 1
    replay = serializer.serialize(target, tmp_path)
    assert Json.loads(replay.messages[2]["tool_calls"][0]["function"]["arguments"]) == {
        "argv": ["printf", "a b"], "input": "data"}
    other = AgentContext()
    serializer.deserialize(other, replay)
    assert [turn.toJson() for turn in other.turns] == [turn.toJson() for turn in target.turns]


def test_persist_only_merge_and_plain_native_messages(tmp_path):
    serializer = NativeSerializer()
    target = AgentContext(persist=PersistContext("old", ["prior"], [ToolDesc("prior")], {"s": ("old", "body")}))
    source = AgentContext(persist=PersistContext("new", ["extra"], [ToolDesc("extra")], {"s": ("new", "body")}))
    projected = serializer.serialize(source, tmp_path)
    for _ in range(2):
        persist, turns = serializer.deserialize(target, projected)
        assert persist.system == "new" and turns is None
        assert target.persist.tools[-1] is persist.tools[0]
    assert target.persist.instructions == ["prior", "extra", "extra"]
    assert target.persist.skills == {"s": ("new", "body")}
    assert serializer.deserialize(target, NativeContext([])) == (None, None)
    _, turns = serializer.deserialize(target, NativeContext([
        {"role": "system", "content": "native system"}, {"role": "user", "content": "native user"},
        {"role": "assistant", "reasoning": "plan", "content": "reply"},
    ]))
    assert target.persist.system == "native system"
    assert [turn.content for turn in turns] == ["native user", "plan", "reply"]


def test_json_prompt_and_unsupported_declaration(tmp_path):
    serializer = NativeSerializer()
    literal = '{"agentrig":{"content":"literal","files":[],"skills":[]}}'
    original = AgentContext(turns=[Prompt(literal)])
    target = AgentContext()
    serializer.deserialize(target, serializer.serialize(original, tmp_path))
    assert target.turns[0].toJson() == original.turns[0].toJson()
    original.persist.tools.append(CustomToolDesc("other", {"namespace": "example"}, name="foreign"))
    with pytest.raises(NotImplementedError):
        serializer.serialize(original, tmp_path)


def test_unmatched_tool_reply_leaves_target_unchanged():
    serializer = NativeSerializer()
    target = AgentContext(persist=PersistContext("old"), turns=[Prompt("previous")])
    expected = target.toJson()
    with pytest.raises(ValueError):
        serializer.deserialize(target, NativeContext([
            {"role": "system", "content": "new"},
            {"role": "user", "content": "next"},
            {"role": "assistant", "tool_calls": [{"id": "a", "type": "function",
                "function": {"name": "run_command", "arguments": '{"argv":["pwd"]}'}}]},
            {"role": "tool", "tool_call_id": "b", "content": '{"returncode":0,"stdout":"","stderr":""}'},
        ]))
    assert target.toJson() == expected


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
    _, (_, tool) = native.deserialize(AgentContext(), native_ctx)
    assert isinstance(tool, BashToolCall)
    assert tool.input is None and tool.command == "pytest -q"

    shared = AgentContext(turns=[Prompt("run tests"), tool, Prompt("continue")])
    oc_ctx = opencode.serialize(shared, tmp_path)
    tool_parts = [p for m in oc_ctx.document["messages"] for p in m["parts"] if p["type"] == "tool"]
    assert len(tool_parts) == 1 and tool_parts[0]["tool"] == "bash"
    assert tool_parts[0]["state"]["input"] == {"command": "pytest -q"}

    # OpenCode bash output replays cleanly in Native (with input=None).
    prompt = Prompt("list")
    shared = AgentContext(turns=[prompt])
    exported = opencode.serialize(shared, tmp_path)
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
    _, (oc_tool,) = opencode.deserialize(shared, exported)
    assert isinstance(oc_tool, BashToolCall)
    assert shared.turns == [prompt, oc_tool]
    shared.turns.append(Prompt("next"))
    replayed_native = native.serialize(shared, tmp_path)
    assert Json.loads(replayed_native.messages[1]["tool_calls"][0]["function"]["arguments"]) == {"argv": ["ls", "-la"]}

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
    _, (_, restored) = serializer.deserialize(AgentContext(), source)
    assert restored.status is status


def test_native_custom_response_roundtrip_preserves_original_payload(tmp_path):
    serializer = NativeSerializer()
    turn = CustomToolCall(
        "c", Status.FAILED, "native", "run_command", {"_native_raw_arguments": "{"},
        {"status": "failed", "details": {"offset": 1}},
    )
    source = serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)
    _, (_, restored) = serializer.deserialize(AgentContext(), source)

    assert isinstance(restored, CustomToolCall)
    assert (restored.call_id, restored.status, restored.error) == (turn.call_id, turn.status, turn.error)
    assert restored.request == turn.request
    assert restored.response == turn.response
