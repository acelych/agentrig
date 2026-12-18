"""Static configuration blueprint serialization and global defaults integration."""
import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import subprocess
import sys
from threading import Event, local

import pytest

from agentrig import AgentConfigBuilder, EnvConfigBuilder, ApiFormat, Json, ModelSpec, ProviderSpec

pytestmark = pytest.mark.integration


def _sample_model():
    return ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m", ("low", "high"), "high", 128000, 4096)


def _sample_provider():
    return ProviderSpec(
        "vendor",
        ApiFormat.OPENAI_COMPATIBLE,
        "https://example.test/v1",
        "secret-key",
        (ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m", ("low", "high"), None, 128000, 4096),),
    )


def _global_provider_document():
    return [_sample_provider().toJson()]


def test_save_and_load_roundtrip_all_static_fields(tmp_path, monkeypatch):
    custom_home = tmp_path / "custom-home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", custom_home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", custom_home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", custom_home / "cache")
    workspace = tmp_path / "workspace"
    blueprint = tmp_path / "nested" / "agent-blueprint.json"
    builder = (
        AgentConfigBuilder()
        .env.workspace(workspace)
        .env.paths(((Path("materials"), False), (tmp_path / "out", True)))
        .env.env_vals({"FOO": "bar", "EMPTY": ""})
        .env.mode("sandbox")
        .harness.name("opencode")
        .harness.options({"agent": "build", "nested": [1, True, None]})
        .provider.provider(_sample_provider())
        .provider.model(_sample_model())
    )

    assert builder.save(blueprint) is None
    assert blueprint.is_file()
    assert stat.S_IMODE(blueprint.stat().st_mode) == 0o600
    assert not (tmp_path / "home-root" / ".agents" / "agentrig").exists()
    assert not (custom_home / "config.json").exists()

    document = Json.readFile(blueprint)
    assert set(document) == {"env", "harness", "provider_config", "model"}
    assert document["env"] == {
        "workspace": str(workspace),
        "paths": [["materials", False], [str(tmp_path / "out"), True]],
        "env_vals": {"FOO": "bar", "EMPTY": ""},
        "mode": "sandbox",
    }
    assert document["provider_config"] == _sample_provider().toJson()

    loaded = AgentConfigBuilder.load(blueprint)
    assert loaded is not builder
    assert loaded.env.workspace() == workspace
    assert loaded.env.paths() == ((Path("materials"), False), (tmp_path / "out", True))
    assert loaded.env.env_vals() == {"FOO": "bar", "EMPTY": ""}
    assert loaded.env.mode() == "sandbox"
    assert loaded.harness.name() == "opencode"
    assert loaded.harness.options() == {"npmOffline": True, "agent": "build", "nested": [1, True, None]}
    assert loaded.provider.provider() == _sample_provider()
    assert loaded.provider.model() == _sample_model()

    loaded.env.workspace(None).env.mode("host").harness.name("native").provider.provider(None).provider.model(None)
    assert loaded.save(blueprint) is None
    reloaded = AgentConfigBuilder.load(blueprint)
    assert reloaded.env.workspace() is None
    assert reloaded.env.mode() == "host"
    assert reloaded.harness.name() == "native"
    assert reloaded.harness.options() == {}
    assert reloaded.provider.model() is None
    assert Json.readFile(blueprint)["provider_config"] is None


