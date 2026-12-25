"""OpenCode product protocol tests using a scripted execution."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
import warnings

import pytest

from agentrig import File, Json
from agentrig.harness.entry import OpenCodeHarnessFactory, OpenCodeSerializer
from agentrig.harness.entry.opencode.serializer import OpenCodeContext
from agentrig.utils.config import AgentConfig, ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import (AgentContext, Answer, BashToolCall, Compaction,
    CustomToolCall, CustomToolDesc, EditToolCall, GlobToolCall, GrepToolCall, PersistContext, Prompt,
    ReadToolCall, Reasoning, ReasoningState, SkillToolCall, SubagentToolCall, ToolDesc, WebFetchToolCall, WriteToolCall)
from agentrig.utils.result import AgentResult
from agentrig.utils.misc import Status
from agentrig.exec import Execution, ExecutionResult

def agentConfig(workspace, *, options=None, spec=None, model=None, mode="host",
                paths=(), env_vals=None, owned_paths=None):
    home = workspace.parent / (workspace.name + "-agentrig")
    values = {} if env_vals is None else env_vals
    builder = AgentConfigBuilder().harness.name("opencode")
    if options is not None:
        builder.harness.options(options)
    effective_paths = tuple(paths)
    effective_owned = () if owned_paths is None else tuple(owned_paths)
    if mode == "sandbox" and owned_paths is None:
        cache = (home / "cache" / "opencode" / "agent-test").absolute()
        cache.mkdir(parents=True)
        effective_paths = (*effective_paths, (cache, True))
        effective_owned = (cache,)
    runtime_env = EnvConfig(
        workspace, paths=effective_paths, env_vals=values, mode=mode,
        owned_paths=effective_owned, home=home, home_contexts=home / "contexts",
        home_cache=home / "cache",
    )
    return AgentConfig(
        harness=HarnessConfig("opencode", builder.harness.options()),
        provider=ProviderConfig(spec, model),
        env=runtime_env,
        builder=builder,
    )


@pytest.fixture(autouse=True)
def opencodeExecutable(monkeypatch):
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env_vals: Path("/opt/opencode")),
    )


@pytest.fixture
def isolatedOpenCodeDefaults(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    monkeypatch.setattr(OpenCodeHarnessFactory, "getProvidedModelList", classmethod(lambda cls: ()))
    return AgentConfigBuilder()


@pytest.mark.integration
def test_default_reads_explicit_config_and_selects_model_variant(isolatedOpenCodeDefaults, monkeypatch, tmp_path):
    builder = isolatedOpenCodeDefaults
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps({"agent": "build", "permission": "allow",
                                "model": "vendor/model", "variant": "high"}), encoding="utf-8")
    model = ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "model", ("high",), None, 8192, 512)
    calls = []
    def models(cls):
        calls.append(True)
        return (model,)
    monkeypatch.setattr(OpenCodeHarnessFactory, "getProvidedModelList", classmethod(models))
    monkeypatch.setenv("OPENCODE_CONFIG", str(path))

    builder.harness.default(OpenCodeHarnessFactory)

    assert builder.harness.name() == "opencode"
    assert builder.harness.options() == {"npmOffline": True, "agent": "build", "permissions": {"*": "allow", "question": "deny"}}
    assert builder.provider.model() == model.selectEffort("high")
    assert calls == [True]


@pytest.mark.integration
def test_default_missing_config_allows_commands_without_question(isolatedOpenCodeDefaults):
    builder = isolatedOpenCodeDefaults
    builder.harness.default(OpenCodeHarnessFactory)
    assert builder.harness.options()["permissions"] == {"*": "allow", "question": "deny"}
    assert builder.provider.model() is None


@pytest.mark.integration
@pytest.mark.parametrize("permission", ["ask", {"question": "allow", "q*": "allow", "bash": "ask"}])
def test_default_ask_permissions_allow_commands_and_validate(isolatedOpenCodeDefaults, monkeypatch, tmp_path, permission):
    builder = isolatedOpenCodeDefaults.env.mode("sandbox")
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps({"permission": permission}), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(path))
    builder.harness.default(OpenCodeHarnessFactory)
    assert list(builder.harness.options()["permissions"].items())[-1] == ("question", "deny")
    OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.integration
@pytest.mark.parametrize("permission", [
    None, ["ask"], {"*": "ask", "bash": {"safe *": True}},
    {"*": "ask", "bash": {"safe *": {"*": "ask"}}}, {"*": "ask", "question": {"*": "allow"}},
])
def test_default_invalid_permission_fails_closed(isolatedOpenCodeDefaults, monkeypatch, tmp_path, permission):
    builder = isolatedOpenCodeDefaults
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps({"permission": permission}), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(path))
    with pytest.warns(UserWarning) as recorded:
        builder.harness.default(OpenCodeHarnessFactory)
    assert len(recorded) == 1
    assert builder.harness.options()["permissions"] == {"*": "deny", "question": "deny"}


@pytest.mark.integration
def test_default_invalid_explicit_config_fails(isolatedOpenCodeDefaults, monkeypatch, tmp_path):
    builder = isolatedOpenCodeDefaults
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "missing.json"))
    with pytest.raises((ValueError, OSError)):
        builder.harness.default(OpenCodeHarnessFactory)


@pytest.mark.integration
def test_default_uses_host_xdg_and_clears_previous_model(isolatedOpenCodeDefaults, monkeypatch, tmp_path):
    builder = isolatedOpenCodeDefaults
    xdg = tmp_path / "builder-config"
    path = xdg / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"default_agent": "review", "agent": {"review": {"permission": "ask"}},
                                "permission": "deny"}), encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    builder.provider.model(ModelSpec("old", ApiFormat.OPENAI, "old-model"))
    builder.harness.default(OpenCodeHarnessFactory)
    assert builder.harness.options() == {"npmOffline": True, "agent": "review", "permissions": {"*": "allow", "question": "deny"}}
    assert builder.provider.model() is None


@pytest.mark.integration
def test_projection_rejects_unsupported_reasoning_and_missing_files(tmp_path):
    serializer = OpenCodeSerializer()
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Reasoning(ReasoningState.SUMMARY, "summary"), Prompt("go")]), tmp_path)
    material = tmp_path / "missing.txt"
    material.touch()
    prompt = Prompt(["go", material])
    material.unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        serializer.serialize(AgentContext(turns=[prompt]), tmp_path)
    context = AgentContext()
    context.persist.instructions.append(Path("CLAUDE.md"))
    with pytest.raises(ValueError):
        serializer.serialize(context, tmp_path)


def toolFromExport(tmp_path, tool, state, *, include_parent_session=False):
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    if include_parent_session:
        state = {**state, "metadata": {**state["metadata"], "parentSessionId": product.session_id}}
    readReply(product, {
        "info": {"id": "msg_new", "role": "assistant"},
        "parts": [{"id": "part", "type": "tool", "tool": tool, "callID": "call", "state": state}],
    })
    return serializer, translatedTurns(serializer, target, product)[-1]


def translatedTurns(serializer, target, product):
    return serializer.deserialize(target, product)[1] or []


def replayedPart(serializer, tmp_path, turn):
    replay = serializer.serialize(
        AgentContext(turns=[Prompt("old"), turn, Prompt("next")]), tmp_path,
    )
    return replay.document["messages"][-1]["parts"][0]


@pytest.mark.unit
def test_read_attachment_changed_to_text_rejects_replay(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "image.png").write_text("not an image", encoding="utf-8")
    state = {
        "status": "completed", "input": {"filePath": "image.png"},
        "output": "Image read successfully", "metadata": {"truncated": False},
        "attachments": [{"type": "file", "mime": "image/png", "url": "data:image/png;base64,AA=="}],
    }
    with pytest.raises(NotImplementedError, match="disagrees with the source file"):
        toolFromExport(workspace, "read", state)


@pytest.mark.unit
def test_read_attachment_cannot_reopen_a_symlink_outside_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.touch()
    linked = workspace / "linked.png"
    linked.symlink_to(outside)
    monkeypatch.setattr(File, "toDataUrl", lambda *_: pytest.fail("OpenCode tried to reopen the tool path"))
    state = {
        "status": "completed", "input": {"filePath": linked.name},
        "output": "Image read successfully", "metadata": {"truncated": False},
        "attachments": [{"type": "file", "mime": "image/png", "url": "data:image/png;base64,AA=="}],
    }
    with pytest.raises(NotImplementedError, match="outside the workspace"):
        toolFromExport(workspace, "read", state)


def nativeMessage(session, identifier, role, parts, **info):
    return {"info": {"id": identifier, "sessionID": session, "role": role, **info},
            "parts": [{**part, "sessionID": session, "messageID": identifier} for part in parts]}


def nativePrompt(session, text):
    return nativeMessage(session, "msg_prompt", "user", [{"id": "prt_prompt", "type": "text", "text": text}])


def readReply(product, reply):
    parent = nativePrompt(product.session_id, product.message)
    reply = nativeMessage(product.session_id, reply["info"]["id"], "assistant", reply["parts"],
                          parentID=parent["info"]["id"])
    product.readExport({"info": {"id": product.session_id}, "messages": [parent, reply]})


@pytest.mark.unit
def test_complete_import_and_explicit_persist_fragment_merge(tmp_path):
    serializer = OpenCodeSerializer()
    session = "ses_full"
    messages = [
        nativePrompt(session, "first"),
        nativeMessage(session, "reply1", "assistant", [
            {"id": "text1", "type": "text", "text": "answer one", "time": {"end": 2}},
        ], parentID="msg_prompt", finish="stop"),
        nativeMessage(session, "user2", "user", [{"id": "text2", "type": "text", "text": "second"}]),
        nativeMessage(session, "reply2", "assistant", [
            {"id": "text3", "type": "text", "text": "answer two", "time": {"end": 3}},
        ], parentID="user2", finish="stop"),
    ]
    source = OpenCodeContext({"info": {"id": session}, "messages": messages}, None, None, tmp_path)
    target = AgentContext()
    persist, turns = serializer.deserialize(target, source)
    assert persist is None and target.persist.system is None
    assert [turn.content for turn in turns] == ["first", "answer one", "second", "answer two"]
    assert all(added is stored for added, stored in zip(turns, target.turns, strict=True))

    schema = {"type": "object"}
    target.persist = PersistContext("base", ["earlier"], [ToolDesc("existing")], {"kept": ("cue", "body")})
    persist_fragment = PersistContext("replacement", [Path("literal-path"), "literal-path"], [
        CustomToolDesc("opencode", {"namespace": "readers"}, name="inspect", parameters=schema),
    ], {"new": ("cue", Path("skill"))})
    fragment = OpenCodeContext({"info": {"id": session}, "messages": [], "persist": persist_fragment.toJson()},
                               None, None, tmp_path)
    supplied, turns = serializer.deserialize(target, fragment)
    assert turns is None and supplied.toJson() == persist_fragment.toJson()
    assert target.persist.system == "replacement"
    assert target.persist.instructions == ["earlier", Path("literal-path"), "literal-path"]
    assert target.persist.tools[-1] is not supplied.tools[0]
    assert target.persist.tools[-1].toJson() == supplied.tools[0].toJson()
    assert target.persist.skills == {"kept": ("cue", "body"), "new": ("cue", Path("skill"))}


@pytest.mark.integration
def test_real_opencode_1_19_4_tool_samples_use_semantic_types(tmp_path):
    document = Json.loads(
        Path(__file__).with_name(
            "opencode_1_19_4_tool_samples.json"
        ).read_text(encoding="utf-8")
    )
    assert document["version"] == "1.19.4"
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    for part in document["parts"]:
        if part["tool"] == "task":
            metadata = part["state"]["metadata"]
            assert metadata["parentSessionId"] == part["sessionID"]
            metadata["parentSessionId"] = product.session_id
    readReply(product, {
        "info": {"id": "samples", "role": "assistant"}, "parts": document["parts"],
    })
    turns = dict(zip((part["tool"] for part in document["parts"]), translatedTurns(serializer, target, product)))

    assert isinstance(turns["write"], WriteToolCall)
    assert turns["write"].existed is False
    assert turns["write"].output == "Wrote file successfully."
    assert isinstance(turns["webfetch"], WebFetchToolCall)
    assert turns["webfetch"].content_type == "text/plain; charset=utf-8"
    assert turns["webfetch"].content.startswith("fetched-body")
    assert isinstance(turns["task"], SubagentToolCall)
    assert turns["task"].session_id == "ses_dea0e4aa8ffezAs2om6TGgK83M"
    assert "Subagent finished" in turns["task"].output
    assert isinstance(turns["bash"], BashToolCall)
    assert isinstance(turns["todowrite"], CustomToolCall)


@pytest.mark.unit
def test_read_tool_uses_the_standard_context_type(tmp_path):
    state = {"status": "completed", "input": {"filePath": "a.txt", "offset": 2, "limit": 3},
             "output": "body", "title": "a.txt", "metadata": {"truncated": False},
             "time": {"start": 1, "end": 2}}
    serializer, tool = toolFromExport(tmp_path, "read", state)
    assert isinstance(tool, ReadToolCall)
    assert (str(tool.path), tool.offset, tool.limit, tool.content, tool.truncated) == ("a.txt", 2, 3, "body", False)
    replay = replayedPart(serializer, tmp_path, tool)
    assert replay["tool"] == "read" and replay["state"]["input"] == state["input"]


@pytest.mark.unit
def test_edit_tool_uses_the_standard_context_type(tmp_path):
    state = {"status": "completed", "input": {"filePath": "a.txt", "oldString": "old", "newString": "new", "replaceAll": False},
             "output": "Edit applied successfully.", "title": "a.txt",
             "metadata": {"diff": "@@ -7,5 +7,5 @@\n context 7\n context 8\n-old\n+new\n context 10\n context 11"},
             "time": {"start": 1, "end": 2}}
    serializer, tool = toolFromExport(tmp_path, "edit", state)
    assert isinstance(tool, EditToolCall)
    assert (str(tool.path), tool.line, tool.before, tool.after) == ("a.txt", 9, "old", "new")
    replay = replayedPart(serializer, tmp_path, tool)
    assert replay["tool"] == "edit" and replay["state"]["input"] == {**state["input"], "replaceAll": False}


@pytest.mark.unit
def test_grep_tool_uses_the_standard_context_type(tmp_path):
    output = "Found 1 matches\n\n/tmp/a.py:\n  Line 4: value"
    state = {"status": "completed", "input": {"pattern": "value", "path": "/tmp"},
             "output": output, "title": "value", "metadata": {"matches": 1, "truncated": False},
             "time": {"start": 1, "end": 2}}
    serializer, tool = toolFromExport(tmp_path, "grep", state)
    assert isinstance(tool, GrepToolCall)
    assert tool.matches == ({"path": "/tmp/a.py", "line": 4, "text": "value"},)
    replay = replayedPart(serializer, tmp_path, tool)
    assert replay["tool"] == "grep" and replay["state"]["output"] == output


@pytest.mark.unit
@pytest.mark.parametrize("name,tool_input,metadata,output,expected", [
    ("read", {"filePath": "a.txt"}, {"truncated": False, "preview": "body", "loaded": [], "display": "a.txt"}, "body", ReadToolCall),
    ("edit", {"filePath": "a.txt", "oldString": "old", "newString": "new"},
     {"diff": "@@ -1,1 +1,1 @@\n-old\n+new", "filediff": {"file": "a.txt"}, "truncated": False},
     "Edit applied successfully.", EditToolCall),
    ("edit", {"filePath": "a.py", "oldString": "def foo():\n    a = 1\n    b = 2\n    return a",
              "newString": "def foo():\n    a = 10\n    b = 2\n    return a + b"},
     {"diff": "@@ -1,4 +1,4 @@\n def foo():\n-    a = 1\n+    a = 10\n     b = 2\n-    return a\n+    return a + b",
      "filediff": {"file": "a.py"}, "truncated": False},
     "Edit applied successfully.", EditToolCall),
    ("glob", {"pattern": "*.py"}, {"count": 2, "truncated": False}, "a.py\nb.py", GlobToolCall),
    ("bash", {"command": "pwd", "description": "Print working directory"}, {"output": "/tmp\n", "exit": 0, "truncated": False}, "/tmp\n", BashToolCall),
])
def test_opencode_1_19_4_ui_metadata_uses_standard_types(tmp_path, name, tool_input, metadata, output, expected):
    state = {"status": "completed", "input": tool_input, "output": output, "title": name, "metadata": metadata, "time": {"start": 1, "end": 2}}
    serializer, turn = toolFromExport(tmp_path, name, state)
    assert isinstance(turn, expected)


@pytest.mark.unit
@pytest.mark.parametrize("name,tool_input,metadata,output", [
    ("read", {"filePath": "a.txt"}, {"truncated": False, "loaded": ["AGENTS.md"]}, "body"),
    ("edit", {"filePath": "a.txt", "oldString": "old", "newString": "new"},
     {"diff": "@@ -1,1 +1,1 @@\n-old\n+new", "truncated": True}, "Edit applied successfully."),
    ("bash", {"command": "pwd"}, {"output": "partial", "exit": 0, "truncated": True, "outputPath": "/tmp/spill.log"}, "partial"),
])
def test_opencode_lossy_metadata_flags_remain_custom(tmp_path, name, tool_input, metadata, output):
    state = {"status": "completed", "input": tool_input, "output": output, "title": name, "metadata": metadata, "time": {"start": 1, "end": 2}}
    serializer, turn = toolFromExport(tmp_path, name, state)
    assert isinstance(turn, CustomToolCall)
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
def test_bash_tool_uses_the_standard_context_type(tmp_path):
    state = {"status": "completed", "input": {"command": "pwd", "workdir": "/tmp"},
             "output": "/tmp\n", "title": "pwd",
             "metadata": {"output": "/tmp\n", "exit": 0, "truncated": False},
             "time": {"start": 1, "end": 2}}
    serializer, tool = toolFromExport(tmp_path, "bash", state)
    assert isinstance(tool, BashToolCall)
    assert (tool.command, str(tool.workdir), tool.exit_code, tool.stdout, tool.stderr) == ("pwd", "/tmp", 0, "/tmp\n", "")
    replay = replayedPart(serializer, tmp_path, tool)
    assert replay["tool"] == "bash" and replay["state"]["input"] == state["input"]


@pytest.mark.unit
def test_unrepresentable_tool_export_replays_as_custom_without_losing_state(tmp_path):
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    state = {"status": "completed", "input": {"cmd": "pwd"}, "output": "ok", "title": "shell", "metadata": {"x": 1}, "time": {"start": 1, "end": 2}}
    readReply(product, {"info": {"id": "msg_new"}, "parts": [{"id": "part", "type": "tool", "tool": "bash", "callID": "call", "state": state, "metadata": {"other": 2}}]})
    tool = translatedTurns(serializer, target, product)[-1]
    assert isinstance(tool, CustomToolCall) and tool.status == Status.SUCCEEDED
    assert tool.response == {"state": state, "metadata": {"other": 2}}
    replay = serializer.serialize(AgentContext(turns=[Prompt("old"), tool, Prompt("next")]), tmp_path)
    assert replay.document["messages"][-1]["parts"][0]["state"] == state


@pytest.mark.unit
@pytest.mark.parametrize("change", ["metadata", "state", "request", "top"])
def test_unrepresentable_tool_semantics_remain_custom(tmp_path, change):
    state = {
        "status": "completed",
        "input": {"filePath": "a", "content": "x"},
        "output": "ok",
        "title": "a",
        "metadata": {"exists": True},
        "time": {"start": 1, "end": 2},
    }
    part = {"id": "part", "type": "tool", "tool": "write", "callID": "call", "state": state}
    if change == "metadata":
        state["metadata"]["truncated"] = True
    elif change == "state":
        state["semanticResult"] = "value"
    elif change == "request":
        state["input"]["semanticOption"] = True
    else:
        part["metadata"] = {"semanticExtension": True}
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    readReply(product, {"info": {"id": "m"}, "parts": [part]})
    turn, = translatedTurns(serializer, target, product)
    assert isinstance(turn, CustomToolCall)
    replay = replayedPart(serializer, tmp_path, turn)
    assert replay["state"] == state
    assert replay.get("metadata") == part.get("metadata")


@pytest.mark.unit
def test_failed_tool_output_is_preserved(tmp_path):
    state = {"status": "error", "input": {"command": "pwd"}, "error": "denied", "output": "partial"}
    serializer, turn = toolFromExport(tmp_path, "bash", state)
    assert isinstance(turn, CustomToolCall)
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
@pytest.mark.parametrize("metadata", [None, ["noncanonical"]])
def test_write_nonobject_metadata_is_preserved(tmp_path, metadata):
    state = {"status": "completed", "input": {"filePath": "a", "content": "x"}, "output": "ok", "title": "a", "metadata": metadata}
    serializer, turn = toolFromExport(tmp_path, "write", state)
    assert isinstance(turn, CustomToolCall)
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
def test_glob_trailing_newline_is_semantically_normalized(tmp_path):
    state = {"status": "completed", "input": {"pattern": "*.py"}, "output": "a.py\n", "title": "*.py", "metadata": {"truncated": False}}
    serializer, turn = toolFromExport(tmp_path, "glob", state)
    assert isinstance(turn, GlobToolCall)
    assert tuple(map(str, turn.matches)) == ("a.py",)


@pytest.mark.unit
def test_glob_history_rejects_path_that_would_split_into_multiple_matches(tmp_path):
    turn = GlobToolCall("call", Status.SUCCEEDED, "*.py", matches=["old\nname.py"])
    context = AgentContext(turns=[Prompt("find Python files"), turn])

    with pytest.raises(NotImplementedError):
        OpenCodeSerializer().serialize(context, tmp_path)


@pytest.mark.integration
def test_skills_remain_validated_path_references(tmp_path):
    skill = tmp_path / "skill"
    skill.mkdir()
    context = AgentContext(turns=[Prompt("go")])
    context.persist.skills["example"] = ("Use it", Path("skill"))
    context.persist.skills["inline"] = ("Inline cue", "Inline body")
    context.persist.tools.extend([ToolDesc("reference"), CustomToolDesc("opencode", {"namespace": "demo"})])

    product = OpenCodeSerializer().serialize(context, tmp_path)

    guidance = Json.loads(product.system)
    assert guidance["skills"] == [
        {"name": "example", "cue": "Use it", "path": str(skill)},
        {"name": "inline", "cue": "Inline cue", "content": "Inline body"},
    ]
    assert guidance["tools"] == [{"name": "reference"}, {"harness": "opencode", "custom": {"namespace": "demo"}}]
    context.persist.skills["broken"] = ("Missing", Path("missing-skill"))
    with pytest.raises(ValueError):
        OpenCodeSerializer().serialize(context, tmp_path)


@pytest.mark.unit
def test_opencode_keeps_data_prefixed_file_as_text(tmp_path):
    path = tmp_path / "notes.pdf"
    text = "data:text/plain;base64,SGVsbG8="
    path.write_text(text, encoding="utf-8")
    serializer = OpenCodeSerializer()
    projected = serializer.serialize(AgentContext(turns=[Prompt([path])]), tmp_path)
    assert Json.loads(projected.message) == {"path": str(path), "content": text}

    context = AgentContext(persist=PersistContext(instructions=[Path(path.name)]))
    literal = "data:application/pdf;base64,SGVsbG8="
    path.write_text(literal, encoding="utf-8")
    assert Json.loads(serializer.serialize(context, tmp_path).system)["instructions"][0]["content"] == literal
    path.write_bytes(b"%PDF-1.4\nstartxref\n0\n%%EOF\n")
    with pytest.raises(ValueError, match="instruction must be UTF-8 text"):
        serializer.serialize(context, tmp_path)


@pytest.mark.integration
def test_host_serializer_reads_explicit_material_outside_sandbox_grants(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    material = tmp_path / "outside.txt"
    material.write_text("caller material", encoding="utf-8")
    config = agentConfig(workspace, mode="sandbox")
    context = AgentContext()
    context.persist.instructions.append(material)
    try:
        harness = OpenCodeHarnessFactory.getHarness(config)
        product = harness.serializer.serialize(context, workspace)
        assert product.token_usage is None
    finally:
        config.close()


@pytest.mark.integration
def test_prompt_skill_is_projected_and_unknown_skill_rejected(tmp_path):
    (tmp_path / "skill").mkdir()
    context = AgentContext(turns=[Prompt(["go", {"example"}])])
    context.persist.skills["example"] = ("Use it", Path("skill"))
    assert '"name": "example"' in OpenCodeSerializer().serialize(context, tmp_path).message
    context.turns[-1].content[-1].add("missing")
    with pytest.raises(ValueError):
        OpenCodeSerializer().serialize(context, tmp_path)


@pytest.mark.unit
@pytest.mark.parametrize("name,tool_input,metadata,output,title,expected", [
    ("write", {"filePath": "a", "content": "x"}, {"exists": True}, "written", "a", WriteToolCall),
    ("glob", {"pattern": "*.py"}, {"truncated": False}, "a.py\nb.py", "*.py", GlobToolCall),
    ("webfetch", {"url": "https://example.test", "format": "text"}, {"truncated": False}, "body", "https://example.test (text/plain)", WebFetchToolCall),
    ("task", {"subagent_type": "general", "description": "work", "prompt": "go"}, {"sessionId": "ses_child", "model": {"providerID": "p", "modelID": "m"}, "truncated": False}, "done", "work", SubagentToolCall),
    ("skill", {"name": "example"}, {"name": "example", "dir": "/work/skill"}, "loaded skill body", "Loaded skill: example", SkillToolCall),
])
def test_new_standard_tools_round_trip(tmp_path, name, tool_input, metadata, output, title, expected):
    state = {"status": "completed", "input": tool_input, "output": output, "title": title, "metadata": metadata, "time": {"start": 1, "end": 2}}
    serializer, turn = toolFromExport(tmp_path, name, state, include_parent_session=name == "task")
    assert isinstance(turn, expected)
    replay = replayedPart(serializer, tmp_path, turn)
    assert replay["tool"] == name and replay["state"]["output"] == output
    if name == "skill":
        assert turn.directory == Path("/work/skill")
        assert replay["state"]["metadata"] == metadata


@pytest.mark.unit
@pytest.mark.parametrize("name,tool_input,metadata,output", [
    ("bash", {"command": "pwd", "timeout": 1000}, {"output": "out", "exit": 0, "truncated": False}, "out"),
    ("edit", {"filePath": "a", "oldString": "old", "newString": "new", "replaceAll": True}, {"diff": "@@ -1,1 +1,1 @@\n-old\n+new"}, "Edit applied successfully."),
    ("webfetch", {"url": "https://example.test", "timeout": 30}, {"truncated": False}, "body"),
    ("task", {"subagent_type": "general", "description": "work", "prompt": "go", "task_id": None}, {"sessionId": "child"}, "done"),
    ("task", {"subagent_type": "general", "description": "work", "prompt": "go", "task_id": "existing", "command": "review"}, {"sessionId": "child"}, "done"),
])
def test_unexpressible_tool_request_options_remain_custom(
    tmp_path, name, tool_input, metadata, output,
):
    state = {
        "status": "completed", "input": tool_input, "output": output,
        "title": name, "metadata": metadata,
    }
    serializer, turn = toolFromExport(tmp_path, name, state)
    assert isinstance(turn, CustomToolCall)
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
@pytest.mark.parametrize("requested,actual", [("ses_missing", "ses_new"), ("", "ses_new"), ("invalid", None)])
def test_task_replays_requested_session_independently_of_result(tmp_path, requested, actual):
    request = {"subagent_type": "general", "description": "work", "prompt": "go", "task_id": requested}
    if actual is None:
        state = {"status": "error", "input": request, "error": "invalid session"}
    else:
        state = {"status": "completed", "input": request, "output": "done", "metadata": {"sessionId": actual}}

    serializer, turn = toolFromExport(tmp_path, "task", state)
    assert isinstance(turn, SubagentToolCall)
    assert (turn.requested_session_id, turn.session_id) == (requested, actual)
    replay = replayedPart(serializer, tmp_path, turn)["state"]
    assert replay["input"] == request
    assert replay.get("metadata", {}).get("sessionId") == actual
    assert replay.get("error") == state.get("error")


@pytest.mark.unit
@pytest.mark.parametrize("extension", ["model", "output", "raw"])
def test_failed_task_with_child_id_preserves_unrepresentable_values(tmp_path, extension):
    state = {
        "status": "error", "error": "task failed",
        "input": {"subagent_type": "general", "description": "work", "prompt": "go", "task_id": "ses_previous"},
        "metadata": {"sessionId": "ses_child"},
    }
    if extension == "model":
        state["metadata"]["model"] = {"providerID": "p", "modelID": "m"}
    else:
        state[extension] = "partial result"

    serializer, turn = toolFromExport(tmp_path, "task", state)
    assert isinstance(turn, CustomToolCall) and turn.status == Status.FAILED
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
@pytest.mark.parametrize("status", ["error", "pending", "running"])
def test_only_terminal_tool_state_is_emitted(tmp_path, status):
    state = {
        "status": status,
        "input": {"filePath": "a"},
        "metadata": {"loaded": ["AGENTS.md"]},
    }
    if status == "error":
        state["error"] = "denied"
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    readReply(product, {
        "info": {"id": "m", "role": "assistant"}, "parts": [{
            "id": "part", "type": "tool", "tool": "read", "callID": "call", "state": state,
        }],
    })
    if status in ("pending", "running"):
        with pytest.raises(EOFError):
            translatedTurns(serializer, target, product)
    else:
        turns = translatedTurns(serializer, target, product)
        assert len(turns) == 1 and isinstance(turns[0], CustomToolCall)
        assert turns[0].status == Status.FAILED
        assert replayedPart(serializer, tmp_path, turns[0])["state"] == state


@pytest.mark.unit
@pytest.mark.parametrize("status", [Status.CANCELLED, Status.TIMEOUT, Status.REJECTED, Status.UNSUPPORTED])
def test_unrepresentable_terminal_tool_status_is_rejected(tmp_path, status):
    standard = BashToolCall("call", status, "pwd", "", "")
    custom = CustomToolCall("call", status, "opencode", "bash", {"command": "pwd"}, {
        "state": {"status": "pending", "input": {"command": "pwd"}},
    })
    serializer = OpenCodeSerializer()
    for turn in (standard, custom):
        with pytest.raises(NotImplementedError):
            serializer.serialize(AgentContext(turns=[Prompt("go"), turn]), tmp_path)


@pytest.mark.unit
@pytest.mark.parametrize("name,state", [
    ("write", {"status": "completed", "input": {"filePath": "a", "content": "x"}, "output": "ok", "metadata": {"exists": False, "truncated": True}}),
    ("task", {"status": "completed", "input": {"subagent_type": "general", "description": "work", "prompt": "go"}, "output": "partial", "metadata": {"sessionId": "child", "truncated": True}}),
    ("task", {"status": "error", "input": {"subagent_type": "general", "description": "work", "prompt": "go"}, "error": "failed", "metadata": {"parentSessionId": "ses_unrelated"}}),
    ("bash", {"status": "completed", "input": {"command": "pwd"}, "output": "stdout", "metadata": {"output": "different", "exit": 0, "truncated": False}}),
    ("edit", {"status": "completed", "input": {"filePath": "a", "oldString": "old", "newString": "new", "replaceAll": False}, "output": "ok", "metadata": {"diff": "@@ -7,1 +7,1 @@\n-other\n+new"}}),
    ("edit", {"status": "completed", "input": {"filePath": "a", "oldString": "old", "newString": "new", "replaceAll": False}, "output": "extra result", "metadata": {"diff": "@@ -7,1 +7,1 @@\n-old\n+new"}}),
    ("edit", {"status": "completed", "input": {"filePath": "a", "oldString": "old", "newString": "new", "replaceAll": False}, "output": "Edit applied successfully.", "metadata": {"diff": "@@ -1,3 +1,3 @@\n-old\n+new\n context\n-secret\n+changed"}}),
    ("edit", {"status": "completed", "input": {"filePath": "a", "oldString": "old", "newString": "new", "replaceAll": False}, "output": "Edit applied successfully.", "metadata": {"diff": "@@ -1,2 +1,2 @@\n-old\n+new"}}),
    ("edit", {"status": "completed", "input": {"filePath": "a", "oldString": "old\n", "newString": "new\n", "replaceAll": False}, "output": "Edit applied successfully.", "metadata": {"diff": "@@ -1,1 +1,1 @@\n-old\n\\ No newline at end of file\n+new"}}),
    ("bash", {"status": "error", "input": {"command": "pwd"}, "error": "failed", "metadata": {"output": "partial", "exit": 1, "truncated": False}}),
])
def test_incomplete_or_unverified_results_remain_custom(tmp_path, name, state):
    serializer, turn = toolFromExport(tmp_path, name, state)
    assert isinstance(turn, CustomToolCall)
    assert replayedPart(serializer, tmp_path, turn)["state"] == state


@pytest.mark.unit
def test_multiline_edit_round_trips_with_a_valid_diff(tmp_path):
    state = {
        "status": "completed",
        "input": {
            "filePath": "a", "oldString": "old one\nold two",
            "newString": "new one\nnew two", "replaceAll": False,
        },
        "output": "Edit applied successfully.",
        "metadata": {
            "diff": "@@ -4,2 +4,2 @@\n-old one\n-old two\n+new one\n+new two",
        },
    }
    serializer, turn = toolFromExport(tmp_path, "edit", state)
    assert isinstance(turn, EditToolCall) and turn.line == 4
    replay = replayedPart(serializer, tmp_path, turn)
    assert replay["state"]["metadata"]["diff"] == state["metadata"]["diff"]


@pytest.mark.unit
def test_models_parse_metadata_and_skip_unsupported(monkeypatch):
    data = {"id": "model", "providerID": "vendor", "api": {"npm": "@ai-sdk/openai"}, "limit": {"context": 8192, "output": 512}, "variants": {"high": {}}}
    calls = []
    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="vendor/model\n" + json.dumps(data, indent=2) + "\n")
    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", run)
    model, = OpenCodeHarnessFactory.getProvidedModelList()
    assert (model.api_format, model.efforts, model.context_window, model.max_tokens) == (ApiFormat.OPENAI, ("high",), 8192, 512)
    assert calls[0][0][0][0] == "/opt/opencode"
    assert calls[0][1]["env"] == dict(os.environ)
    unsupported = {"id": "other", "providerID": "vendor", "api": {"npm": "unknown"}}
    listing = "vendor/other\n" + json.dumps(unsupported) + "\nvendor/model\n" + json.dumps(data)
    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=listing))
    assert OpenCodeHarnessFactory.getProvidedModelList() == (model,)
    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="vendor/other\n" + json.dumps(unsupported)))
    assert OpenCodeHarnessFactory.getProvidedModelList() == ()


@pytest.mark.unit
@pytest.mark.parametrize("listing", [
    'vendor/model\n{"id":"other","providerID":"vendor","api":{"npm":"unsupported"}}',
    'vendor/model\n{"id":"model","id":"model","providerID":"vendor","api":{"npm":"unsupported"}}',
    'vendor/model\n{"id":"model","providerID":"vendor","api":{"npm":"@ai-sdk/openai"},"limit":{"context":0,"output":1}}',
])
def test_models_reject_invalid_identity_json_and_supported_fields(monkeypatch, listing):
    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=listing))
    with pytest.raises(ValueError):
        OpenCodeHarnessFactory.getProvidedModelList()


class ScriptedExecution:
    def __init__(
        self, run_status=Status.SUCCEEDED, error_event=False, export_status=Status.SUCCEEDED, finish="stop", tool_state=None,
        export_text="answer", export_only=False, malformed=False, omission=None,
    ):
        self.calls = []
        self.run_status = run_status
        self.error_event = error_event
        self.export_status = export_status
        self.finish = finish
        self.tool_state = tool_state
        self.export_text = export_text
        self.export_only = export_only
        self.malformed = malformed
        self.omission = omission
        self.session = None
        self.cancelled = False

    def cancellationRequested(self):
        return self.cancelled

    def cancel(self):
        self.cancelled = True

    def execute(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[1] == "--version":
            return ExecutionResult(Status.SUCCEEDED, 0, "1.19.4")
        if argv[1] == "models":
            return ExecutionResult(Status.SUCCEEDED, 0, "")
        if argv[1] == "import":
            from pathlib import Path
            self.imported = Json.readFile(Path(argv[2]))
            self.session = self.imported["info"]["id"]
            return ExecutionResult(Status.SUCCEEDED, 0, "Imported session: " + self.session + "\n")
        if argv[1] == "run":
            self.prompt = kwargs["stdin"]
            self.cancelled = self.run_status == Status.CANCELLED
            base = {"sessionID": self.session, "timestamp": 1}
            part = {"id": "prt_text", "sessionID": self.session, "messageID": "msg_reply", "type": "text", "text": "answer", "time": {"start": 1, "end": 2}}
            events = [] if self.export_only else [{**base, "type": "text", "part": part}]
            self.extra_parts = []
            if self.cancelled:
                extra = [
                    {**base, "type": "reasoning", "part": {**part, "id": "prt_reason", "type": "reasoning", "text": "thought"}},
                    {**base, "type": "tool_use", "part": {"id": "prt_tool", "sessionID": self.session, "messageID": "msg_reply", "type": "tool", "tool": "bash", "callID": "call", "state": {"status": "completed", "input": {"command": "pwd"}, "output": "ok", "title": "pwd", "metadata": {"output": "ok", "exit": 0, "truncated": False}, "time": {"start": 1, "end": 2}}}},
                    {**base, "type": "tool_use", "part": {"id": "prt_error", "sessionID": self.session, "messageID": "msg_reply", "type": "tool", "tool": "read", "callID": "call2", "state": {"status": "error", "input": {}, "error": "denied", "time": {"start": 1, "end": 2}}}},
                    {**base, "type": "text", "part": {**part, "id": "prt_incomplete", "time": {"start": 1}}},
                ]
                self.extra_parts = [event["part"] for event in extra]
                events += [event for event in extra if event["part"]["id"] != "prt_incomplete"]
            if self.error_event:
                events.append({**base, "type": "error", "error": {"name": "Error"}})
            for event in events:
                kwargs["on_stdout"](json.dumps(event) + "\n")
            returncode = {Status.SUCCEEDED: 0, Status.FAILED: 1}.get(self.run_status)
            return ExecutionResult(self.run_status, returncode, "\n".join(json.dumps(item) for item in events))
        if self.export_status != Status.SUCCEEDED:
            return ExecutionResult(
                self.export_status, None, error=None if self.export_status == Status.CANCELLED else "export unavailable",
            )
        reply = nativeMessage(self.session, "msg_reply", "assistant", [
            {"id": "prt_text", "type": "text", "text": self.export_text, "time": {"start": 1, "end": 2}},
        ], finish=self.finish, parentID="msg_prompt")
        export = {"info": {"id": self.session}, "messages": [*self.imported["messages"], nativePrompt(self.session, self.prompt), reply]}
        export["messages"][-1]["parts"].extend(self.extra_parts)
        if self.malformed:
            export["messages"][-1]["parts"].append({"id": "prt_bad", "type": "text", "text": 42, "time": {"end": 2}})
        if self.tool_state is not None:
            state = {"status": self.tool_state, "input": {"command": "pwd"}}
            if self.tool_state == "error":
                state["error"] = "denied"
            reply["parts"].append({"id": "prt_failed", "type": "tool", "tool": "bash", "callID": "failed",
                                   "state": state, "messageID": "msg_reply", "sessionID": self.session})
        if self.omission == "part":
            export["messages"][-1]["parts"] = []
        elif self.omission == "message":
            export["messages"].pop()
        return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(export), "Exporting session")


def runScript(harness, context, script, result=None):
    result = AgentResult() if result is None else result
    execution = Execution(harness.cfg)
    execution.execute = script.execute
    execution.cancellationRequested = script.cancellationRequested
    try:
        return harness(execution, context, result)
    finally:
        execution.close()


@pytest.mark.integration
@pytest.mark.parametrize("unfinished,child_issue", [
    (False, None),
    (True, None),
    (False, "malformed"),
    (False, "unsupported"),
    (False, "unfinished"),
    (False, "invalid-persist"),
])
def test_nested_subagent_exports_are_independent_and_deduplicated(tmp_path, unfinished, child_issue):
    child_persist = PersistContext(
        system="Review test coverage",
        instructions=["Report untested branches", Path("review-checklist.md")],
        tools=[ToolDesc("inspect_coverage")],
        skills={"coverage-review": ("Review branch coverage", "Check missing branches")},
    ).toJson()

    def task(part_id, parent, child, status="completed"):
        state = {"status": status, "input": {"subagent_type": "general", "description": "delegate", "prompt": "work"},
                 "metadata": {"parentSessionId": parent, "sessionId": child}}
        if status == "completed":
            state["output"] = "parent-facing receipt"
        elif status == "error":
            state["input"]["task_id"] = child
            state["error"] = "second call failed"
        return {"id": part_id, "type": "tool", "tool": "task", "callID": part_id, "state": state}

    def childExport(session, parent, *tasks):
        return {"info": {"id": session, "parentID": parent}, "messages": [
            nativePrompt(session, f"prompt for {session}"),
            nativeMessage(session, "reply", "assistant", [*tasks, {
                "id": "answer", "type": "text", "text": f"answer from {session}", "time": {"end": 2},
            }], parentID="msg_prompt", finish="stop"),
        ]}

    class NestedExecution(ScriptedExecution):
        def execute(self, argv, **kwargs):
            if argv[1] == "export" and argv[2] != self.session:
                self.calls.append((argv, kwargs))
                exports = {
                    "ses_child": childExport("ses_child", self.session, task("nested", "ses_child", "ses_grand")),
                    "ses_grand": childExport("ses_grand", "ses_child", task("cycle", "ses_grand", self.session)),
                    "ses_wrong": childExport("ses_wrong", "ses_unrelated"),
                }
                if argv[2] not in exports:
                    return ExecutionResult(Status.FAILED, 1)
                child = exports["ses_child"]
                child["persist"] = [] if child_issue == "invalid-persist" else child_persist
                child["prefix"] = [nativePrompt("ses_child", "external prefix")]
                if child_issue in ("malformed", "unsupported", "unfinished"):
                    part = {
                        "malformed": {"type": "text", "text": 42, "time": {"end": 2}},
                        "unsupported": {"type": "unknown"},
                        "unfinished": {"type": "text", "text": "still running"},
                    }[child_issue]
                    child["messages"][-1]["parts"].append({
                        "id": "extra", "messageID": "reply", "sessionID": "ses_child", **part,
                    })
                return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(exports[argv[2]]))
            response = super().execute(argv, **kwargs)
            if argv[1] != "export":
                return response
            document = Json.loads(response.stdout)
            document["persist"] = PersistContext("product defaults").toJson()
            reply = document["messages"][-1]
            status = "running" if unfinished else "completed"
            parts = (
                task("a", self.session, "ses_child", status),
                task("b", self.session, "ses_child", "error"),
                task("c", self.session, "ses_wrong"),
                task("d", self.session, "ses_unavailable"),
                task("e", "ses_unrelated", "ses_child"),
                task("f", "ses_unrelated", "ses_child", "error"),
            )
            reply["parts"].extend({**part, "messageID": "msg_reply", "sessionID": self.session} for part in parts)
            return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(document))

    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    persist = PersistContext("caller guidance", ["caller instruction"])
    history = (Prompt("old"), Answer("old answer"), Prompt("go"))
    source = AgentContext(persist=persist, turns=list(history))
    owned_persist = source.persist
    assert owned_persist is not persist
    original_persist = persist.toJson()
    original_turns = [turn.toJson() for turn in history]
    scripted = NestedExecution()
    result = AgentResult()
    status = runScript(harness, source, scripted, result)
    assert status == (Status.FAILED if unfinished else Status.SUCCEEDED)
    prompt, answer, *receipts = result.getTurns()
    assert prompt is history[-1] and isinstance(answer, Answer) and answer.content == "answer"
    assert source.persist is owned_persist and source.persist.toJson() == original_persist
    assert [turn.toJson() for turn in source.turns[:3]] == original_turns
    assert all(added is stored for added, stored in zip([*history, answer, *receipts], source.turns, strict=True))
    if unfinished:
        assert not receipts
    else:
        assert all(isinstance(turn, SubagentToolCall) for turn in receipts[:4])
        assert [(turn.call_id, turn.session_id, turn.status) for turn in receipts[:4]] == [
            ("a", "ses_child", Status.SUCCEEDED), ("b", "ses_child", Status.FAILED),
            ("c", "ses_wrong", Status.SUCCEEDED), ("d", "ses_unavailable", Status.SUCCEEDED),
        ]
        assert receipts[0].output == "parent-facing receipt"
        assert (receipts[1].output, receipts[1].error) == ("", "second call failed")
        assert all(isinstance(turn, CustomToolCall) for turn in receipts[4:])
        assert [(turn.call_id, turn.status) for turn in receipts[4:]] == [
            ("e", Status.SUCCEEDED), ("f", Status.FAILED),
        ]
    if not unfinished and child_issue is None:
        restored = AgentContext.fromJson(source.toJson())
        replay = harness.serializer.serialize(restored, tmp_path)
        tasks = [part for message in replay.document["messages"] for part in message["parts"]
                 if part.get("tool") == "task"]
        assert [part["callID"] for part in tasks] == ["a", "b", "c", "d", "e", "f"]
        first, failed = [part["state"] for part in tasks[:2]]
        assert "task_id" not in first["input"]
        assert failed["input"]["task_id"] == "ses_child"
        assert first["metadata"]["sessionId"] == failed["metadata"]["sessionId"] == "ses_child"
        assert (first["status"], first["output"]) == ("completed", "parent-facing receipt")
        assert (failed["status"], failed["error"]) == ("error", "second call failed")
        assert "output" not in failed
        assert [part["state"] for part in tasks[4:]] == [
            task("e", "ses_unrelated", "ses_child")["state"],
            task("f", "ses_unrelated", "ses_child", "error")["state"],
        ]
    sessions = {"ses_grand"}
    if child_issue != "invalid-persist":
        sessions.add("ses_child")
    assert {event.session_id for event in result.events} == {None, *sessions}
    assert set(result.subagent_ctxs) == sessions
    if "ses_child" in sessions:
        assert result.subagent_ctxs["ses_child"].persist.toJson() == child_persist
    child_outcomes = [] if unfinished else [Status.SUCCEEDED, Status.RUNNING, Status.FAILED]
    grand_outcomes = [Status.SUCCEEDED] if "ses_child" in sessions else []
    for session in sessions:
        child_turns = result.subagent_ctxs[session].turns
        prompt, receipt, answer = child_turns
        assert isinstance(prompt, Prompt) and prompt.content == f"prompt for {session}"
        assert isinstance(answer, Answer) and answer.content == f"answer from {session}"
        assert isinstance(receipt, SubagentToolCall) and receipt.status == Status.SUCCEEDED
        assert receipt.session_id == ("ses_grand" if session == "ses_child" else scripted.session)
        outcomes = child_outcomes if session == "ses_child" else grand_outcomes
        assert [event.status for event in result.events if event.session_id == session] == [
            Status.RUNNING, Status.UPDATED, Status.UPDATED, Status.UPDATED, *outcomes,
        ]
        assert all(turn is stored for turn, stored in zip(result.getTurns(session), child_turns, strict=True))
    assert sorted(argv[-1] for argv, _ in scripted.calls if argv[1] == "export") == sorted([
        scripted.session, "ses_child", "ses_wrong", "ses_unavailable", "ses_grand",
    ])


@pytest.mark.integration
@pytest.mark.parametrize("status,error_event,expected", [(Status.SUCCEEDED, False, Status.SUCCEEDED), (Status.SUCCEEDED, True, Status.FAILED), (Status.CANCELLED, False, Status.CANCELLED)])
def test_import_run_export_and_local_provider_overlay(tmp_path, status, error_event, expected):
    model = ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "model", ("high",), "high", 8192, 512)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")
    config = agentConfig(tmp_path, spec=spec, model=model)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("question")])
    execution = ScriptedExecution(status, error_event)
    result = AgentResult()
    assert runScript(harness, context, execution, result) == expected
    assert result.getTurns() == context.turns
    assert [argv[1] for argv, _ in execution.calls] == ["--version", "import", "run", "export"]
    if status == Status.CANCELLED:
        assert execution.calls[-1][1]["timeout"] == 30
        assert execution.calls[-1][1]["cleanup"] is True
        assert execution.cancelled
        assert len(context.turns) == 5 and context.turns[1].content == "answer"
        assert isinstance(context.turns[3], BashToolCall)
    else:
        assert "cleanup" not in execution.calls[-1][1]
        assert len(context.turns) == 2
        assert isinstance(context.turns[1], Answer) and context.turns[1].content == "answer"
    run, args = execution.calls[-2]
    assert args["stdin"] == "question" and run[run.index("--variant") + 1] == "high"
    assert args["env"]["OPENCODE_DISABLE_PRUNE"] == "1"
    assert all(kwargs["env"]["npm_config_offline"] == "true" for _, kwargs in execution.calls)
    assert "--thinking" in run
    assert "timeout" not in args
    assert all(call[0][0] == "/opt/opencode" for call in execution.calls)
    overlay = Json.loads(args["env"]["OPENCODE_CONFIG_CONTENT"])
    provider = overlay["provider"]["vendor"]
    assert provider["npm"] == "@ai-sdk/openai-compatible" and provider["options"]["apiKey"] == "secret"
    assert provider["models"]["model"]["variants"] == {"high": {"reasoningEffort": "high"}}
    assert provider["models"]["model"]["limit"] == {"context": 8192, "output": 512}
    assert overlay["permission"] == {"*": "deny", "question": "deny"}
    assert overlay["compaction"] == {"prune": False}
    assert not list(tmp_path.glob("opencode-*-*"))


@pytest.mark.integration
@pytest.mark.parametrize("auto_compact,expected_compaction", [
    (None, {"prune": False}),
    (True, {"prune": False, "auto": True}),
    (False, {"prune": False, "auto": False}),
])
def test_opencode_overlay_disables_prune_with_auto_compact(tmp_path, auto_compact, expected_compaction):
    config = agentConfig(tmp_path)
    config.harness.auto_compact = auto_compact
    harness = OpenCodeHarnessFactory.getHarness(config)
    execution = ScriptedExecution(Status.SUCCEEDED, False)
    assert runScript(harness, AgentContext(turns=[Prompt("hi")]), execution, AgentResult()) == Status.SUCCEEDED
    overlay = Json.loads(execution.calls[-2][1]["env"]["OPENCODE_CONFIG_CONTENT"])
    assert overlay["compaction"] == expected_compaction


@pytest.mark.integration
@pytest.mark.parametrize("status,error_event", [(Status.SUCCEEDED, False), (Status.SUCCEEDED, True), (Status.CANCELLED, False)])
def test_run_cache_is_isolated_and_cleaned(tmp_path, status, error_event):
    config = agentConfig(tmp_path, mode="sandbox",
                         env_vals={"HOME": "/explicit", "OPENCODE_DB": ":memory:"})
    harness = OpenCodeHarnessFactory.getHarness(config)
    keys = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR")

    class InspectExecution(ScriptedExecution):
        def execute(self, argv, **kwargs):
            env = kwargs["env"]
            if argv[1] == "import":
                guidance = Path(Json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"][-1])
                self.guidance = guidance if guidance.is_file() else None
                self.workspace_entries = list(tmp_path.iterdir())
                self.existing_dirs = {key for key in keys if Path(env[key]).is_dir()}
            return super().execute(argv, **kwargs)

    execution = InspectExecution(status, error_event)
    context = AgentContext(persist=PersistContext(system="Guidance"), turns=[Prompt("go")])
    assert runScript(harness, context, execution) == (Status.FAILED if error_event else status)
    cache = [path for path, writable in config.env.paths if writable][0]
    argv, kwargs = execution.calls[1]
    run_dir = Path(argv[2]).parent
    env = kwargs["env"]
    assert run_dir.parent == cache
    assert execution.guidance is not None and execution.guidance.parent == run_dir
    assert not execution.workspace_entries
    assert execution.existing_dirs == set(keys) and all(Path(env[key]).parent == run_dir for key in keys)
    assert cache.is_dir() and not list(cache.iterdir())
    assert all(call[1]["env"] == execution.calls[0][1]["env"] for call in execution.calls)


@pytest.mark.integration
def test_host_run_forces_local_database_and_removes_all_transient_state(tmp_path):
    external = tmp_path / "external.db"
    external.write_bytes(b"caller-owned")
    config = agentConfig(tmp_path, env_vals={"OPENCODE_DB": str(external)})
    harness = OpenCodeHarnessFactory.getHarness(config)
    execution = ScriptedExecution()
    context = AgentContext(turns=[Prompt("go")])

    assert runScript(harness, context, execution) == Status.SUCCEEDED
    assert external.read_bytes() == b"caller-owned"
    assert all(kwargs["env"]["OPENCODE_DB"] != str(external) for _, kwargs in execution.calls)
    db = Path(execution.calls[0][1]["env"]["OPENCODE_DB"])
    assert db.name == "session.db"
    assert not db.parent.exists()
    assert not list(config.env.home_cache.glob("opencode/run-*"))


@pytest.mark.integration
@pytest.mark.parametrize("warning_as_error", [False, True])
def test_cleanup_failure_replaces_run_result(tmp_path, monkeypatch, warning_as_error):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])

    def fail(_path):
        raise OSError("cleanup unavailable")

    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.shutil.rmtree", fail)
    result = AgentResult()
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("error" if warning_as_error else "always", ResourceWarning)
        assert runScript(harness, context, ScriptedExecution(), result) == Status.FAILED
    assert [turn.content for turn in result.getTurns()] == ["go", "answer"]


@pytest.mark.integration
def test_sandbox_rejects_deleted_owned_cache(tmp_path):
    config = agentConfig(tmp_path, mode="sandbox")
    cache = config.env.owned_paths[0]
    shutil.rmtree(cache)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    assert runScript(harness, context, ScriptedExecution()) == Status.FAILED
    assert not cache.exists()


@pytest.mark.integration
def test_sandbox_owned_cache_survives_process_chdir(tmp_path, monkeypatch):
    config = agentConfig(tmp_path, mode="sandbox")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    assert runScript(harness, context, ScriptedExecution()) == Status.SUCCEEDED


@pytest.mark.integration
def test_sandbox_rejects_stale_private_cache_data(tmp_path):
    config = agentConfig(tmp_path, mode="sandbox")
    (config.env.owned_paths[0] / "stale").write_text("private", encoding="utf-8")
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.FAILED
    assert not execution.calls


@pytest.mark.integration
def test_sandbox_uses_owned_cache_when_caller_grant_has_same_shape(tmp_path):
    home = tmp_path.parent / (tmp_path.name + "-agentrig")
    owned = (home / "cache" / "opencode" / "agent-owned").absolute()
    caller = owned.with_name("agent-caller")
    owned.mkdir(parents=True)
    caller.mkdir()
    config = agentConfig(
        tmp_path, mode="sandbox", paths=((owned, True), (caller, True)),
        owned_paths=(owned,),
    )
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    assert runScript(harness, context, ScriptedExecution()) == Status.SUCCEEDED
    assert not list(owned.iterdir())


@pytest.mark.integration
def test_sandbox_requires_one_private_cache_grant(tmp_path):
    config = agentConfig(tmp_path, mode="sandbox", owned_paths=())
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.FAILED
    assert not execution.calls


@pytest.mark.integration
def test_repeated_runs_probe_each_time_and_fail_before_import(tmp_path):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    class Probes(ScriptedExecution):
        def execute(self, argv, **kwargs):
            if argv[1] == "--version" and self.calls:
                self.calls.append((argv, kwargs))
                return ExecutionResult(Status.SUCCEEDED, 0, "1.0.0")
            return super().execute(argv, **kwargs)
    execution = Probes()
    for expected in (Status.SUCCEEDED, Status.FAILED):
        context = AgentContext(turns=[Prompt("go")])
        assert runScript(harness, context, execution) == expected
    assert [item[0][1] for item in execution.calls] == ["--version", "import", "run", "export", "--version"]


@pytest.mark.integration
def test_sandbox_home_defaults_and_explicit_overrides(tmp_path):
    overrides = {"XDG_DATA_HOME": "/custom/data", "TMPDIR": "/custom/tmp", "OPENCODE_CONFIG": "/custom/config", "OPENCODE_DB": "/custom/db"}
    config = agentConfig(tmp_path, mode="sandbox", env_vals=overrides, options={"npmOffline": False})
    harness = OpenCodeHarnessFactory.getHarness(config)
    keys = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR")

    class InspectExecution(ScriptedExecution):
        def execute(self, argv, **kwargs):
            if argv[1] == "import":
                self.existing_dirs = {key for key in keys if Path(kwargs["env"][key]).is_dir()}
            return super().execute(argv, **kwargs)

    context = AgentContext(turns=[Prompt("go")])
    execution = InspectExecution()
    assert runScript(harness, context, execution) == Status.SUCCEEDED
    argv, kwargs = execution.calls[1]
    run_dir = Path(argv[2]).parent
    env = kwargs["env"]
    assert execution.existing_dirs == set(keys) and all(Path(env[key]).parent == run_dir for key in keys)
    assert all(env[key] != value for key, value in overrides.items() if key in env)
    assert env["npm_config_offline"] == "false"
    actual_env = config.env.getEnv()
    for key, value in overrides.items():
        assert actual_env[key] == value


@pytest.mark.integration
def test_symlink_cache_is_rejected_before_creating_run(tmp_path):
    config = agentConfig(tmp_path)
    config.env.home_cache.mkdir(parents=True)
    target = tmp_path / "target"
    target.mkdir()
    (config.env.home_cache / "opencode").symlink_to(target, target_is_directory=True)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.FAILED
    assert not execution.calls and not list(target.iterdir())


@pytest.mark.integration
@pytest.mark.parametrize("permissions,expected", [
    (None, {"*": "deny"}),
    ("allow", {"*": "allow"}),
    ({"question": "allow", "*": "allow", "q*": "allow"}, {"*": "allow", "q*": "allow"}),
    ({"bash": {"safe *": "allow"}}, {"*": "deny", "bash": {"*": "deny", "safe *": "allow"}}),
])
def test_permission_overlay_disables_question_for_selected_agent(tmp_path, permissions, expected):
    options = {"agent": "review"}
    if permissions is not None:
        options["permissions"] = permissions
    host = {"permission": {"question": "allow"}, "agent": {"review": {"permission": "ask"}}}
    config = agentConfig(tmp_path, options=options,
                         env_vals={"OPENCODE_CONFIG_CONTENT": json.dumps(host)})
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.SUCCEEDED
    argv, kwargs = execution.calls[-2]
    assert argv[argv.index("--agent") + 1] == "review"
    overlay = Json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
    for policy in (overlay["permission"], overlay["agent"]["review"]["permission"]):
        assert list(policy.items()) == [*expected.items(), ("question", "deny")]


@pytest.mark.integration
def test_session_permission_expands_cli_home_and_preserves_literal_command_keys(tmp_path):
    config = agentConfig(tmp_path, mode="sandbox", options={"permissions": {
        "*": "allow", "bash": {"question": "allow", "todowrite": "allow"},
        "read": {"~/one": "allow", "$HOME/two": "allow"},
    }})
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.SUCCEEDED
    home = execution.calls[1][1]["env"]["HOME"]
    assert execution.imported["info"]["permission"] == [
        {"permission": "bash", "pattern": "*", "action": "deny"},
        {"permission": "bash", "pattern": "question", "action": "allow"},
        {"permission": "bash", "pattern": "todowrite", "action": "allow"},
        {"permission": "read", "pattern": "*", "action": "deny"},
        {"permission": "read", "pattern": home + "/one", "action": "allow"},
        {"permission": "read", "pattern": home + "/two", "action": "allow"},
        {"permission": "question", "pattern": "*", "action": "deny"},
    ]


@pytest.mark.unit
def test_events_reject_foreign_session_and_keep_prior_parts(tmp_path):
    prompt = Prompt("go")
    product = OpenCodeSerializer().serialize(AgentContext(turns=[prompt]), tmp_path)
    part = {"id": "prt_1", "sessionID": product.session_id, "messageID": "msg_1", "type": "text", "text": "kept", "time": {"end": 1}}
    events = [
        {"type": "text", "timestamp": 1, "sessionID": product.session_id, "part": part},
        {"type": "text", "timestamp": 2, "sessionID": "ses_other", "part": part},
    ]
    product.readEvent(json.dumps(events[0]))
    with pytest.raises(ValueError):
        product.readEvent(json.dumps(events[1]))
    with pytest.raises(ValueError):
        product.readEvent(json.dumps({**events[0], "part": {**part, "text": "conflicting"}}))
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[prompt])
    assert serializer.deserialize(target, product) == (None, None)
    assert target.turns == [prompt]
    readReply(product, {"info": {"id": "msg_1"}, "parts": [part]})
    for _ in range(2):
        target = AgentContext(turns=[prompt])
        assert [turn.content for turn in translatedTurns(serializer, target, product)] == ["kept"]


@pytest.mark.integration
@pytest.mark.parametrize("export_options,expected", [
    ({}, Status.SUCCEEDED),
    ({"export_only": True}, Status.SUCCEEDED),
    ({"export_text": "changed"}, Status.FAILED_CONTEXT_VERIFY),
    ({"omission": "part"}, Status.FAILED_CONTEXT_VERIFY),
    ({"omission": "message"}, Status.FAILED_CONTEXT_VERIFY),
])
def test_export_reconciles_streamed_parts(tmp_path, export_options, expected):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    result = AgentResult()
    assert runScript(harness, context, ScriptedExecution(**export_options), result) == expected
    assert [turn.content for turn in context.turns] == (["go", "answer"] if expected == Status.SUCCEEDED else ["go"])
    assert result.getTurns() == (context.turns if expected == Status.SUCCEEDED else [])


@pytest.mark.unit
@pytest.mark.parametrize("change", ["changed-part", "missing-part", "missing-message", "reused-part-id", "bool-as-number"])
def test_late_observation_mismatch_preserves_only_verified_prefix(tmp_path, change):
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    session = product.session_id

    def answer(identifier, text):
        return {"id": identifier, "type": "text", "text": text, "time": {"end": 2}}

    first = nativeMessage(session, "first", "assistant", [answer("p1", "kept")], parentID="msg_prompt")
    owner = first if change != "missing-message" else nativeMessage(
        session, "missing", "assistant", [], parentID="msg_prompt",
    )
    bad = {**answer("p2", "observed"), "messageID": owner["info"]["id"], "sessionID": session}
    if change == "bool-as-number":
        bad["data"] = [{"flag": True}]
    for part in (first["parts"][0], bad):
        product.readEvent(json.dumps({"type": "text", "sessionID": session, "part": part}))
    if change == "changed-part":
        first["parts"].append({**bad, "text": "changed"})
    elif change == "bool-as-number":
        first["parts"].append({**bad, "data": [{"flag": 1}]})
    later_part = bad if change == "reused-part-id" else answer("p3", "not delivered")
    later = nativeMessage(session, "later", "assistant", [later_part], parentID="msg_prompt")
    product.readExport({"info": {"id": session}, "messages": [nativePrompt(session, "go"), first, later]})
    with pytest.raises(ValueError):
        serializer.deserialize(target, product)
    assert [turn.content for turn in target.turns] == ["go", "kept"]


@pytest.mark.integration
@pytest.mark.parametrize("parts,extra_messages,run_status,expected", [
    ([{"type": "text", "text": "missing identity"}], [], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
    ([{"id": "bad", "type": "text", "text": 42, "time": {"end": 2}}], [], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
    ([{"id": "bad", "type": "text", "text": "bad", "time": None}], [], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
    ([{"id": "bad", "type": "tool", "state": []}], [], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
    ([], [{"info": {}, "parts": []}], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
    ([{"id": "unknown", "type": "unknown"}], [], Status.SUCCEEDED, Status.UNSUPPORTED),
    ([{"id": "unknown", "type": "unknown"}], [], Status.FAILED, Status.FAILED),
    ([{"id": "partial", "type": "text", "text": "incomplete"}], [], Status.SUCCEEDED, Status.FAILED),
    ([{"id": "partial", "type": "tool", "state": {"status": "pending"}}], [], Status.SUCCEEDED, Status.FAILED_CONTEXT_VERIFY),
])
def test_bad_export_after_answer_delivers_verified_prefix(tmp_path, parts, extra_messages, run_status, expected):
    class BadExport(ScriptedExecution):
        def execute(self, argv, **kwargs):
            response = super().execute(argv, **kwargs)
            if argv[1] != "export":
                return response
            export = Json.loads(response.stdout)
            reply = export["messages"][-1]
            if parts:
                later = {"id": "later", "type": "text", "text": "not reached", "time": {"end": 9}}
                reply["parts"].extend({**part, "sessionID": self.session, "messageID": "msg_reply"}
                                      for part in (*parts, later))
            export["messages"].extend(extra_messages)
            return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(export))
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    result = AgentResult()
    assert runScript(harness, context, BadExport(run_status=run_status), result) == expected
    assert [turn.content for turn in context.turns] == ["go", "answer"]
    assert all(added is stored for added, stored in zip(result.getTurns(), context.turns, strict=True))


@pytest.mark.integration
@pytest.mark.parametrize("missing_field,output", [
    (None, "original receipt"), (None, ""), ("tool", "original receipt"),
    ("callID", "original receipt"), ("output", "original receipt"),
])
def test_export_preserves_unknown_tool_and_stops_at_incomplete_record(tmp_path, missing_field, output):
    request = {"items": [{"name": "draft", "selected": True}]}
    tool = {"type": "tool", "tool": "extension_review", "callID": "call_extension",
            "metadata": {"source": "extension"}, "extensionData": {"revision": 3}}

    class ToolExport(ScriptedExecution):
        def execute(self, argv, **kwargs):
            response = super().execute(argv, **kwargs)
            if argv[1] != "export":
                return response
            document = Json.loads(response.stdout)
            reply = document["messages"][-1]
            reply["info"]["finish"] = "tool-calls"
            links = {"sessionID": self.session, "messageID": "msg_reply"}
            state = {
                "status": "completed", "input": request, "output": output, "title": "Extension review",
                "metadata": {"details": [1, None]}, "time": {"start": 1, "end": 2},
            }
            part = {**tool, **links, "state": state, "id": "prt_extension"}
            reply["parts"].append(part)
            if missing_field is not None:
                broken = {**part, "id": "prt_broken", "callID": "call_broken"}
                if missing_field == "output":
                    broken["state"] = {key: value for key, value in state.items() if key != "output"}
                else:
                    del broken[missing_field]
                reply["parts"].append(broken)
            self.exported_tool = part
            document["messages"].append(nativeMessage(self.session, "msg_followup", "assistant", [
                {"id": "prt_followup", "type": "text", "text": "after tool", "time": {"end": 3}},
            ], parentID="msg_prompt", finish="stop"))
            return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(document))

    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    prompt = Prompt("go")
    context = AgentContext(turns=[prompt])
    result = AgentResult()
    expected = Status.SUCCEEDED if missing_field is None else Status.FAILED_CONTEXT_VERIFY
    execution = ToolExport()
    assert runScript(harness, context, execution, result) == expected

    delivered = result.getTurns()
    first, before, call, *after = delivered
    assert first is prompt and isinstance(before, Answer) and before.content == "answer"
    assert isinstance(call, CustomToolCall) and call.status == Status.SUCCEEDED
    assert (call.harness_name, call.name, call.call_id) == ("opencode", tool["tool"], tool["callID"])
    assert call.request == request
    assert call.response == {"state": execution.exported_tool["state"], "metadata": tool["metadata"],
                             "extra": {"extensionData": tool["extensionData"]}}
    if expected == Status.SUCCEEDED:
        final, = after
        assert isinstance(final, Answer) and final.content == "after tool"
    else:
        assert after == []
    assert all(turn is stored for turn, stored in zip(delivered, context.turns, strict=True))
    for event, turn in zip(result.events, delivered, strict=True):
        assert event.status == Status.UPDATED and event.turn is turn and event.session_id is None

    restored = AgentContext.fromJson(context.toJson())
    replay = harness.serializer.serialize(restored, tmp_path)
    parts = [part for message in replay.document["messages"] for part in message["parts"]]
    restored_tool = parts[2]
    linkage = {"id", "sessionID", "messageID"}
    assert {key: value for key, value in restored_tool.items() if key not in linkage} == {
        key: value for key, value in execution.exported_tool.items() if key not in linkage
    }
    assert [part["text"] for part in parts if part["type"] == "text"] == [
        "go", "answer", *[turn.content for turn in after],
    ]


@pytest.mark.integration
@pytest.mark.parametrize("duplicate", ["message", "part", "turn", "imported-message", "imported-part"])
def test_duplicate_ids_stop_writeback(tmp_path, monkeypatch, duplicate):
    class DuplicateExport(ScriptedExecution):
        def execute(self, argv, **kwargs):
            response = super().execute(argv, **kwargs)
            if argv[1] != "export":
                return response
            export = Json.loads(response.stdout)
            reply = export["messages"][-1]
            if duplicate == "message":
                export["messages"].append(reply)
            elif duplicate == "part":
                reply["parts"].append(reply["parts"][0])
            elif duplicate == "imported-message":
                identifier = self.imported["messages"][1]["info"]["id"]
                reply["info"]["id"] = reply["parts"][0]["messageID"] = identifier
            elif duplicate == "imported-part":
                reply["parts"][0]["id"] = self.imported["messages"][1]["parts"][0]["id"]
            return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(export))

    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    prompt = Prompt("go")
    history = [Prompt("old"), Answer("old answer"), prompt]
    context = AgentContext(turns=history.copy())
    if duplicate == "turn":
        monkeypatch.setattr("agentrig.utils.context.uuid4", lambda: SimpleNamespace(hex=prompt.id))
    result = AgentResult()
    execution = DuplicateExport(export_only=True)
    assert runScript(harness, context, execution, result) == Status.FAILED_CONTEXT_VERIFY
    assert context.turns[:len(history)] == history
    delivered = result.getTurns()
    if duplicate in ("message", "part"):
        assert [turn.content for turn in delivered] == ["go", "answer"]
        assert all(added is stored for added, stored in zip(delivered, context.turns[2:], strict=True))
    else:
        assert delivered == [] and context.turns == history


def nativeCompaction(session, label, *, tail=None, followup=True, overflow=False):
    marker_id = f"msg_marker_{label}"
    marker = {"id": f"prt_marker_{label}", "type": "compaction", "auto": followup,
              "overflow": overflow}
    if tail is not None:
        marker["tail_start_id"] = tail
    messages = [
        nativeMessage(session, marker_id, "user", [marker]),
        nativeMessage(session, f"msg_summary_{label}", "assistant", [
            {"id": f"prt_start_{label}", "type": "step-start"},
            {"id": f"prt_summary_{label}", "type": "text", "text": f"summary {label}",
             "time": {"start": 10, "end": 11}},
            {"id": f"prt_end_{label}", "type": "step-finish"},
        ], parentID=marker_id, summary=True, finish="stop", agent="compaction",
            mode="compaction", time={"created": 10, "completed": 11}),
    ]
    if followup:
        messages.append(nativeMessage(session, f"msg_cont_{label}", "user", [
            {"id": f"prt_cont_{label}", "type": "text", "text": f"continue {label}",
             "synthetic": True, "metadata": {"compaction_continue": True}, "time": {"start": 12, "end": 12}},
        ]))
    return messages


@pytest.mark.unit
def test_repeated_compaction_maps_public_boundaries_and_reconstructs_pairs(tmp_path):
    serializer = OpenCodeSerializer()
    earlier, prior_answer = Prompt("earlier"), Answer("prior answer")
    context = AgentContext(turns=[earlier, prior_answer, Prompt("current")])
    product = serializer.serialize(context, tmp_path)
    session = product.session_id
    current = nativePrompt(session, product.message)
    first = nativeCompaction(session, "first", tail=current["info"]["id"])
    reply = nativeMessage(session, "msg_reply", "assistant", [
        {"id": "prt_reply", "type": "text", "text": "retained reply", "time": {"end": 14}},
    ], parentID="msg_cont_first", finish="stop")
    second = nativeCompaction(session, "second", tail="msg_reply", followup=False)
    for message in reversed([first[1], reply, second[1]]):
        part = next(part for part in message["parts"] if part["type"] == "text")
        product.readEvent(json.dumps({"type": "text", "sessionID": session, "part": part}))
    imported = product.document["messages"]
    additions = [current, *first, reply, *second]
    product.readExport({"info": {"id": session}, "messages": [*imported, *additions]})
    product.document = {"info": {"id": session}, "prefix": imported, "messages": additions}
    for history in ([earlier], [prior_answer, earlier]):
        original = [*history, context.turns[-1]]
        wrong_target = AgentContext(turns=original.copy())
        with pytest.raises(ValueError):
            serializer.deserialize(wrong_target, product)
        assert wrong_target.turns == original
    first_record, retained, second_record = translatedTurns(serializer, context, product)
    assert isinstance(first_record, Compaction) and isinstance(second_record, Compaction)
    assert (first_record.content, first_record.replaces_through, first_record.continuation) == (
        "summary first", prior_answer.id, "continue first",
    )
    assert (second_record.content, second_record.replaces_through, second_record.continuation) == (
        "summary second", first_record.id, None,
    )

    assert all(added is stored for added, stored in zip(
        (first_record, retained, second_record), context.turns[3:], strict=True,
    ))
    context.turns.append(Prompt("next"))
    replay = serializer.serialize(context, tmp_path)
    messages = replay.document["messages"]
    tail, marker, summary = messages
    assert tail["parts"][0]["text"] == retained.content == "retained reply"
    assert marker["parts"][0]["type"] == "compaction"
    assert summary["info"]["summary"] and summary["info"]["finish"] == "stop"
    assert summary["info"]["parentID"] == marker["info"]["id"]
    assert summary["parts"][0]["text"] == second_record.content
    assert marker["parts"][0]["tail_start_id"] == tail["info"]["id"]
    second_record.replaces_through = context.turns[2].id
    with pytest.raises(NotImplementedError):
        serializer.serialize(context, tmp_path)


@pytest.mark.unit
@pytest.mark.parametrize("shape,error", [
    ("bad-tail", ValueError), ("bad-parent", ValueError), ("failed-summary", ValueError),
    ("overflow", NotImplementedError), ("failed-overflow", ValueError),
    ("overflow-missing-tail", ValueError), ("overflow-future-tail", ValueError), ("reasoning", NotImplementedError),
    ("wrong-first-user", ValueError),
])
def test_invalid_compaction_export_is_not_delivered(tmp_path, shape, error):
    serializer = OpenCodeSerializer()
    prompt = Prompt("go")
    target = AgentContext(turns=[prompt])
    product = serializer.serialize(target, tmp_path)
    session = product.session_id
    current = nativePrompt(session, "other" if shape == "wrong-first-user" else product.message)
    tail = {"bad-tail": "msg_missing", "overflow-missing-tail": "msg_missing",
            "overflow-future-tail": "msg_cont_one"}.get(shape)
    marker, summary, continuation = nativeCompaction(session, "one", overflow="overflow" in shape, tail=tail)
    if shape == "bad-parent":
        summary["info"]["parentID"] = "msg_prompt"
    elif shape in ("failed-summary", "failed-overflow"):
        summary["info"]["error"] = {"name": "UnknownError"}
    elif shape == "reasoning":
        summary["parts"][1]["type"] = "reasoning"
    product.readExport({"info": {"id": session}, "messages": [current, marker, summary, continuation]})
    with pytest.raises(error):
        serializer.deserialize(target, product)
    assert len(target.turns) == 1 and target.turns[0] is prompt


@pytest.mark.unit
def test_increment_without_admitted_prompt_does_not_write(tmp_path):
    serializer = OpenCodeSerializer()
    product = serializer.serialize(AgentContext(turns=[Prompt("go")]), tmp_path)
    readReply(product, {"info": {"id": "reply"}, "parts": [
        {"id": "text", "type": "text", "text": "answer", "time": {"end": 1}},
    ]})
    target = AgentContext(turns=[Prompt("go")])
    with pytest.raises(ValueError):
        serializer.deserialize(target, product)
    assert [turn.content for turn in target.turns] == ["go"]


@pytest.mark.unit
@pytest.mark.parametrize("change", ["omitted", "reordered", "role", "parentID", "summary", "parts", "observed-history"])
def test_imported_prefix_cannot_be_changed_or_observed_as_new(tmp_path, change):
    serializer = OpenCodeSerializer()
    history = [Prompt("old"), Answer("old answer"), Prompt("go")]
    target = AgentContext(turns=history.copy())
    product = serializer.serialize(target, tmp_path)
    export = deepcopy(product.document)
    imported_prompt, imported_answer = export["messages"]
    if change == "observed-history":
        event = {"type": "text", "sessionID": product.session_id, "part": imported_answer["parts"][0]}
        with pytest.raises(ValueError):
            product.readEvent(json.dumps(event))
    else:
        if change == "omitted":
            export["messages"].pop()
        elif change == "reordered":
            export["messages"] = [imported_answer, imported_prompt]
        elif change == "parts":
            imported_answer["parts"][0]["text"] = "changed"
        else:
            imported_answer["info"][change] = {"role": "user", "parentID": "foreign", "summary": True}[change]
        with pytest.raises(ValueError):
            product.readExport(export)
    assert serializer.deserialize(target, product) == (None, None)
    assert target.turns == history


@pytest.mark.unit
def test_export_rejects_new_assistant_linked_to_old_prompt(tmp_path):
    serializer = OpenCodeSerializer()
    target = AgentContext(turns=[Prompt("old"), Answer("old answer"), Prompt("go")])
    product = serializer.serialize(target, tmp_path)
    history = product.document["messages"]
    session = product.session_id
    reply = nativeMessage(session, "msg_reply", "assistant", [
        {"id": "prt_reply", "type": "text", "text": "unlinked reply", "time": {"end": 4}},
    ], parentID=history[0]["info"]["id"])
    product.readExport({"info": {"id": session}, "messages": [*history, nativePrompt(session, "go"), reply]})
    product.document = {"info": {"id": session}, "prefix": history, "messages": [nativePrompt(session, "go"), reply]}
    with pytest.raises(ValueError):
        translatedTurns(serializer, target, product)


@pytest.mark.integration
def test_second_cancel_interrupts_export_preserving_live_parts(tmp_path):
    class InterruptedExport(ScriptedExecution):
        def execute(self, argv, **kwargs):
            if argv[1] == "export":
                self.cancelled_at_export = self.cancellationRequested()
            return super().execute(argv, **kwargs)

    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    context = AgentContext(turns=[Prompt("go")])
    execution = InterruptedExport(run_status=Status.CANCELLED, export_status=Status.CANCELLED)
    result = AgentResult()
    assert runScript(harness, context, execution, result) == Status.CANCELLED
    assert [turn.content for turn in result.getTurns()[:2]] == ["go", "answer"]
    assert [argv[1] for argv, _ in execution.calls] == ["--version", "import", "run", "export"]
    assert execution.cancelled_at_export and execution.calls[-1][1]["cleanup"] is True


@pytest.mark.unit
def test_pruned_tool_is_rejected_on_export_and_import(tmp_path):
    serializer = OpenCodeSerializer()
    current = Prompt("go")
    target = AgentContext(turns=[current])
    product = serializer.serialize(target, tmp_path)
    state = {"status": "completed", "input": {}, "output": "cleared", "time": {"compacted": 3}}
    tool = {"id": "prt_tool", "type": "tool", "tool": "custom", "callID": "call", "state": state}
    readReply(product, {"info": {"id": "msg_reply"}, "parts": [tool]})
    with pytest.raises(NotImplementedError):
        translatedTurns(serializer, target, product)
    turn = CustomToolCall("call", Status.SUCCEEDED, "opencode", "custom", {}, {"state": state}, None)
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[current, turn, Prompt("next")]), tmp_path)


@pytest.mark.integration
@pytest.mark.parametrize("probe,expected", [
    (ExecutionResult(Status.TIMEOUT, None, error="probe deadline expired"), Status.TIMEOUT),
    (ExecutionResult(Status.FAILED, 17), Status.FAILED),
    (ExecutionResult(Status.SUCCEEDED, 0, stdout="1.18.2\n"), Status.FAILED),
    (ExecutionResult(Status.SUCCEEDED, 0, stdout="garbage\n"), Status.FAILED),
])
def test_version_probe_blocks_import(tmp_path, probe, expected):
    class FailedProbe(ScriptedExecution):
        def execute(self, argv, **kwargs):
            self.calls.append((argv, kwargs))
            return probe
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = FailedProbe()
    assert runScript(harness, context, execution) == expected
    assert [call[0][1] for call in execution.calls] == ["--version"]


@pytest.mark.integration
def test_cancelled_probe_stops_before_import_and_cleans(tmp_path):
    class CancelledProbe(ScriptedExecution):
        def execute(self, argv, **kwargs):
            self.calls.append((argv, kwargs))
            return ExecutionResult(Status.CANCELLED, None)
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    execution = CancelledProbe()
    assert runScript(harness, context, execution) == Status.CANCELLED
    assert [call[0][1] for call in execution.calls] == ["--version"]
    assert not list((config.env.home_cache / "opencode").iterdir())


@pytest.mark.integration
@pytest.mark.parametrize(
    "run_status, export_status, expected", [
        (Status.SUCCEEDED, Status.CANCELLED, Status.CANCELLED),
        (Status.SUCCEEDED, Status.FAILED, Status.FAILED_CONTEXT_VERIFY),
        (Status.FAILED, Status.CANCELLED, Status.FAILED),
        (Status.FAILED, Status.SUCCEEDED, Status.FAILED),
    ],
)
def test_completed_run_events_verify_against_export(
    tmp_path, run_status, export_status, expected,
):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("question")])
    execution = ScriptedExecution(run_status=run_status, export_status=export_status)

    result = AgentResult()
    assert runScript(harness, context, execution, result) == expected
    assert isinstance(context.turns[-1], Answer) == (export_status == Status.SUCCEEDED)
    assert result.getTurns() == (context.turns if export_status == Status.SUCCEEDED else [])


@pytest.mark.integration
@pytest.mark.parametrize("finish,tool_state,expected", [
    ("tool-calls", None, Status.FAILED), ("tool-calls", "error", Status.FAILED),
    ("stop", "error", Status.SUCCEEDED), ("stop", "running", Status.FAILED),
])
def test_tool_state_and_session_finish_determine_outcome(tmp_path, finish, tool_state, expected):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    assert runScript(harness, context, ScriptedExecution(finish=finish, tool_state=tool_state)) == expected


@pytest.mark.integration
@pytest.mark.parametrize("tool_state,missing_field,expected", [
    ({"status": "pending", "input": {}, "raw": ""}, "tool", Status.FAILED_CONTEXT_VERIFY),
    ({"status": "running", "input": {}, "time": {"start": 3}}, "callID", Status.FAILED_CONTEXT_VERIFY),
    ({"status": "running", "input": {}, "time": {"start": 3}}, None, Status.CANCELLED),
])
def test_cancelled_export_distinguishes_bad_tool_identity_from_unfinished_tool(tmp_path, tool_state, missing_field, expected):
    class CancelledWithTool(ScriptedExecution):
        def execute(self, argv, **kwargs):
            response = super().execute(argv, **kwargs)
            if argv[1] == "run":
                self.cancelled = True
                return ExecutionResult(Status.CANCELLED, None, response.stdout)
            if argv[1] == "export":
                document = Json.loads(response.stdout)
                reply = document["messages"][-1]
                reply["info"].pop("finish")
                part = {"id": "prt_unfinished", "type": "tool", "tool": "extension_review", "callID": "call",
                        "sessionID": self.session, "messageID": "msg_reply", "state": tool_state}
                if missing_field is not None:
                    del part[missing_field]
                reply["parts"].append(part)
                return ExecutionResult(Status.SUCCEEDED, 0, json.dumps(document))
            return response

    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    context = AgentContext(turns=[Prompt("go")])
    result = AgentResult()
    assert runScript(harness, context, CancelledWithTool(), result) == expected
    assert [turn.content for turn in context.turns] == ["go", "answer"]
    assert all(turn is stored for turn, stored in zip(result.getTurns(), context.turns, strict=True))


@pytest.mark.integration
def test_cancelled_run_with_independently_malformed_part_fails(tmp_path):
    class CancelledWithBadPart(ScriptedExecution):
        def execute(self, argv, **kwargs):
            if argv[1] == "run":
                self.calls.append((argv, kwargs))
                self.prompt = kwargs["stdin"]
                self.extra_parts = []
                self.cancelled = True
                on_stdout = kwargs["on_stdout"]
                on_stdout(json.dumps({
                    "type": "text",
                    "sessionID": self.session,
                    "part": {
                        "id": "prt_bad",
                        "sessionID": self.session,
                        "messageID": "msg_1",
                        "type": "text",
                        "text": 42,
                        "time": {"end": 1},
                    },
                }) + "\n")
                return ExecutionResult(Status.CANCELLED, None)
            return super().execute(argv, **kwargs)

    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("go")])
    assert runScript(harness, context, CancelledWithBadPart()) == Status.FAILED_CONTEXT_VERIFY


@pytest.mark.integration
def test_provider_overlay_includes_custom_headers_when_present(tmp_path):
    model = ModelSpec("cannbot", ApiFormat.OPENAI_COMPATIBLE, "DeepSeek-V4.1-Flash")
    spec = ProviderSpec(
        "cannbot",
        ApiFormat.OPENAI_COMPATIBLE,
        "https://cannbot.hicann.cn/gateway/compatible-mode/v1",
        "jwt-secret",
        (),
        {"x-api-vkey": "vk-secret"},
    )
    config = agentConfig(tmp_path, spec=spec, model=model)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("question")])
    execution = ScriptedExecution()
    assert runScript(harness, context, execution) == Status.SUCCEEDED
    run = next(kwargs for argv, kwargs in execution.calls if argv[1] == "run")
    overlay = Json.loads(run["env"]["OPENCODE_CONFIG_CONTENT"])
    assert overlay["provider"]["cannbot"]["options"] == {
        "baseURL": "https://cannbot.hicann.cn/gateway/compatible-mode/v1",
        "apiKey": "jwt-secret",
        "headers": {"x-api-vkey": "vk-secret"},
    }


@pytest.mark.unit
def test_opencode_context_records_step_finish_token_usage(tmp_path):
    product = OpenCodeSerializer().serialize(AgentContext(turns=[Prompt("hi")]), tmp_path)
    assert product.token_usage is None

    product.readEvent(json.dumps({
        "type": "step_finish",
        "sessionID": product.session_id,
        "part": {
            "id": "prt_1",
            "sessionID": product.session_id,
            "messageID": "msg_1",
            "type": "step-finish",
            "tokens": {"input": 40, "output": 15, "cache": {"read": 10, "write": 5}},
        },
    }))
    assert product.token_usage == 70

    # Synthetic zero total does not clobber a previously observed non-zero value.
    product.recordTokenUsage({"total": 0})
    assert product.token_usage == 70

    # Explicit non-zero total overwrites (does not accumulate).
    product.recordTokenUsage({"total": 120, "input": 10, "output": 2})
    assert product.token_usage == 120


@pytest.mark.integration
def test_opencode_export_populates_result_token_usage(tmp_path):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("question")])
    execution = ScriptedExecution()
    original_execute = execution.execute

    def execute_with_tokens(argv, **kwargs):
        result = original_execute(argv, **kwargs)
        if argv[1] == "export" and result.status == Status.SUCCEEDED:
            doc = Json.loads(result.stdout)
            for item in doc["messages"]:
                if item.get("info", {}).get("role") == "assistant":
                    item["info"]["tokens"] = {"input": 50, "output": 12, "cache": {"read": 8, "write": 0}}
            return ExecutionResult(Status.SUCCEEDED, 0, stdout=json.dumps(doc))
        return result

    execution.execute = execute_with_tokens
    result = AgentResult()
    assert runScript(harness, context, execution, result) == Status.SUCCEEDED
    assert result.token_usage == 70


@pytest.mark.integration
@pytest.mark.parametrize(("error_obj", "expected"), [
    ({"name": "ContextOverflowError", "data": {"message": "context limit reached"}}, Status.FAILED_CONTEXT_OVERFLOW),
    ({"name": "APIError", "data": {"responseBody": json.dumps({"error": {"code": "context_length_exceeded"}})}}, Status.FAILED_CONTEXT_OVERFLOW),
    ({"name": "APIError", "data": {"responseBody": json.dumps({"error": {"message": "This model's maximum context length is 8192 tokens."}})}}, Status.FAILED_CONTEXT_OVERFLOW),
    ({"name": "APIError", "data": {"responseBody": json.dumps({"error": {"code": "rate_limit_exceeded"}})}}, Status.FAILED),
    ({"name": "UnknownError", "data": {"message": "boom"}}, Status.FAILED),
])
def test_opencode_maps_explicit_context_overflow_errors(tmp_path, error_obj, expected):
    config = agentConfig(tmp_path)
    harness = OpenCodeHarnessFactory.getHarness(config)
    context = AgentContext(turns=[Prompt("question")])
    execution = ScriptedExecution()
    original_execute = execution.execute

    def execute_with_error(argv, **kwargs):
        result = original_execute(argv, **kwargs)
        if argv[1] == "run":
            return ExecutionResult(Status.FAILED, 1, stderr="overflow")
        if argv[1] == "export" and result.status == Status.SUCCEEDED:
            doc = Json.loads(result.stdout)
            for item in doc["messages"]:
                if item.get("info", {}).get("role") == "assistant":
                    item["info"]["error"] = error_obj
                    item["info"].pop("finish", None)
            return ExecutionResult(Status.SUCCEEDED, 0, stdout=json.dumps(doc))
        return result

    execution.execute = execute_with_error
    result = AgentResult()
    assert runScript(harness, context, execution, result) == expected
    assert expected.base() == Status.FAILED


@pytest.mark.integration
def test_opencode_live_delivers_tool_call_during_run_without_duplicates(tmp_path):
    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    prompt = Prompt("run a check")
    context, result = AgentContext(turns=[prompt]), AgentResult()
    execution = ScriptedExecution()
    original_execute = execution.execute
    observed_during_run = []
    tool_part = {
        "id": "prt_tool", "messageID": "msg_reply", "type": "tool", "tool": "bash", "callID": "call_live_1",
        "state": {"status": "completed", "input": {"command": "echo hi"}, "output": "hi\n",
                  "title": "echo hi", "metadata": {"output": "hi\n", "exit": 0, "truncated": False},
                  "time": {"start": 1, "end": 2}},
    }

    def execute(argv, **kwargs):
        if argv[1] == "run":
            part = {**tool_part, "sessionID": execution.session}
            kwargs["on_stdout"](json.dumps({"type": "tool_use", "sessionID": execution.session, "part": part}) + "\n")
            observed_during_run.append((any(c[0][1] == "export" for c in execution.calls), list(result.getTurns())))
            outcome = original_execute(argv, **kwargs)
            execution.extra_parts = [part]
            return outcome
        return original_execute(argv, **kwargs)

    execution.execute = execute
    assert runScript(harness, context, execution, result) == Status.SUCCEEDED
    export_called_yet, live_turns = observed_during_run[0]
    assert export_called_yet is False
    assert len(live_turns) == 2 and isinstance(live_turns[1], BashToolCall) and live_turns[1].call_id == "call_live_1"
    final_turns = result.getTurns()
    assert len(final_turns) == 3 and final_turns[1] is live_turns[1] and isinstance(final_turns[2], Answer)
    assert context.turns == final_turns


@pytest.mark.unit
def test_opencode_export_failure_sets_status_desc(tmp_path):
    harness = OpenCodeHarnessFactory.getHarness(agentConfig(tmp_path))
    context, result = AgentContext(turns=[Prompt("check")]), AgentResult()
    execution = ScriptedExecution()
    original_execute = execution.execute

    def execute_with_bad_export(argv, **kwargs):
        if argv[1] == "export":
            return ExecutionResult(Status.FAILED, 1, stderr="session db locked")
        return original_execute(argv, **kwargs)

    execution.execute = execute_with_bad_export
    status = runScript(harness, context, execution, result)
    assert status == Status.FAILED_CONTEXT_VERIFY
    assert status.desc == "stage=export; returncode=1; session db locked"
    result._publish(status)
    assert result.status == Status.FAILED_CONTEXT_VERIFY
    assert result.status.desc == "stage=export; returncode=1; session db locked"
    assert result.events[-1].status.desc == "stage=export; returncode=1; session db locked"
