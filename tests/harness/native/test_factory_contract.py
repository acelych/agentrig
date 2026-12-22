"""Unit checks for Native factory configuration and protocol validation."""

import sys
from pathlib import Path

import pytest

from agentrig.harness.native import NativeHarnessFactory, NativeSerializer
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder


pytestmark = pytest.mark.unit


def test_factory_accepts_selected_provider_and_abstract_flags():
    builder = AgentConfigBuilder()
    builder.provider.provider(ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret"))
    builder.provider.model(ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model"))
    NativeHarnessFactory.canCfgBuilderWorks(builder)
    assert NativeHarnessFactory.getProvidedModelList() == ()

    for field_name in ("auto_compact", "allow_web", "allow_subagents"):
        rejected = AgentConfigBuilder()
        rejected.provider.provider(ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret"))
        rejected.provider.model(ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model"))
        getattr(rejected.harness, field_name)(True)
        with pytest.raises(ValueError, match=f"harness.{field_name}"):
            NativeHarnessFactory.canCfgBuilderWorks(rejected)

    conflict = AgentConfigBuilder()
    conflict.provider.provider(ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret"))
    conflict.provider.model(ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model"))
    conflict.harness.options({"allowedTools": []}).harness.allow_commands(True)
    with pytest.raises(ValueError, match="harness.allow_commands"):
        NativeHarnessFactory.canCfgBuilderWorks(conflict)

    conflict_false = AgentConfigBuilder()
    conflict_false.provider.provider(ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret"))
    conflict_false.provider.model(ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model"))
    conflict_false.harness.options({"allowedTools": ["run_command"]}).harness.allow_commands(False)
    with pytest.raises(ValueError, match="harness.allow_commands"):
        NativeHarnessFactory.canCfgBuilderWorks(conflict_false)


def test_factory_reports_fields_without_provider_values():
    builder = AgentConfigBuilder()
    builder.provider.provider(ProviderSpec("example", ApiFormat.OPENAI, "https://example.org/v1", "private-secret"))
    builder.provider.model(ModelSpec("example", ApiFormat.OPENAI, "model"))
    with pytest.raises(ValueError) as error:
        NativeHarnessFactory.canCfgBuilderWorks(builder)
    assert "provider.api_format" in str(error.value)
    assert "model.api_format" in str(error.value)
    assert "private-secret" not in str(error.value)
    assert "example.org" not in str(error.value)


def test_factory_default_sets_exact_options_without_inventing_provider_or_model():
    builder = AgentConfigBuilder()
    builder.harness.options({"allowedTools": ["run_command"], "requestTimeout": 1})

    NativeHarnessFactory.setCfgBuilderOptions(builder, default=True)
    assert builder.harness.options() == {"requestTimeout": 60, "allowedTools": []}
    assert builder.provider.provider() is None
    assert builder.provider.model() is None
    with pytest.raises(ValueError, match="provider_config"):
        NativeHarnessFactory.canCfgBuilderWorks(builder)


def test_factory_default_preserves_explicit_provider_and_model():
    builder = AgentConfigBuilder()
    builder.harness.name("opencode")
    provider = ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    model = ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model")
    builder.provider.provider(provider)
    builder.provider.model(model)
    builder.harness.default(NativeHarnessFactory)
    assert builder.harness.name() == "native"
    assert builder.provider.provider() is provider
    assert builder.provider.model() == model


def test_native_declares_only_existing_read_only_paths(tmp_path):
    factory = NativeHarnessFactory
    required = factory.getRequiredPaths({}, tmp_path)
    assert set(factory.getPosixRuntimePaths(Path(sys.executable))) <= {path for path, _ in required}
    assert all(path.exists() and writable is False for path, writable in required)
    assert any(path.name == "transport.py" for path, _ in required)
    assert len(required) == len(set(required))
    assert factory.getOwnedPaths({}, tmp_path) == ()


def test_stop_cannot_contain_tool_calls():
    body = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "run_command", "arguments": "{}"}}]}}]}
    with pytest.raises(ValueError):
        NativeSerializer.parseCompletion(body)


def test_refusal_reports_model_refusal():
    body = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "answer", "refusal": "refused"}}]}
    with pytest.raises(ValueError, match="Model refused response: refused"):
        NativeSerializer.parseCompletion(body)

    blank_refusal = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "answer", "refusal": ""}}]}
    assert NativeSerializer.parseCompletion(blank_refusal)["content"] == "answer"


def test_legacy_function_call_fails_with_field_name():
    body = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "answer",
        "function_call": {"name": "legacy", "arguments": "{}"}}}]}
    with pytest.raises(ValueError, match="Unsupported assistant field: function_call"):
        NativeSerializer.parseCompletion(body)


def test_reasoning_alias_and_extra_metadata_fields_are_accepted():
    body = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant",
        "content": "answer",
        "reasoning": "step by step",
        "refusal": None,
        "annotations": [{"type": "url_citation", "url": "https://example.org"}],
        "provider_specific_fields": {"vendor": "yellow"},
        "reasoning_details": [{"type": "reasoning.text"}],
    }}]}
    parsed = NativeSerializer.parseCompletion(body)
    assert parsed == {"content": "answer", "tool_calls": (), "reasoning": "step by step"}

    both = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "answer",
        "reasoning_content": "primary", "reasoning": "alias"}}]}
    assert NativeSerializer.parseCompletion(both)["reasoning"] == "primary"

    tool_body = {"choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None,
        "reasoning": "plan tool",
        "tool_calls": [{
            "index": 0,
            "id": "call-1",
            "type": "function",
            "extra_content": {"thought_signature": "sig"},
            "function": {"name": "run_command", "arguments": "{\"argv\": [\"pwd\"]}", "extra": True},
        }],
    }}]}
    parsed_tool = NativeSerializer.parseCompletion(tool_body)
    assert parsed_tool["reasoning"] == "plan tool"
    assert parsed_tool["tool_calls"] == ({"id": "call-1", "name": "run_command", "arguments": "{\"argv\": [\"pwd\"]}"},)


@pytest.mark.parametrize("message", [
    {"role": "assistant", "content": "answer", "reasoning": 123},
    {"role": "assistant", "content": "answer", "refusal": ["nope"]},
])
def test_non_string_reasoning_or_refusal_is_rejected(message):
    body = {"choices": [{"finish_reason": "stop", "message": message}]}
    with pytest.raises(ValueError):
        NativeSerializer.parseCompletion(body)
