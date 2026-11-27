"""Focused unit coverage for finalized upstream value and publication contracts."""
import json
from pathlib import Path

import pytest

from agentrig import (AgentResultStatus, GlobToolCall, ModelSpec, Prompt,
                          SubagentToolCall, TurnContext, WebFetchToolCall, WriteToolCall)
from agentrig.utils.config import AgentConfigConflict, EnvConfig
from agentrig.utils.configbuilder import AgentConfigBuilder

pytestmark = pytest.mark.unit


def test_runtime_environment_is_independent(monkeypatch):
    monkeypatch.setenv("AGENT_TEST_HOST", "host")
    host = EnvConfig(env_vals={"AGENT_TEST_HOST": "initial"})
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
    sandbox = EnvConfig(mode="sandbox")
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


def test_global_defaults_publication_and_overrides(tmp_path):
    model = ModelSpec("provider", "openai-compatible", "model")
    builder = AgentConfigBuilder.createFrom(tmp_path, {"provider_config": {}, "default_harness": "opencode", "default_model": model.toJson(), "default_options": {"nested": [1]}})
    loaded = AgentConfigBuilder.loadFrom(tmp_path)
    assert (loaded.harness.name(), loaded.model(), loaded.harness.options()) == ("opencode", model, {"nested": [1]})
    loaded.harness.name("native").model(None)
    published = loaded.saveTo(expectedRevision=builder.revision)
    assert published.revision == 1 and loaded.revision == 0
    with pytest.raises(AgentConfigConflict):
        loaded.saveTo(expectedRevision=0)
    updated = AgentConfigBuilder.updateFrom(tmp_path, {"default_options": None}, expectedRevision=1)
    assert updated.harness.options() == {}
    document = json.loads((tmp_path / "config.json").read_text())
    assert document["revision"] == 2 and document["default_options"] is None
    with pytest.raises(ValueError):
        AgentConfigBuilder.updateFrom(tmp_path, {"default_model": {"name": "bad"}}, expectedRevision=2)