def test_save_and_load_reject_invalid_targets_and_documents(tmp_path):
    for invalid in (None, 123):
        with pytest.raises(TypeError):
            AgentConfigBuilder().save(invalid)
        with pytest.raises(TypeError):
            AgentConfigBuilder.load(invalid)
    for invalid in ("", "   ", tmp_path, Path("")):
        with pytest.raises(ValueError):
            AgentConfigBuilder().save(invalid)
        with pytest.raises(ValueError):
            AgentConfigBuilder.load(invalid)

    target = tmp_path / "real.json"
    AgentConfigBuilder().save(target)
    symlink = tmp_path / "link.json"
    symlink.symlink_to(target)
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "missing.json")
    for link in (symlink, dangling):
        with pytest.raises(ValueError):
            AgentConfigBuilder().save(link)
        with pytest.raises(ValueError):
            AgentConfigBuilder.load(link)

    with pytest.raises(FileNotFoundError):
        AgentConfigBuilder.load(tmp_path / "missing.json")

    fifo = tmp_path / "config.fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(fifo)

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text('{"env": {}, "env": {}}', encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text('{"env": {"home": "h", "workspace": null, "paths": [], "env_vals": {}, "mode": "host"}, "harness": {"name": "native", "options": {"x": NaN}}, "provider_config": [], "model": null}', encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text(json.dumps({"provider_config": {}, "default_harness": "native"}), encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text(json.dumps({
        "env": {"workspace": None, "paths": [["a", "yes"]], "env_vals": {}, "mode": "host"},
        "harness": {"name": "native", "options": {}},
        "provider_config": [],
        "model": None,
    }), encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(corrupt)

    legacy = Json.readFile(corrupt)
    legacy["env"]["paths"] = []
    legacy["env"]["home"] = "old"
    corrupt.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(corrupt)


def test_independent_blueprint_compatibility_with_legacy_provider_arrays(tmp_path):
    target = tmp_path / "blueprint.json"
    AgentConfigBuilder().save(target)
    document = Json.readFile(target)
    vendor = _sample_provider()
    other = ProviderSpec("other", vendor.api_format, vendor.gateway, "other-key")
    for entries, expected in (([], None), ([vendor.toJson()], vendor)):
        document["provider_config"] = entries
        Json.writeFile(target, document)
        assert AgentConfigBuilder.load(target).provider.provider() == expected
    document["provider_config"] = [vendor.toJson(), other.toJson()]
    Json.writeFile(target, document)
    with pytest.raises(ValueError, match="select one provider"):
        AgentConfigBuilder.load(target)


def test_global_library_merge_replace_and_rebinding_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    path = tmp_path / "config.json"
    vendor = _sample_provider()
    other = ProviderSpec("other", vendor.api_format, vendor.gateway, "other-key")
    other_model = ModelSpec(other.name, other.api_format, "other-model")
    builder = AgentConfigBuilder().provider.provider(vendor).provider.model(_sample_model())
    builder.writeHomeConfig(providers=[vendor, other])

    loaded = AgentConfigBuilder.default()
    assert loaded.provider.provider() == vendor
    before = path.read_bytes()
    assert AgentConfigBuilder.getProviderList() == [vendor, other]
    assert path.read_bytes() == before
    clone = AgentConfigBuilder(loaded).provider.provider(other).provider.model(other_model)
    assert loaded.provider.provider() == vendor
    clone.writeHomeConfig()
    assert AgentConfigBuilder.getProviderList() == [vendor, other]
    assert AgentConfigBuilder.default().provider.provider() == other

    before = path.read_bytes()
    for invalid in ([vendor], [other, other], [other, object()]):
        with pytest.raises(ValueError):
            clone.writeHomeConfig(providers=invalid)
        assert path.read_bytes() == before
    clone.provider.provider(None)
    with pytest.raises(ValueError, match="Native model provider conflicts"):
        clone.writeHomeConfig()
    assert path.read_bytes() == before

    clone.provider.provider(other).writeHomeConfig(providers=[other])
    assert AgentConfigBuilder.getProviderList() == [other]
    clone.provider.provider(None).provider.model(None).writeHomeConfig()
    assert AgentConfigBuilder.getProviderList() == [other]
    clone.writeHomeConfig(providers=[])
    assert AgentConfigBuilder.getProviderList() == []

    document = Json.readFile(path)
    document["provider_config"] = [vendor.toJson(), vendor.toJson()]
    Json.writeFile(path, document)
    for read in (AgentConfigBuilder.getProviderList, AgentConfigBuilder.readHomeConfig):
        with pytest.raises(ValueError, match="Duplicate provider name"):
            read()


def test_concurrent_global_merges_preserve_both_providers(tmp_path, monkeypatch):
    import agentrig.utils.configbuilder as module

    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    first = _sample_provider()
    second = ProviderSpec("other", first.api_format, first.gateway, "other-key")
    first_read, second_at_lock = Event(), Event()
    thread_state = local()
    original_lock = module.flock
    original_read = AgentConfigBuilder.getProviderList

    def observe_lock(fd, operation):
        if thread_state.spec is second:
            second_at_lock.set()
        original_lock(fd, operation)

    def pause_first_read(cls):
        try:
            return original_read()
        finally:
            if thread_state.spec is first:
                first_read.set()
                assert second_at_lock.wait(3)

    def update(spec):
        thread_state.spec = spec
        model = ModelSpec(spec.name, spec.api_format, "test-model")
        AgentConfigBuilder().provider.provider(spec).provider.model(model).writeHomeConfig()

    with monkeypatch.context() as patch:
        patch.setattr(module, "flock", observe_lock)
        patch.setattr(AgentConfigBuilder, "getProviderList", classmethod(pause_first_read))
        with ThreadPoolExecutor(max_workers=2) as executor:
            initial = executor.submit(update, first)
            assert first_read.wait(3)
            followup = executor.submit(update, second)
            initial.result(timeout=5)
            followup.result(timeout=5)
    assert AgentConfigBuilder.getProviderList() == [first, second]
    assert AgentConfigBuilder.readHomeConfig().provider.provider() == second


@pytest.mark.parametrize("saved_options", [{}, None])
def test_default_and_get_provider_list_read_global_config(tmp_path, monkeypatch, saved_options, recwarn):
    from agentrig.harness import OpenCodeHarnessFactory

    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    native_config = xdg / "opencode" / "opencode.jsonc"
    native_config.parent.mkdir(parents=True)
    native_config.write_text('{"permission": {"bash": "ask", "question": "allow"}}')
    monkeypatch.setattr(
        OpenCodeHarnessFactory, "getProvidedModelList",
        classmethod(lambda cls: pytest.fail("OpenCode default must not probe without a declared model")),
    )
    home = tmp_path / ".agents" / "agentrig"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    with pytest.raises(FileNotFoundError):
        AgentConfigBuilder.default()
    assert not home.exists()

    home.mkdir(parents=True)
    config_file = home / "config.json"
    config_file.write_text(json.dumps({
        "provider_config": _global_provider_document(),
        "default_harness": "opencode",
        "default_model": _sample_model().toJson(),
        "default_options": saved_options,
    }), encoding="utf-8")

    loaded = AgentConfigBuilder.default()
    assert not recwarn.list
    assert loaded.env.workspace() is None
    assert loaded.env.mode() == "host"
    assert loaded.harness.name() == "opencode"
    assert loaded.harness.options() == {"npmOffline": True, "permissions": {"bash": "allow", "question": "deny"}}
    assert OpenCodeHarnessFactory.canExecuteCommands(loaded)
    assert loaded.provider.model() == _sample_model()
    assert loaded.provider.provider() == _sample_provider()
    assert AgentConfigBuilder.getProviderList() == [_sample_provider()]

    loaded.writeHomeConfig()
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    persisted = Json.readFile(config_file)
    assert persisted["provider_config"] == [_sample_provider().toJson()]
    assert AgentConfigBuilder.readHomeConfig().provider.provider() == _sample_provider()

    blueprint = tmp_path / "saved-copy.json"
    loaded.env.workspace(tmp_path / "ws").harness.name("native").save(blueprint)
    assert Json.readFile(config_file)["default_harness"] == "opencode"
    restored = AgentConfigBuilder.load(blueprint)
    assert restored.env.workspace() == tmp_path / "ws"
    assert restored.harness.name() == "native"

    config_file.write_text(json.dumps({"provider_config": [], "revision": 0}), encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.default()
    with pytest.raises(ValueError):
        AgentConfigBuilder.getProviderList()


def test_config_script_reads_root_with_shared_default_parser(tmp_path, monkeypatch):
    from scripts.config import ConfigManager

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    for name in ("HOME", "HOME_CONTEXTS", "HOME_CACHE"):
        monkeypatch.setattr(EnvConfigBuilder, name, getattr(EnvConfigBuilder, name))
    root = tmp_path / "config"
    root.mkdir()
    config = root / "config.json"
    vendor = _sample_provider()
    other = ProviderSpec("other", vendor.api_format, vendor.gateway, "other-key")
    config.write_text(json.dumps({
        "provider_config": [vendor.toJson(), other.toJson()],
        "default_harness": "opencode",
        "default_model": _sample_model().toJson(),
    }), encoding="utf-8")
    script = Path(__file__).parents[2] / "scripts" / "config.py"
    result = subprocess.run([sys.executable, str(script), "--root", str(root), "--show"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert '"default_harness": "opencode"' in result.stdout

    manager = ConfigManager(root)
    builder, providers, _, error = manager.load()
    assert error is None and builder is not None
    assert providers == {vendor.name: vendor, other.name: other}
    assert manager.apply_patch(builder, providers, {
        "default_options": {"agent": "build"}, "provider_config": {other.name: None},
    }) is not None
    persisted = Json.readFile(config)
    assert persisted["provider_config"] == _global_provider_document()
    assert persisted["default_model"] == _sample_model().toJson()

    config.write_text(json.dumps({"provider_config": [], "unknown": 1}), encoding="utf-8")
    result = subprocess.run([sys.executable, str(script), "--root", str(root), "--show"],
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Invalid configuration fields" in result.stdout
