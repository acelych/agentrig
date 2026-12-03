"""Unit tests for the caller-owned context model."""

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
    with pytest.raises(ValueError, match="duplicate"):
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
