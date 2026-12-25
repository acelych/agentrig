"""Unit tests for the caller-owned context model."""

import copy
from pathlib import Path
import json

import pytest

from agentrig import (
    AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, CustomToolDesc,
    EditToolCall, File, FileType, GlobToolCall, GrepToolCall, Json, PersistContext, Prompt, ReadToolCall,
    Reasoning, ReasoningState, SkillToolCall, Status, SubagentToolCall, ToolDesc,
    TurnContext, WebFetchToolCall, WriteToolCall,
)

pytestmark = pytest.mark.unit


def test_context_roundtrip_preserves_order_paths_and_tool_pairs(tmp_path):
    attachment = tmp_path / "input.md"
    attachment.write_text("input", encoding="utf-8")
    context = AgentContext(persist=PersistContext(
        system="meta", instructions=["project", Path("../project.md")],
        skills={"skill": ("cue", Path("~/skill"))},
    ))
    context.turns.extend([
        Prompt.fromInput(["work", attachment, {"skill"}]),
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
    assert restored.persist.instructions == ["project", Path("../project.md")]
    assert restored.persist.skills == {"skill": ("cue", Path("~/skill"))}
    assert restored.turns[0].content == ["work", File(attachment), {"skill"}]
    assert restored.turns[-3].matches == (Path("a.py"),)
    assert restored.turns[4].call_id == restored.turns[5].call_id
    restored.turns.reverse()
    restored.turns.pop()
    restored.validate()


def test_defaults_and_prompt_input():
    first = AgentContext()
    second = AgentContext()
    first.persist.system = "guide"
    first.persist.instructions.append("note")
    first.persist.tools.append(ToolDesc(name="read"))
    first.persist.skills["lookup"] = ("cue", "body")
    assert second.persist.system is None
    assert second.persist.instructions == []
    assert second.persist.tools == []
    assert second.persist.skills == {}
    prompt = Prompt.fromInput("hello")
    assert Prompt.fromInput(prompt) is prompt
    assert Prompt.fromInput("~/file").content == "~/file"
    for invalid in (None, [], ["x", []], ("x", []), ("x", [], ["skill"]), [set()], [{" "}], [{42}]):
        with pytest.raises(ValueError):
            Prompt.fromInput(invalid)


@pytest.mark.parametrize(("name", "kind"), [
    ("image.PNG", FileType.IMAGE), ("manual.PDF", FileType.PDF),
    ("diagram.svg", FileType.TEXT), ("unknown.bin", FileType.UNKNOWN),
])
def test_file_classifies_by_suffix_without_reading_bytes(tmp_path, monkeypatch, name, kind):
    target = tmp_path / name
    target.touch()
    monkeypatch.chdir(tmp_path)
    prompt = Prompt.fromInput([Path(name)])
    monkeypatch.chdir(tmp_path.parent)
    assert prompt.content[0].path == target
    assert prompt.content[0].type is kind
    with pytest.raises(FileNotFoundError):
        File(tmp_path / "missing")
    with pytest.raises(ValueError, match="regular file"):
        File(tmp_path)


def test_prompt_copies_lists_and_sets_and_keeps_skill_groups_in_place(tmp_path):
    target = tmp_path / "existing.png"
    target.touch()
    skills = {"zeta", "alpha"}
    entry = File(target)
    input_parts = ["before", skills, entry, {"omega"}, "after"]
    prompt = Prompt(input_parts)
    input_parts.clear()
    skills.clear()
    document = prompt.toJson()
    assert document["content"] == [
        {"type": "text", "text": "before"}, {"type": "skills", "names": ["alpha", "zeta"]},
        {"type": "file", "path": str(target)}, {"type": "skills", "names": ["omega"]},
        {"type": "text", "text": "after"},
    ]
    assert TurnContext.fromJson(document).content == ["before", {"alpha", "zeta"}, entry, {"omega"}, "after"]


@pytest.mark.parametrize("part", [
    {"type": "file", "path": "relative.png"}, {"type": "unknown"},
    {"type": "text", "text": 1}, {"type": "skills", "names": ["x", "x"]},
])
def test_prompt_rejects_invalid_tagged_document(part):
    with pytest.raises(ValueError):
        TurnContext.fromJson({"type": "prompt", "id": "prompt", "content": [part]})


def test_read_content_keeps_request_path_and_ordered_tool_material(tmp_path):
    target = tmp_path / "report.pdf"
    target.touch()
    attachment = File(target)
    source = ["header", attachment, "tail"]
    call = ReadToolCall("read", Status.SUCCEEDED, "report.pdf", source, True, offset=2, limit=4)
    source.clear()
    document = call.toJson()
    assert document["content"] == [
        {"type": "text", "text": "header"}, {"type": "file", "path": str(target)},
        {"type": "text", "text": "tail"},
    ]
    restored = TurnContext.fromJson(document)
    assert restored.content == ["header", attachment, "tail"]
    assert (restored.path, restored.offset, restored.limit, restored.truncated) == (Path("report.pdf"), 2, 4, True)
    with pytest.raises(ValueError):
        ReadToolCall("read", Status.SUCCEEDED, "report.pdf", [target], False)
    with pytest.raises(ValueError):
        TurnContext.fromJson(document | {"content": [{"type": "skills", "names": ["x"]}]})


def test_persist_merge_updates_existing_context_in_order():
    base_tool = ToolDesc(name="read")
    extra_tool = CustomToolDesc("product", {"namespace": "workspace"}, name="read")
    context = AgentContext(persist=PersistContext(
        "original", ["first"], [base_tool], {"local": ("keep", "body"), "shared": ("old", "body")},
    ))
    persist = context.persist
    source = PersistContext(
        instructions=[Path("guide.md"), "last"], tools=[extra_tool],
        skills={"shared": ("new", Path("skills/shared")), "other": ("cue", "body")},
    )
    persist.merge(source)
    assert context.persist.system == "original"
    assert context.persist.instructions == ["first", Path("guide.md"), "last"]
    assert [t.toJson() for t in persist.tools] == [base_tool.toJson(), extra_tool.toJson()]
    assert persist.tools[0] is not base_tool and source.tools[0] is not extra_tool
    source.tools[0].custom["namespace"] = "changed"
    assert persist.tools[1].custom["namespace"] == "workspace"
    assert context.persist.skills == {
        "local": ("keep", "body"), "shared": ("new", Path("skills/shared")), "other": ("cue", "body"),
    }
    assert source.instructions == [Path("guide.md"), "last"]
    persist.merge(PersistContext(system=""))
    assert context.persist.system == ""


def test_strict_documents_and_mutable_list_validation():
    context = AgentContext(turns=[Prompt("one")])
    document = context.toJson()
    document["persist"]["instructions"] = [{"path": "a.md", "extra": 1}]
    with pytest.raises(ValueError):
        AgentContext.fromJson(document)
    document["persist"] = {"system": {"meta": "old", "tools": "", "skills": {}}, "project": {}}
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
    document.update(files=[], skills=[])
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
    with pytest.raises(ValueError):
        ToolDesc(strict=1)
    with pytest.raises(ValueError):
        CustomToolDesc("", {})


def test_tool_json_fields_isolate_input_and_export():
    items = [1]
    source = {"items": items}
    desc = CustomToolDesc("product", source, parameters=source)
    custom = CustomToolCall("id", Status.SUCCEEDED, "product", "tool", source, source)
    grep = GrepToolCall("id", Status.SUCCEEDED, "pattern", [source], False)
    items.append(2)

    for record, field in (
        (desc, "parameters"), (desc, "custom"),
        (custom, "request"), (custom, "response"), (grep, "matches"),
    ):
        exported = record.toJson()[field]
        payload = exported[0] if field == "matches" else exported
        payload["items"].append(3)
        expected = {"items": [1]}
        assert record.toJson()[field] == ([expected] if field == "matches" else expected)


def test_edited_tool_json_is_revalidated_before_export():
    desc = ToolDesc(parameters={})
    desc.parameters["default"] = float("nan")
    tool = CustomToolCall("id", Status.SUCCEEDED, "product", "tool", {}, {})
    tool.response["cycle"] = tool.response
    for record in (desc, tool):
        with pytest.raises(ValueError):
            record.toJson()


def test_subagent_document_uses_session_id_and_skill_can_omit_directory():
    delegation = SubagentToolCall("delegate", Status.SUCCEEDED, "worker", "desc", "task")
    document = delegation.toJson()
    assert TurnContext.fromJson(document).session_id is None
    with pytest.raises(ValueError):
        TurnContext.fromJson(document | {"requested_session_id": 42})
    document["task_id"] = document.pop("session_id")
    with pytest.raises(ValueError):
        TurnContext.fromJson(document)

    skill = SkillToolCall("load", Status.FAILED, "lookup", "", error="not available")
    restored = TurnContext.fromJson(skill.toJson())
    assert isinstance(restored, SkillToolCall)
    assert restored.directory is None
    assert restored.status == Status.FAILED
    assert restored.error == skill.error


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
    for invalid in (status.value, False, "pending", "running", "updated"):
        with pytest.raises(ValueError):
            TurnContext.fromJson({**document, "status": invalid})


def test_tool_status_requires_terminal_status_member(tmp_path):
    for invalid in (0, False, "succeeded"):
        with pytest.raises(TypeError):
            ReadToolCall("read", invalid, "a", "", False)
    for invalid in (
        Status.PENDING, Status.RUNNING, Status.UPDATED, Status.FAILED_CLEANUP,
        Status.FAILED_EARLY_EXIT, Status.FAILED_USAGE, Status.CANCELLED_INTERRUPT,
        Status.UNSUPPORTED_IMAGE, Status.UNSUPPORTED_PDF,
    ):
        with pytest.raises(ValueError):
            ReadToolCall("read", invalid, "a", "", False)

    context = AgentContext(turns=[ReadToolCall("read", Status.FAILED, "a", "", False)])
    document = context.toJson()
    document["turns"][0]["status"] = "failed_cleanup"
    Json.writeFile(tmp_path / f"{context.id}.json", document)
    with pytest.raises(ValueError, match="tool status must be terminal"):
        AgentContext.load(context.id, tmp_path)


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


def test_context_adopts_records_but_owns_its_history_list():
    answer = Answer("original")
    supplied = [answer]
    context = AgentContext(turns=supplied)
    supplied.clear()
    assert context.turns[0] is answer
    branch = context.fork()
    branch.turns[0].content = "edited"
    assert answer.content == "original"


def test_context_fork_creates_isolated_branch_and_saves_independently(tmp_path):
    attachment = tmp_path / "input.md"
    attachment.touch()
    context = AgentContext(
        persist=PersistContext(
            system="meta", instructions=["project", Path("AGENTS.md")],
            tools=[CustomToolDesc("native", {"extra": {"items": [1]}}, parameters={"type": "object"})],
            skills={"skill": ("cue", Path("~/skill"))},
        ),
        turns=[
            Prompt.fromInput(["work", attachment, {"skill"}]),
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

    forked.persist.system = "changed"
    forked.persist.skills["skill"] = ("other", Path("~/other"))
    forked.persist.skills["extra"] = ("new", Path("~/new"))
    forked.persist.instructions.extend(["branch note", Path("EXTRA.md")])
    forked.persist.tools[0].custom["extra"]["items"].append(2)
    forked.persist.tools[0].parameters["type"] = "array"
    forked.turns[0].content.append("extra")
    forked.turns[0].content[2].add("extra")
    forked.turns[1].matches[0]["line"] = 99
    forked.turns[2].request["nested"].append(2)
    forked.turns.append(Answer("branch"))

    assert context.persist.system == "meta"
    assert context.persist.skills == {"skill": ("cue", Path("~/skill"))}
    assert context.persist.instructions == ["project", Path("AGENTS.md")]
    assert context.persist.tools[0].custom == {"extra": {"items": [1]}}
    assert context.persist.tools[0].parameters == {"type": "object"}
    assert len(context.turns) == 4
    assert context.turns[0].content == ["work", File(attachment), {"skill"}]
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
        persist=PersistContext(system="meta", instructions=["note", Path("AGENTS.md")]),
        turns=[Prompt("hello")],
    )
    shallow = copy.copy(context)
    deep = copy.deepcopy(context)

    for cloned in (shallow, deep):
        assert cloned.id != context.id
        assert cloned.revision == 0
        assert cloned.lock is not context.lock
        cloned.persist.instructions.append("branch")
        cloned.turns.append(Answer("reply"))

    assert context.persist.instructions == ["note", Path("AGENTS.md")]
    assert len(context.turns) == 1

    pair = copy.deepcopy([context, context])
    assert pair[0] is pair[1]
    assert pair[0].id != context.id

    with context.lock:
        with pytest.raises(RuntimeError):
            copy.copy(context)
        with pytest.raises(RuntimeError):
            copy.deepcopy(context)
