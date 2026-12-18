"""Native API-format projection and response translation."""

import json
from pathlib import Path
import pytest

from agentrig import File, Json
from agentrig.harness.native import NativeContext, NativeSerializer
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, CustomToolCall, CustomToolDesc, PersistContext, Prompt,
    ReadToolCall, Reasoning, ReasoningState, ToolDesc,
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
        Prompt(["work", tmp_path / "material.txt", {"review", "inline"}, "last"]),
    ])
    serializer = NativeSerializer()
    native = serializer.serialize(context, tmp_path)
    first, material, inline, path, last = native.messages[1]["content"]
    assert first == {"type": "text", "text": "work"}
    assert material == {"type": "text", "text": f"File: {tmp_path / 'material.txt'}\nmaterial"}
    path_skill, inline_skill = (Json.loads(part["text"])["skill"] for part in (path, inline))
    assert path_skill["path"] == str(tmp_path / "skill.md")
    assert inline_skill == {"name": "inline", "cue": "cue", "content": "skill.md"}
    assert last == {"type": "text", "text": "last"}
    target = AgentContext()
    fragment, (prompt,) = serializer.deserialize(target, native)
    assert target.persist.toJson() == fragment.toJson() == context.persist.toJson()
    assert target.persist.tools[0] is not fragment.tools[0]
    assert target.persist.tools[0].toJson() == fragment.tools[0].toJson()
    assert target.turns[0] is prompt and prompt.toJson() == context.turns[0].toJson()
    context.turns.append(Prompt(["bad", {"missing"}]))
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


def test_persist_only_fragments_merge_on_each_import(tmp_path):
    serializer = NativeSerializer()
    target = AgentContext(persist=PersistContext("old", ["prior"], [ToolDesc("prior")], {"s": ("old", "body")}))
    source = AgentContext(persist=PersistContext("new", ["extra"], [ToolDesc("extra")], {"s": ("new", "body")}))
    projected = serializer.serialize(source, tmp_path)
    for _ in range(2):
        persist, turns = serializer.deserialize(target, projected)
        assert persist.system == "new" and turns is None
        assert target.persist.tools[-1] is not persist.tools[0]
        assert target.persist.tools[-1].toJson() == persist.tools[0].toJson()
    assert target.persist.instructions == ["prior", "extra", "extra"]
    assert target.persist.skills == {"s": ("new", "body")}


def test_json_prompt_and_unsupported_declaration(tmp_path):
    serializer = NativeSerializer()
    literal = '{"agentrig":{"content":"literal","files":[],"skills":[]}}'
    original = AgentContext(persist=PersistContext('{"agentrig":null}'), turns=[Prompt(literal)])
    target = AgentContext()
    native = serializer.serialize(original, tmp_path)
    assert native.messages[1]["content"] == literal
    serializer.deserialize(target, native)
    assert target.persist.system == original.persist.system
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


@pytest.mark.parametrize("conflict", ["existing", "fragment", "invalid-id", "order"])
def test_invalid_increment_leaves_history_unchanged(conflict):
    prompt, answer = Prompt("previous"), Answer("reply")
    target = AgentContext(persist=PersistContext("old"), turns=[prompt, answer])
    messages = [{"role": "system", "content": "new system"}]
    error = ValueError
    if conflict == "order":
        messages.append({"role": "assistant", "reasoning_content": "too late"})
        error = NotImplementedError
    else:
        identifier = {"existing": prompt.id, "fragment": "new", "invalid-id": None}[conflict]
        messages.extend([
            {"role": "user", "content": "new", "_turn_ids": ["new"]},
            {"role": "assistant", "content": "reply", "_turn_ids": [identifier]},
        ])
    with pytest.raises(error):
        NativeSerializer().deserialize(target, NativeContext(messages))
    assert target.persist.system == "old"
    assert len(target.turns) == 2 and target.turns[0] is prompt and target.turns[1] is answer


def test_unsupported_turn_and_missing_file_fail(tmp_path):
    serializer = NativeSerializer()
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("work"), Reasoning(ReasoningState.SUMMARY, "summary")]), tmp_path)
    material = tmp_path / "material.txt"
    material.touch()
    context = AgentContext(turns=[Prompt(["work", material])])
    material.unlink()
    with pytest.raises(ValueError):
        serializer.serialize(context, tmp_path)


