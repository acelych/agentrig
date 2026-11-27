"""Unit tests for OpenCode's construction boundary."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentrig.harness.entry import OpenCodeHarnessFactory
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder

pytestmark = pytest.mark.unit


def test_options_are_independent():
    first = OpenCodeHarnessFactory.getHarnessOptions()
    first["extra"] = True
    assert OpenCodeHarnessFactory.getHarnessOptions() == {"permissions": {"bash": "allow"}}


def test_unknown_option_fails_without_disclosing_values(monkeypatch):
    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"unknown": "secret-value"})
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError) as error:
        OpenCodeHarnessFactory.validate(builder)
    assert "harness.options" in str(error.value)
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("permissions", ["ask", {"bash": "ask"}, {"bash": {"*": "ask"}}, {"bash": {"safe": {"nested": "ask"}}}])
def test_interactive_permissions_are_rejected(monkeypatch, permissions):
    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"permissions": permissions})
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="harness.options.permissions"):
        OpenCodeHarnessFactory.validate(builder)


def test_selected_unknown_effect_fails_closed(monkeypatch):
    model = ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "model", ("custom",), "custom")
    builder = AgentConfigBuilder().harness.name("opencode").model(model)
    builder.provider.providers({"vendor": ProviderSpec(ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")})
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="model.effect"):
        OpenCodeHarnessFactory.validate(builder)


def test_native_catalog_effect_is_forwarded_without_provider_overlay(monkeypatch):
    model = ModelSpec("native", ApiFormat.OPENAI, "model", ("custom",), "custom")
    builder = AgentConfigBuilder().harness.name("opencode").model(model)
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "_executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="1.19.4", stderr="",
        ),
    )

    OpenCodeHarnessFactory.validate(builder)
