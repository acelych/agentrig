"""OpenCode construction-boundary tests."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentrig.harness.entry import OpenCodeHarnessFactory
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder

@pytest.mark.integration
def test_default_overwrites_previous_provider_and_model(monkeypatch, tmp_path):
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps({"model": "other/local", "agent": "reviewer"}), encoding="utf-8")
    provider = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")
    previous = ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "previous")
    local = ModelSpec("other", ApiFormat.OPENAI, "local")
    builder = AgentConfigBuilder().env.env_vals({"RUNTIME_ONLY": "yes"})
    builder.provider.provider(provider).provider.model(previous)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OPENCODE_CONFIG", str(path))
    monkeypatch.setattr(OpenCodeHarnessFactory, "getProvidedModelList", classmethod(lambda cls: (local,)))

    builder.harness.default(OpenCodeHarnessFactory)
    assert builder.harness.name() == "opencode"
    assert builder.harness.options() == {"npmOffline": True, "permissions": {"*": "allow", "question": "deny"}, "agent": "reviewer"}
    assert builder.provider.provider() is None
    assert builder.provider.model() == local
    assert builder.env.env_vals() == {"RUNTIME_ONLY": "yes"}

    # Caller can chain custom provider and model afterwards via overwrite semantics.
    builder.provider.provider(provider).provider.model(previous)
    assert builder.provider.provider() == provider
    assert builder.provider.model() == previous


@pytest.mark.integration
@pytest.mark.parametrize("explicit", [False, True])
def test_default_merges_global_jsonc_and_explicit_config(monkeypatch, tmp_path, explicit):
    directory = tmp_path / "opencode"
    directory.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    (directory / "config.json").write_text(
        json.dumps({"model": "vendor/local", "permission": "allow", "agent": "base"}), encoding="utf-8",
    )
    (directory / "opencode.json").write_text(
        json.dumps({"permission": {"bash": "allow", "read": "allow", "edit": {"a": "allow", "b": "allow"}},
                    "agent": "intermediate"}), encoding="utf-8",
    )
    (directory / "opencode.jsonc").write_text(r'''
        { // Global overlay
          "agent": "review \"quote\" \\ // /* literal */",
          "permission": { "bash": "ask", "edit": { "a": "ask", "b": "deny", }, /* keep other rules */ },
          "ignored": ["value", // trailing comma in array
          ],
        }
        ''', encoding="utf-8")
    if explicit:
        override = tmp_path / "custom.jsonc"
        override.write_text('{"agent": "explicit", "permission": "deny"}', encoding="utf-8")
        monkeypatch.setenv("OPENCODE_CONFIG", str(override))
    model = ModelSpec("vendor", ApiFormat.OPENAI, "local")
    monkeypatch.setattr(OpenCodeHarnessFactory, "getProvidedModelList", classmethod(lambda cls: (model,)))

    builder = AgentConfigBuilder().harness.default("opencode")

    assert builder.provider.model() == model
    assert builder.harness.options() == {
        "npmOffline": True,
        "agent": "explicit" if explicit else 'review "quote" \\ // /* literal */',
        "permissions": {
            "*": "deny" if explicit else "allow", "bash": "allow", "read": "allow",
            "edit": {"a": "allow", "b": "deny"}, "question": "deny",
        },
    }
    builder.harness.options({"agent": "review"})
    builder.harness.options({"permissions": {"read": "allow"}})
    assert builder.harness.options() == {"agent": "review", "permissions": {"read": "allow"}, "npmOffline": True}


@pytest.mark.integration
@pytest.mark.parametrize("default_agent", [None, "review"])
def test_default_imports_only_selected_agent_permissions(monkeypatch, tmp_path, default_agent):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(path))
    selected = default_agent or "build"
    document = {
        "model": "vendor/local",
        "permission": {"bash": "ask", "*": "ask"},
        "agent": {selected: {"permission": {"bash": "deny", "question": "allow"}},
                  "unused": {"permission": {"read": "deny", "bash": "allow"}}},
    }
    if default_agent:
        document["default_agent"] = default_agent
    path.write_text(json.dumps(document), encoding="utf-8")
    model = ModelSpec("vendor", ApiFormat.OPENAI, "local")
    monkeypatch.setattr(OpenCodeHarnessFactory, "getProvidedModelList", classmethod(lambda cls: (model,)))

    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"npmOffline": False})
    builder.harness.default("opencode")
    assert builder.harness.options()["npmOffline"] is False
    assert builder.harness.options().get("agent", "build") == selected
    assert builder.harness.options()["permissions"] == {"*": "allow", "bash": "deny", "question": "deny"}


@pytest.mark.integration
@pytest.mark.parametrize("content", ['{"permission": "allow",,}', '{"permission": "allow"} /*'])
def test_default_does_not_apply_malformed_jsonc(monkeypatch, tmp_path, content):
    directory = tmp_path / ".config" / "opencode"
    directory.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    (directory / "opencode.jsonc").write_text(content, encoding="utf-8")
    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"npmOffline": False, "agent": "review"})
    previous = ModelSpec("vendor", ApiFormat.OPENAI, "previous")
    builder.provider.model(previous)

    with pytest.raises(ValueError):
        builder.harness.default("opencode")

    assert builder.provider.model() is previous
    assert builder.harness.options() == {"npmOffline": False, "agent": "review"}


@pytest.mark.integration
def test_sandbox_default_uses_host_environment_without_model_probe(monkeypatch, tmp_path):
    host = tmp_path / "host.json"
    host.write_text(json.dumps({"model": "host/model"}), encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OPENCODE_CONFIG", str(host))
    path = tmp_path / "sandbox.json"
    path.write_text(json.dumps({"agent": "sandbox", "model": "vendor/model"}), encoding="utf-8")
    env = {"OPENCODE_CONFIG": str(path), "PATH": "/sandbox/bin"}
    builder = AgentConfigBuilder().env.mode("sandbox").env.env_vals(env)
    provider = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")
    builder.provider.provider(provider).provider.model(ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "previous"))
    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", lambda *args, **kwargs: pytest.fail("sandbox default must not start OpenCode"))
    with pytest.warns(Warning):
        builder.harness.default(OpenCodeHarnessFactory)
    assert builder.provider.model() is None
    assert builder.provider.provider() is None
    assert "agent" not in builder.harness.options()
    assert builder.env.env_vals() == env


@pytest.mark.integration
def test_sandbox_default_reads_host_config_but_runtime_lookup_remains_explicit(monkeypatch, tmp_path):
    host = tmp_path / "host.json"
    host.write_text(json.dumps({"model": "host/model"}), encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OPENCODE_CONFIG", str(host))
    builder = AgentConfigBuilder().env.mode("sandbox")
    with pytest.warns(Warning):
        builder.harness.default(OpenCodeHarnessFactory)
    assert builder.provider.model() is None
    assert builder.harness.name() == "opencode"
    calls = []
    monkeypatch.setattr("shutil.which", lambda name, path: calls.append(path))
    assert OpenCodeHarnessFactory.executable({}) is None
    assert calls == [""]


@pytest.mark.unit
def test_host_validation_uses_host_path(monkeypatch):
    monkeypatch.setenv("PATH", "/host/bin")
    seen = []
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: seen.append(dict(env)) or Path("/host/bin/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="1.19.4", stderr=""),
    )
    OpenCodeHarnessFactory.canCfgBuilderWorks(AgentConfigBuilder().harness.name("opencode"))
    assert seen[0]["PATH"] == "/host/bin"


@pytest.mark.unit
def test_sandbox_validation_defers_version_probe(monkeypatch):
    seen = []
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: seen.append(dict(env)) or Path("/sandbox/bin/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: pytest.fail("sandbox validation must not start OpenCode"),
    )
    builder = AgentConfigBuilder().env.mode("sandbox").env.env_vals({"PATH": "/sandbox/bin"})
    OpenCodeHarnessFactory.canCfgBuilderWorks(builder.harness.name("opencode"))
    assert len(seen) == 1 and seen[0]["PATH"] == "/sandbox/bin"
    builder.harness.options({"npmOffline": "false"})
    with pytest.raises(ValueError):
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.integration
def test_required_paths_use_explicit_path_and_precise_cache(monkeypatch, tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    binary = host / "opencode"
    binary.write_text("binary")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(host))
    with pytest.raises(FileNotFoundError):
        OpenCodeHarnessFactory.getRequiredPaths({}, tmp_path / "cache")
    paths = OpenCodeHarnessFactory.getRequiredPaths({"PATH": str(host)}, tmp_path / "cache")
    assert (binary, False) in paths
    assert all(not writable for _, writable in paths)
    owned, = OpenCodeHarnessFactory.getOwnedPaths({}, tmp_path / "cache")
    assert owned.parent == tmp_path / "cache" / "opencode"
    assert owned.name.startswith("agent-")
    assert OpenCodeHarnessFactory.getOwnedPaths({}, tmp_path / "cache") != (owned,)
    assert not (tmp_path / "cache").exists()


@pytest.mark.integration
def test_required_paths_include_explicit_config_link_target(tmp_path):
    binary = tmp_path / "opencode"
    binary.write_text("binary")
    binary.chmod(0o755)
    target = tmp_path / "actual.json"
    target.write_text("{}")
    link = tmp_path / "config.json"
    link.symlink_to(target)
    paths = OpenCodeHarnessFactory.getRequiredPaths({"PATH": str(tmp_path), "OPENCODE_CONFIG": str(link)}, tmp_path / "cache")
    assert {(link, False), (target, False)} <= set(paths)


@pytest.mark.unit
def test_opencode_abstract_flags_conflict_detection():
    builder = AgentConfigBuilder().harness.name("opencode").env.mode("sandbox")
    builder.harness.options({"permissions": {"bash": "deny"}}).harness.allow_commands(True)
    with pytest.raises(ValueError, match="harness.allow_commands"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)

    web_conflict = AgentConfigBuilder().harness.name("opencode").env.mode("sandbox")
    web_conflict.harness.options({"permissions": {"webfetch": "deny"}}).harness.allow_web(True)
    with pytest.raises(ValueError, match="harness.allow_web"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(web_conflict)

    sub_conflict = AgentConfigBuilder().harness.name("opencode").env.mode("sandbox")
    sub_conflict.harness.options({"permissions": {"task": "allow"}}).harness.allow_subagents(False)
    with pytest.raises(ValueError, match="harness.allow_subagents"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(sub_conflict)


@pytest.mark.unit
def test_unknown_option_fails_without_disclosing_values(monkeypatch):
    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"unknown": "secret-value"})
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError) as error:
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)
    assert "harness.options" in str(error.value)
    assert "secret-value" not in str(error.value)


@pytest.mark.unit
@pytest.mark.parametrize("permissions", ["ask", {"bash": "ask"}, {"bash": {"*": "ask"}}, {"bash": {"safe": {"nested": "ask"}}}])
def test_interactive_permissions_are_rejected(monkeypatch, permissions):
    builder = AgentConfigBuilder().harness.name("opencode").harness.options({"permissions": permissions})
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="harness.options.permissions"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.unit
def test_selected_unknown_effort_fails_closed(monkeypatch):
    model = ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "model", ("custom",), "custom")
    builder = AgentConfigBuilder().harness.name("opencode").provider.model(model)
    builder.provider.provider(ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret"))
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="model.effort"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.unit
def test_max_effort_is_accepted_with_provider_overlay(monkeypatch):
    model = ModelSpec("vendor", ApiFormat.OPENAI, "model", ("high", "max"), "max")
    builder = AgentConfigBuilder().harness.name("opencode").provider.model(model)
    builder.provider.provider(ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret"))
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="1.19.4", stderr=""),
    )
    OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.unit
def test_native_catalog_effort_is_forwarded_without_provider_overlay(monkeypatch):
    model = ModelSpec("native", ApiFormat.OPENAI, "model", ("custom",), "custom")
    builder = AgentConfigBuilder().harness.name("opencode").provider.model(model)
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="1.19.4", stderr="",
        ),
    )

    OpenCodeHarnessFactory.canCfgBuilderWorks(builder)


@pytest.mark.unit
@pytest.mark.parametrize("probe_result,expected", [
    (SimpleNamespace(returncode=0, stdout="1.18.0\n", stderr=""), "incompatible version 1.18.0; requires >= 1.19.4"),
    (SimpleNamespace(returncode=0, stdout="secret-junk\n", stderr=""), "unrecognized output; requires >= 1.19.4"),
    (SimpleNamespace(returncode=2, stdout="", stderr="secret stderr"), "probe exited with code 2"),
])
def test_host_validation_reports_clear_version_reason_without_leaking_output(monkeypatch, probe_result, expected):
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: probe_result,
    )
    with pytest.raises(ValueError) as error:
        OpenCodeHarnessFactory.canCfgBuilderWorks(AgentConfigBuilder().harness.name("opencode"))
    message = str(error.value)
    assert expected in message
    assert "secret" not in message


@pytest.mark.unit
def test_host_validation_reports_version_probe_timeout(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["/opt/opencode", "--version"], timeout=10)

    monkeypatch.setattr("agentrig.harness.entry.opencode.runtime.subprocess.run", raise_timeout)
    with pytest.raises(ValueError, match="probe timed out after 10 seconds"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(AgentConfigBuilder().harness.name("opencode"))


@pytest.mark.unit
def test_opencode_rejects_auto_prune_true(monkeypatch):
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "executable",
        staticmethod(lambda env: Path("/opt/opencode")),
    )
    monkeypatch.setattr(
        "agentrig.harness.entry.opencode.runtime.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="1.19.4", stderr=""),
    )
    builder = AgentConfigBuilder().harness.name("opencode")
    assert builder.harness.auto_prune() is False
    builder.harness.auto_prune(True)
    with pytest.raises(ValueError, match="harness.auto_prune"):
        OpenCodeHarnessFactory.canCfgBuilderWorks(builder)
