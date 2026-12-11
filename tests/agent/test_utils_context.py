"""Unit tests for the caller-owned context model."""

import copy
from pathlib import Path
import json

import pytest

from agentrig import Compaction, Json
from agentrig.utils.context import (
    AgentContext, Answer, BashToolCall, CustomToolCall, EditToolCall,
    GrepToolCall, PersistContext, ProjectContext, Prompt, ReadToolCall,
    Reasoning, ReasoningState, Status, SystemContext, TurnContext,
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
        ReadToolCall("read", Status.SUCCEEDED, "src/a", "body", False),
        EditToolCall("edit", Status.SUCCEEDED, "src/a", 1, "a", "b"),
        EditToolCall("edit", Status.SUCCEEDED, "src/a", 2, "c", "d"),
        GrepToolCall("grep", Status.SUCCEEDED, "x", [{"line": 1}], False),
        BashToolCall("bash", Status.SUCCEEDED, "true", "", "", exit_code=0),
        CustomToolCall("custom", Status.FAILED, "product", "tool", {"x": [1]}, {"reason": "bad"}, error="bad"),
        WriteToolCall("write", Status.SUCCEEDED, "a", "body", True),
        GlobToolCall("glob", Status.SUCCEEDED, "*.py", matches=["a.py"]),
        WebFetchToolCall("web", Status.SUCCEEDED, "https://example.test", content="body"),
        SubagentToolCall("subagent", Status.SUCCEEDED, "worker", "desc", "task"),
    ])
    document = Json.loads(json.dumps(context.toJson()))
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
    assert ProjectContext().files == []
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


@pytest.mark.parametrize("field,value", [
    ("content", ""), ("content", 1),
    ("replaces_through", ""), ("replaces_through", None),
    ("continuation", ""), ("continuation", 1),
])
def test_compaction_validates_fields_at_construction_and_after_edit(field, value):
    valid = {"content": "summary", "replaces_through": "earlier"}
    with pytest.raises(ValueError):
        Compaction(**(valid | {field: value}))
    compaction = Compaction(**valid)
    setattr(compaction, field, value)
    with pytest.raises(ValueError):
        compaction.toJson()


def test_compaction_without_continuation_uses_explicit_json_null():
    document = Compaction("summary", "earlier", id="compacted").toJson()
    assert document == {"type": "compaction", "id": "compacted", "content": "summary",
                        "replaces_through": "earlier", "continuation": None}
    assert isinstance(TurnContext.fromJson(document), Compaction)
    del document["continuation"]
    with pytest.raises(ValueError):
        TurnContext.fromJson(document)


@pytest.mark.parametrize("order", [
    ("compaction",),
    ("compaction", "target"),
    ("target", "compaction", "duplicate"),
])
def test_context_rejects_invalid_compaction_references_after_edit(order):
    target = Prompt("earlier", id="target")
    compaction = Compaction("summary", target.id)
    context = AgentContext(turns=[target, compaction])
    turns = {"target": target, "compaction": compaction, "duplicate": Answer("later", id=target.id)}
    context.turns[:] = [turns[key] for key in order]
    with pytest.raises(ValueError):
        context.validate()
    with pytest.raises(ValueError):
        context.fork()


def test_context_rejects_compaction_that_references_itself():
    context = AgentContext()
    context.turns.append(Compaction("summary", "self", id="self"))
    with pytest.raises(ValueError):
        context.validate()


def test_tool_validation_and_json_values():
    with pytest.raises(ValueError):
        EditToolCall("id", Status.SUCCEEDED, "a", 0, "a", "b")
    with pytest.raises(ValueError):
        CustomToolCall("id", Status.SUCCEEDED, "native", "x", {"bad": object()}, {})
    with pytest.raises(ValueError):
        ReadToolCall("id", Status.SUCCEEDED, "a", "", False, error="bad")


@pytest.mark.parametrize("status,wire_value", [
    (Status.SUCCEEDED, "succeeded"), (Status.FAILED, "failed"),
    (Status.CANCELLED, "cancelled"), (Status.REJECTED, "rejected"),
    (Status.TIMEOUT, "timeout"), (Status.UNSUPPORTED, "unsupported"),
])
def test_tool_status_json_round_trip(status, wire_value):
    tool = ReadToolCall("read", status, "a", "", False)
    document = tool.toJson()
    assert document["status"] == wire_value
    assert TurnContext.fromJson(document).status is status
    for invalid in (status.value, False, "pending", "running"):
        with pytest.raises(ValueError):
            TurnContext.fromJson({**document, "status": invalid})


def test_tool_status_requires_terminal_status_member():
    for invalid in (0, False, "succeeded"):
        with pytest.raises(TypeError):
            ReadToolCall("read", invalid, "a", "", False)
    for invalid in (Status.PENDING, Status.RUNNING):
        with pytest.raises(ValueError):
            ReadToolCall("read", invalid, "a", "", False)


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
            GrepToolCall("g1", Status.SUCCEEDED, "pat", [{"line": 1}], False),
            CustomToolCall("c1", Status.SUCCEEDED, "native", "tool", {"nested": [1]}, {"ok": True}),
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
