"""Unit tests for the caller-owned context model."""

import copy
from pathlib import Path
import json

import pytest

from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, CustomToolCall, EditToolCall,
    GrepToolCall, PersistContext, ProjectContext, Prompt, ReadToolCall,
    Reasoning, ReasoningState, SystemContext, ToolStatus, TurnContext,
    WriteToolCall, GlobToolCall, WebFetchToolCall, SubagentToolCall,
)

pytestmark = pytest.mark.unit


def test_context_roundtrip_preserves_order_paths_and_tool_pairs():
    context = AgentContext(persist=PersistContext(
        SystemContext("meta", "tools", {"skill": ("cue", "~/skill")}),
        ProjectContext(["project"], ["../project.md"]),
    ))
    context.turns.extend([
        Prompt.fromInput(("work", ["./input.md"], ["skill"])),
        Reasoning(ReasoningState.SUMMARY, "thinking"), Answer("answer"),
        ReadToolCall("read", ToolStatus.SUCCEEDED, "src/a", "body", False),
        EditToolCall("edit", ToolStatus.SUCCEEDED, "src/a", 1, "a", "b"),
        EditToolCall("edit", ToolStatus.SUCCEEDED, "src/a", 2, "c", "d"),
        GrepToolCall("grep", ToolStatus.SUCCEEDED, "x", [{"line": 1}], False),
        BashToolCall("bash", ToolStatus.SUCCEEDED, "true", "", "", exit_code=0),
        CustomToolCall("custom", ToolStatus.FAILED, "product", "tool", {"x": [1]}, {"reason": "bad"}, error="bad"),
        WriteToolCall("write", "succeeded", "a", "body", True),
        GlobToolCall("glob", "succeeded", "*.py", matches=["a.py"]),
        WebFetchToolCall("web", "succeeded", "https://example.test", content="body"),
        SubagentToolCall("subagent", "succeeded", "worker", "desc", "task"),
    ])
    document = json.loads(json.dumps(context.toJson()))
    restored = AgentContext.fromJson(document)
    assert restored.toJson() == document
    assert restored.persist.system.skills["skill"][1] == Path("~/skill")
    assert restored.turns[0].skills == ["skill"]
    assert restored.turns[-3].matches == (Path("a.py"),)
    assert restored.turns[4].call_id == restored.turns[5].call_id
    restored.turns.reverse()
    restored.turns.pop()
    restored.validate()


def test_defaults_and_prompt_input():
    assert ProjectContext().files == [Path("AGENTS.md"), Path("CLAUDE.md")]
    prompt = Prompt.fromInput("hello")
    assert Prompt.fromInput(prompt) is prompt
    assert Prompt.fromInput(("hello", ["~/file"])).files == [Path("~/file")]
    for invalid in (None, ["x", []], ("x", None), ("x", [42]), ("x", None, []), ("x", [], None), ("x", [], [""])):
        with pytest.raises((TypeError, ValueError)):
            Prompt.fromInput(invalid)


def test_strict_documents_and_mutable_list_validation():
    context = AgentContext(turns=[Prompt("one")])
    document = context.toJson()
    document["persist"]["system"]["extra"] = 1
    with pytest.raises(ValueError):
        AgentContext.fromJson(document)
    document = context.toJson()
    document["turns"][0]["extra"] = 1
    with pytest.raises(ValueError):
        AgentContext.fromJson(document)
    context.turns.append(context.turns[0])
    with pytest.raises(ValueError):
        context.validate()
    with pytest.raises(ValueError):
        TurnContext.fromJson({"type": "unknown"})
    document = Prompt("one").toJson()
    document["skills"] = None
    with pytest.raises(ValueError):
        TurnContext.fromJson(document)


def test_tool_validation_and_json_values():
    with pytest.raises(ValueError):
        EditToolCall("id", "succeeded", "a", 0, "a", "b")
    with pytest.raises(ValueError):
        CustomToolCall("id", "succeeded", "native", "x", {"bad": object()}, {})
    with pytest.raises(ValueError):
        ReadToolCall("id", "succeeded", "a", "", False, error="bad")