def test_native_does_not_replay_foreign_read_as_user_input(tmp_path):
    attachment = tmp_path / "picture.png"
    attachment.touch()
    read = ReadToolCall("read", Status.SUCCEEDED, attachment, [File(attachment)], False)
    context = AgentContext(turns=[Prompt("read it"), read, Prompt("continue")])
    with pytest.raises(NotImplementedError, match="ReadToolCall"):
        NativeSerializer().serialize(context, tmp_path)
    assert context.turns[1] is read


def test_native_sends_svg_as_source_text(tmp_path):
    svg = tmp_path / "icon.png"
    source = '<svg xmlns="http://www.w3.org/2000/svg">\r\n</svg>'
    svg.write_bytes(source.encode("utf-8"))
    native = NativeSerializer().serialize(AgentContext(turns=[Prompt([svg])]), tmp_path)
    assert native.messages[0]["content"] == [{"type": "text", "text": f"File: {svg}\n{source}"}]


def test_native_keeps_data_prefixed_file_as_text(tmp_path):
    path = tmp_path / "notes.pdf"
    text = "data:text/plain;base64,SGVsbG8="
    path.write_text(text, encoding="utf-8")
    serializer = NativeSerializer()
    native = serializer.serialize(AgentContext(turns=[Prompt([path])]), tmp_path)
    assert native.messages[0]["content"] == [{"type": "text", "text": f"File: {path}\n{text}"}]

    context = AgentContext(persist=PersistContext(instructions=[Path(path.name)]))
    literal = "data:application/pdf;base64,SGVsbG8="
    path.write_text(literal, encoding="utf-8")
    native = serializer.serialize(context, tmp_path)
    assert Json.loads(native.messages[0]["content"])["agentrig"]["instructions"][0]["content"] == literal
    path.write_bytes(b"%PDF-1.4\nstartxref\n0\n%%EOF\n")
    with pytest.raises(ValueError, match="instruction must be UTF-8 text"):
        serializer.serialize(context, tmp_path)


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

    # OpenCode cannot replay nonempty stdin or separate stderr without loss.
    for tool in (
        BashToolCall("c3", Status.SUCCEEDED, "cat", "hi", "", input="hi", exit_code=0),
        BashToolCall("c4", Status.FAILED, "cmd", "", "err", exit_code=1),
    ):
        with pytest.raises(NotImplementedError):
            opencode.serialize(AgentContext(turns=[Prompt("go"), tool]), tmp_path)


@pytest.mark.parametrize("status", [
    Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.TIMEOUT, Status.REJECTED, Status.UNSUPPORTED,
])
def test_native_terminal_status_roundtrip(tmp_path, status):
    serializer = NativeSerializer()
    turn = BashToolCall("c", status, "pwd", "", "", exit_code=0 if status is Status.SUCCEEDED else None)
    source = serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)
    _, (_, restored) = serializer.deserialize(AgentContext(), source)
    assert restored.status is status


@pytest.mark.parametrize("request_payload,wire_arguments", [
    ({"_native_raw_arguments": "{"}, "{"),
    ({"_native_raw_arguments": "{}"}, '{"_native_raw_arguments": "{}"}'),
    ({"argv": []}, '{"argv": []}'),
    ({"argv": ["pwd"]}, '{"argv": ["pwd"]}'),
])
def test_native_custom_response_roundtrip_preserves_original_payload(tmp_path, request_payload, wire_arguments):
    serializer = NativeSerializer()
    turn = CustomToolCall(
        "c", Status.FAILED, "native", "run_command", request_payload,
        {"status": "failed", "error": "rejected", "details": {"offset": 1}}, "rejected",
    )
    source = serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)
    _, (_, restored) = serializer.deserialize(AgentContext(), source)

    arguments = source.messages[1]["tool_calls"][0]["function"]["arguments"]
    if wire_arguments == "{":
        assert arguments == wire_arguments
    else:
        assert Json.loads(arguments) == Json.loads(wire_arguments)
    assert restored.toJson() == turn.toJson()


@pytest.mark.parametrize("response", [
    {"status": "rejected"},
    {"status": "failed", "error": "different"},
    {"status": "failed", "returncode": 1},
])
def test_native_rejects_lossy_custom_receipts(tmp_path, response):
    turn = CustomToolCall("c", Status.FAILED, "native", "run_command", {"argv": ["pwd"]}, response)
    with pytest.raises(NotImplementedError):
        NativeSerializer().serialize(AgentContext(turns=[turn]), tmp_path)
