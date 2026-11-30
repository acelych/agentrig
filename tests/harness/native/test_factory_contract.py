"""Unit checks for Native factory configuration and protocol validation."""

import pytest

from agentrig.harness.native import NativeHarnessFactory
from agentrig.harness.native.model import NativeProtocol, NativeProtocolError
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder


pytestmark = pytest.mark.unit


def test_factory_accepts_selected_provider_and_returns_independent_options():
    builder = AgentConfigBuilder()
    builder.provider.providers({"example": ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")})
    builder.model(ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model"))
    NativeHarnessFactory.validate(builder)
    first = NativeHarnessFactory.getHarnessOptions()
    first["allowedTools"].clear()
    assert NativeHarnessFactory.getHarnessOptions() == {"allowedTools": ["run_command"]}
    assert NativeHarnessFactory.getProvidedModelList() == ()


def test_factory_reports_fields_without_provider_values():
    builder = AgentConfigBuilder()
    builder.provider.providers({"example": ProviderSpec("example", ApiFormat.OPENAI, "https://example.org/v1", "private-secret")})
    builder.model(ModelSpec("example", ApiFormat.OPENAI, "model"))
    with pytest.raises(ValueError) as error:
        NativeHarnessFactory.validate(builder)
    assert "provider.api_format" in str(error.value)
    assert "model.api_format" in str(error.value)
    assert "private-secret" not in str(error.value)
    assert "example.org" not in str(error.value)


def test_factory_default_sets_exact_options_without_inventing_provider_or_model():
    builder = AgentConfigBuilder()
    builder.harness.options({"allowedTools": ["run_command"], "requestTimeout": 1})

    assert NativeHarnessFactory.default(builder) is None
    assert builder.harness.options() == {"requestTimeout": 60, "allowedTools": []}
    assert builder.provider.providers() == {}
    assert builder.model() is None
    with pytest.raises(ValueError):
        NativeHarnessFactory.validate(builder)


def test_factory_default_preserves_explicit_provider_and_model():
    builder = AgentConfigBuilder()
    builder.harness.name("opencode")
    provider = ProviderSpec("example", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "secret")
    model = ModelSpec("example", ApiFormat.OPENAI_COMPATIBLE, "model")
    builder.provider.providers([provider])
    builder.model(model)
    NativeHarnessFactory.default(builder)
    assert builder.harness.name() == "native"
    assert builder.provider.providers() == {"example": provider}
    assert builder.model() == model


def test_stop_cannot_contain_tool_calls():
    body = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "run_command", "arguments": "{}"}}]}}]}
    with pytest.raises(NativeProtocolError, match="unresolved tool calls"):
        NativeProtocol.parseCompletion(body)


def test_unsupported_assistant_payload_fails_closed():
    body = {"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "answer", "refusal": "refused"}}]}
    with pytest.raises(NativeProtocolError, match="Unsupported assistant field"):
        NativeProtocol.parseCompletion(body)