def test_context_public_lock_present_and_excluded_from_json():
    context = AgentContext(turns=[Prompt("hello")])
    assert hasattr(context, "lock")
    assert context.lock.acquire(blocking=False)
    context.lock.release()

    document = context.toJson()
    assert "lock" not in document

    restored = AgentContext.fromJson(document)
    assert hasattr(restored, "lock")
    assert restored.lock is not context.lock
    with context.lock:
        assert restored.lock.acquire(blocking=False)
        restored.lock.release()


def test_context_fork_creates_isolated_branch_and_saves_independently(tmp_path):
    context = AgentContext(
        persist=PersistContext(
            SystemContext("meta", "tools", {"skill": ("cue", "~/skill")}),
            ProjectContext(["project"], ["AGENTS.md"]),
        ),
        turns=[
            Prompt.fromInput(("work", ["./input.md"], ["skill"])),
            GrepToolCall("g1", ToolStatus.SUCCEEDED, "pat", [{"line": 1}], False),
            CustomToolCall("c1", ToolStatus.SUCCEEDED, "native", "tool", {"nested": [1]}, {"ok": True}),
            Answer("done"),
        ],
    )
    context.save(tmp_path)
    assert context.revision == 1

    forked = context.fork()
    assert forked.id != context.id
    assert forked.revision == 0
    assert forked.lock is not context.lock
    assert context.lock.acquire(blocking=False)
    context.lock.release()
    assert forked.lock.acquire(blocking=False)
    forked.lock.release()

    forked.persist.system.meta = "changed"
    forked.persist.system.skills["skill"] = ("other", Path("~/other"))
    forked.persist.system.skills["extra"] = ("new", Path("~/new"))
    forked.persist.project.texts.append("branch note")
    forked.persist.project.files.append(Path("EXTRA.md"))
    forked.turns[0].files.append(Path("extra.txt"))
    forked.turns[0].skills.append("extra")
    forked.turns[1].matches[0]["line"] = 99
    forked.turns[2].request["nested"].append(2)
    forked.turns.append(Answer("branch"))

    assert context.persist.system.meta == "meta"
    assert context.persist.system.skills == {"skill": ("cue", Path("~/skill"))}
    assert context.persist.project.texts == ["project"]
    assert context.persist.project.files == [Path("AGENTS.md")]
    assert len(context.turns) == 4
    assert context.turns[0].files == [Path("./input.md")]
    assert context.turns[0].skills == ["skill"]
    assert context.turns[1].matches[0]["line"] == 1
    assert context.turns[2].request["nested"] == [1]

    forked.save(tmp_path)
    assert forked.revision == 1
    context.save(tmp_path)
    assert context.revision == 2
    assert set(AgentContext.listContexts(tmp_path)) == {context.id, forked.id}
    assert len(AgentContext.load(context.id, tmp_path).turns) == 4
    assert len(AgentContext.load(forked.id, tmp_path).turns) == 5


def test_context_fork_rejects_locked_and_releases_lock_on_validation_error():
    context = AgentContext(turns=[Prompt("hello")])
    with context.lock:
        with pytest.raises(RuntimeError):
            context.fork()

    forked = context.fork()
    assert forked.id != context.id

    context.turns.append(context.turns[0])
    with pytest.raises(ValueError):
        context.fork()
    assert context.lock.acquire(blocking=False)
    context.lock.release()


def test_context_copy_and_deepcopy_delegate_to_fork():
    context = AgentContext(
        persist=PersistContext(SystemContext("meta"), ProjectContext(["note"], ["AGENTS.md"])),
        turns=[Prompt("hello")],
    )
    shallow = copy.copy(context)
    deep = copy.deepcopy(context)

    for cloned in (shallow, deep):
        assert cloned.id != context.id
        assert cloned.revision == 0
        assert cloned.lock is not context.lock
        cloned.persist.project.texts.append("branch")
        cloned.turns.append(Answer("reply"))

    assert context.persist.project.texts == ["note"]
    assert len(context.turns) == 1

    pair = copy.deepcopy([context, context])
    assert pair[0] is pair[1]
    assert pair[0].id != context.id

    with context.lock:
        with pytest.raises(RuntimeError):
            copy.copy(context)
        with pytest.raises(RuntimeError):
            copy.deepcopy(context)
