"""Static configuration blueprint serialization and global defaults integration."""
import json
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from agentrig import AgentConfigBuilder, EnvConfigBuilder, ApiFormat, ModelSpec, ProviderSpec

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
    spec = _sample_provider()
    return {
        spec.name: {
            "api_format": spec.api_format.value,
            "gateway": spec.gateway,
            "api_key": spec.api_key,
            "models": [model.toJson() for model in spec.models],
        }
    }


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
        .provider.providers([_sample_provider()])
        .model(_sample_model())
    )

    assert builder.save(blueprint) is None
    assert blueprint.is_file()
    assert stat.S_IMODE(blueprint.stat().st_mode) == 0o600
    assert not (tmp_path / "home-root" / ".agents" / "agentrig").exists()
    assert not (custom_home / "config.json").exists()

    document = json.loads(blueprint.read_text(encoding="utf-8"))
    assert set(document) == {"env", "harness", "provider_config", "model"}
    assert document["env"] == {
        "workspace": str(workspace),
        "paths": [["materials", False], [str(tmp_path / "out"), True]],
        "env_vals": {"FOO": "bar", "EMPTY": ""},
        "mode": "sandbox",
    }

    loaded = AgentConfigBuilder.load(blueprint)
    assert loaded is not builder
    assert loaded.env.workspace() == workspace
    assert loaded.env.paths() == ((Path("materials"), False), (tmp_path / "out", True))
    assert loaded.env.env_vals() == {"FOO": "bar", "EMPTY": ""}
    assert loaded.env.mode() == "sandbox"
    assert loaded.harness.name() == "opencode"
    assert loaded.harness.options() == {"agent": "build", "nested": [1, True, None]}
    assert loaded.provider.providers() == {"vendor": _sample_provider()}
    assert loaded.model() == _sample_model()

    loaded.env.workspace(None).env.mode("host").harness.name("native").model(None)
    assert loaded.save(blueprint) is None
    reloaded = AgentConfigBuilder.load(blueprint)
    assert reloaded.env.workspace() is None
    assert reloaded.env.mode() == "host"
    assert reloaded.harness.name() == "native"
    assert reloaded.harness.options() == {}
    assert reloaded.model() is None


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
        with pytest.raises(ValueError, match="regular file"):
            AgentConfigBuilder().save(link)
        with pytest.raises(ValueError, match="regular file"):
            AgentConfigBuilder.load(link)

    with pytest.raises(FileNotFoundError):
        AgentConfigBuilder.load(tmp_path / "missing.json")

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text('{"env": {}, "env": {}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text('{"env": {"home": "h", "workspace": null, "paths": [], "env_vals": {}, "mode": "host"}, "harness": {"name": "native", "options": {"x": NaN}}, "provider_config": {}, "model": null}', encoding="utf-8")
    with pytest.raises(ValueError, match="constant"):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text(json.dumps({"provider_config": {}, "default_harness": "native"}), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid configuration fields"):
        AgentConfigBuilder.load(corrupt)

    corrupt.write_text(json.dumps({
        "env": {"workspace": None, "paths": [["a", "yes"]], "env_vals": {}, "mode": "host"},
        "harness": {"name": "native", "options": {}},
        "provider_config": {},
        "model": None,
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="paths"):
        AgentConfigBuilder.load(corrupt)

    legacy = json.loads(corrupt.read_text(encoding="utf-8"))
    legacy["env"]["paths"] = []
    legacy["env"]["home"] = "old"
    corrupt.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(ValueError, match="Configuration env"):
        AgentConfigBuilder.load(corrupt)


def test_default_and_get_provider_list_read_global_config(tmp_path, monkeypatch):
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
        "default_options": {"agent": "build"},
    }), encoding="utf-8")

    loaded = AgentConfigBuilder.default()
    assert loaded.env.workspace() is None
    assert loaded.env.mode() == "host"
    assert loaded.harness.name() == "opencode"
    assert loaded.harness.options() == {"agent": "build"}
    assert loaded.model() == _sample_model()
    assert loaded.provider.providers() == {"vendor": _sample_provider()}
    assert AgentConfigBuilder.getProviderList() == [_sample_provider()]

    blueprint = tmp_path / "saved-copy.json"
    loaded.env.workspace(tmp_path / "ws").harness.name("native").save(blueprint)
    assert json.loads(config_file.read_text(encoding="utf-8"))["default_harness"] == "opencode"
    restored = AgentConfigBuilder.load(blueprint)
    assert restored.env.workspace() == tmp_path / "ws"
    assert restored.harness.name() == "native"

    config_file.write_text(json.dumps({"provider_config": {}, "revision": 0}), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid configuration fields"):
        AgentConfigBuilder.default()
    with pytest.raises(ValueError, match="Invalid configuration fields"):
        AgentConfigBuilder.getProviderList()


def test_failed_atomic_replace_preserves_blueprint(tmp_path, monkeypatch):
    import agentrig.utils.configbuilder as module

    target = tmp_path / "blueprint.json"
    builder = AgentConfigBuilder().harness.options({"version": 1})
    builder.save(target)
    previous = target.read_bytes()

    def fail(source, destination):
        assert source != str(destination)
        assert target.read_bytes() == previous
        raise OSError("replace failed")

    monkeypatch.setattr(module.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        builder.harness.options({"version": 2}).save(target)
    assert target.read_bytes() == previous
    assert list(tmp_path.glob(".agentrig-*")) == []


def test_config_script_reads_root_with_shared_default_parser(tmp_path):
    root = tmp_path / "config"
    root.mkdir()
    config = root / "config.json"
    config.write_text(json.dumps({"provider_config": {}, "default_harness": "opencode"}), encoding="utf-8")
    script = Path(__file__).parents[2] / "scripts" / "config.py"
    result = subprocess.run([sys.executable, str(script), "--root", str(root), "--show"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert '"default_harness": "opencode"' in result.stdout
    config.write_text(json.dumps({"provider_config": {}, "unknown": 1}), encoding="utf-8")
    result = subprocess.run([sys.executable, str(script), "--root", str(root), "--show"],
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Invalid configuration fields" in result.stdout
