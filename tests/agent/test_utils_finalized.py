"""Focused unit coverage for finalized upstream value and publication contracts."""
import json
from pathlib import Path

import pytest

from agentrig import (AgentResultStatus, GlobToolCall, ModelSpec, Prompt,
                          SubagentToolCall, TurnContext, WebFetchToolCall, WriteToolCall)
from agentrig.utils.config import EnvConfig
from agentrig.utils.configbuilder import AgentConfigBuilder

pytestmark = pytest.mark.unit


def test_runtime_environment_is_independent(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TEST_HOST", "host")
    directories = dict(home=tmp_path, home_contexts=tmp_path / "contexts", home_cache=tmp_path / "cache")
    host = EnvConfig(env_vals={"AGENT_TEST_HOST": "initial"}, **directories)
    snapshot = host.runtime_env_vals()
    host.setEnv("AGENT_TEST_HOST", "changed")
    host.updateEnv({"OTHER": "value"})
    host.unsetEnv("OTHER")
    assert snapshot["AGENT_TEST_HOST"] == "initial"
    assert host.env_vals["AGENT_TEST_HOST"] == "initial"
    assert host.runtime_env_vals()["AGENT_TEST_HOST"] == "changed"
    assert "OTHER" not in host.runtime_env_vals()
    with pytest.raises(TypeError):
        snapshot["x"] = "y"
    sandbox = EnvConfig(mode="sandbox", **directories)
    assert "AGENT_TEST_HOST" not in sandbox.runtime_env_vals()
    assert AgentResultStatus.SUCCEEDED.value == "succeeded"


def test_prompt_and_tools_roundtrip():
    prompt = Prompt.fromInput(("work", ["input"], ["skill"]))
    turns = [prompt, WriteToolCall("1", "succeeded", "a", "body", True),
             GlobToolCall("2", "succeeded", "*.py", matches=["a.py"]),
             WebFetchToolCall("3", "succeeded", "https://example.test", content="body"),
             SubagentToolCall("4", "succeeded", "worker", "desc", "task")]
    for turn in turns:
        assert TurnContext.fromJson(turn.toJson()).toJson() == turn.toJson()
    assert turns[2].matches == (Path("a.py"),)
    with pytest.raises(ValueError):
        Prompt.fromInput(("work", [], [""]))


def test_blueprint_serialization_and_overrides(tmp_path):
    model = ModelSpec("provider", "openai-compatible", "model")
    blueprint = tmp_path / "agent.json"
    builder = AgentConfigBuilder().harness.name("opencode").model(model).harness.options({"nested": [1]})
    assert builder.save(blueprint) is None
    loaded = AgentConfigBuilder.load(blueprint)
    assert (loaded.harness.name(), loaded.model(), loaded.harness.options()) == ("opencode", model, {"nested": [1]})
    loaded.harness.name("native").model(None)
    assert loaded.save(blueprint) is None
    reloaded = AgentConfigBuilder.load(blueprint)
    assert reloaded.harness.name() == "native" and reloaded.model() is None and reloaded.harness.options() == {}
    document = json.loads(blueprint.read_text(encoding="utf-8"))
    assert set(document) == {"env", "harness", "provider_config", "model"}
    assert document["harness"] == {"name": "native", "options": {}}
