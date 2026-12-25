"""Configuration value, publication, and factory discovery tests."""
import io
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from agentrig import Json
from agentrig.utils.config import (
    ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec,
)
from agentrig.utils.configbuilder import AgentConfigBuilder, EnvConfigBuilder, ProviderConfigBuilder
import agentrig.harness as harness

@pytest.fixture
def factory(monkeypatch, tmp_path):
    product_path = tmp_path / "product"
    product_path.touch()
    class TestFactory(harness.HarnessFactory):
        name = "test"

        @classmethod
        def canCfgBuilderWorks(cls, builder):
            assert builder.harness.name() == "test"

        @classmethod
        def setCfgBuilderOptions(cls, cfg_builder, default=False):
            pass

        @classmethod
        def getRequiredPaths(cls, env_vals, home_cache):
            assert home_cache == EnvConfigBuilder.HOME_CACHE
            return ((product_path, False),)

        @classmethod
        def getProvidedModelList(cls):
            return ()

        @classmethod
        def getHarness(cls, config):
            raise NotImplementedError

    monkeypatch.setattr(harness, "TestFactory", TestFactory, raising=False)
    monkeypatch.setattr(harness, "__all__", ["TestFactory"])
    return TestFactory


def model():
    return ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), None, 128, 64)


def provider_document():
    return [{"name": "vendor", "api_format": "openai-compatible",
             "gateway": "https://example.test/v1", "api_key": "secret",
             "models": [model().toJson()]}]


@pytest.mark.unit
def test_model_roundtrip_and_effort_validation():
    selected = model().selectEffort("high")
    assert ModelSpec.fromJson(selected.toJson()) == selected
    assert selected.effort == "high" and model().effort is None
    with pytest.raises(ValueError):
        model().selectEffort("unknown")
    document = selected.toJson()
    del document["effort"]
    with pytest.raises(ValueError):
        ModelSpec.fromJson(document)
    with pytest.raises(ValueError):
        ModelSpec("vendor", "unknown", "m")


@pytest.mark.unit
def test_provider_validation_and_frozen_values():
    spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret", (model(),))
    selected = model()
    provider = ProviderConfig(spec, selected)
    assert provider.spec == spec and provider.model == selected
    assert ProviderSpec.fromJson(spec.toJson()) == spec
    assert AgentConfigBuilder().provider.provider(spec).provider.provider() is spec
    with pytest.raises(ValueError):
        ProviderSpec("", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret")
    with pytest.raises(ValueError):
        ProviderConfig(ProviderSpec("other", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret"), selected)
    with pytest.raises(ValueError):
        AgentConfigBuilder().provider.provider({"other": spec})
    with pytest.raises(ValueError):
        AgentConfigBuilder().provider.provider([spec, spec])
    with pytest.raises(ValueError):
        ProviderSpec("other", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret", (model(),))
    with pytest.raises(ValueError):
        ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://u:p@example.test", "secret")
    with pytest.raises(ValueError):
        ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret", (model(), model()))
    options = {"nested": [1, {"enabled": True}]}
    frozen = HarnessConfig("test", options)
    options["nested"].append(2)
    assert len(frozen.options["nested"]) == 2
    with pytest.raises(TypeError):
        frozen.options["nested"][1]["enabled"] = False


@pytest.mark.unit
def test_harness_name_owns_product_options_and_validates_before_change():
    builder = AgentConfigBuilder().harness.options({"option": [1]})
    builder.harness.name("native")
    assert builder.harness.options() == {"option": [1]}
    for invalid in ("", "other", None):
        with pytest.raises(ValueError):
            builder.harness.name(invalid)
    assert builder.harness.name() == "native"
    assert builder.harness.options() == {"option": [1]}
    builder.harness.name("opencode")
    assert builder.harness.options() == {"npmOffline": True}
    builder.harness.options({"npmOffline": False})
    with pytest.raises(ValueError):
        builder.harness.options({"npmOffline": True, "invalid": object()})
    assert builder.harness.options() == {"npmOffline": False}
    with pytest.raises(ValueError):
        builder.harness.options(None)
    assert builder.harness.options() == {"npmOffline": False}
    frozen = HarnessConfig("opencode", {"nested": [1, {"enabled": True}]})
    builder.harness.options(frozen.options)
    copied_options = builder.harness.options()
    copied_options["nested"].append(2)
    assert builder.harness.options() == {"npmOffline": False, "nested": [1, {"enabled": True}]}
    copied = AgentConfigBuilder(builder)
    assert copied.harness.name() == "opencode"
    assert copied.harness.options() == builder.harness.options()


@pytest.mark.integration
def test_factory_build_and_derivation(factory, tmp_path, monkeypatch):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "cache")
    spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE,
                        "https://example.test/v1", "secret", (model(),))
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox").env.paths((("caller", True),))
    builder.env.env_vals({"A": "one"})
    builder.provider.provider(spec).provider.model(model())
    cfg = builder.build()
    assert cfg.env.paths == ((Path("caller"), True), (tmp_path / "product", False))
    assert cfg.builder.env.paths() == ((Path("caller"), True),)
    assert cfg.env.workspace.is_dir() and cfg.env.owns_workspace
    assert cfg.provider == ProviderConfig(spec, model())
    assert cfg.builder is not builder
    builder.env.paths((("changed", False),)).provider.provider(None).provider.model(None)
    assert cfg.builder.env.paths() == ((Path("caller"), True),)
    assert cfg.builder.provider.provider() is spec
    assert cfg.builder.provider.model() == model()
    cfg.env.setEnv("A", "runtime")
    derived = AgentConfigBuilder(cfg)
    assert derived.env.paths() == cfg.builder.env.paths()
    assert derived.env.workspace() is None
    assert derived.env.env_vals() == {"A": "one"}
    assert derived.provider.provider() is spec
    assert derived.provider.model() == model()
    assert cfg.env.home == tmp_path
    assert cfg.env.home_contexts == tmp_path / "contexts"
    assert cfg.env.home_cache == tmp_path / "cache"
    assert all(path != tmp_path for path, _ in cfg.env.paths)
    assert derived.env.mode() == cfg.env.mode
    assert not hasattr(derived, "revision")
    assert not hasattr(cfg.harness, "impl")
    cfg.close()


@pytest.mark.unit
def test_runtime_environment_snapshot_and_sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TEST_HOST", "host")
    directories = dict(home=tmp_path, home_contexts=tmp_path / "contexts", home_cache=tmp_path / "cache")
    host = EnvConfig(env_vals={"AGENT_TEST_HOST": "initial"}, **directories)
    snapshot = host.getEnv()
    host.setEnv("AGENT_TEST_HOST", "changed")
    host.updateEnv({"OTHER": "value"})
    host.unsetEnv("OTHER")
    assert snapshot["AGENT_TEST_HOST"] == "initial"
    assert host.getEnv()["AGENT_TEST_HOST"] == "changed"
    assert "OTHER" not in host.getEnv()
    with pytest.raises(TypeError):
        snapshot["x"] = "y"
    sandbox = EnvConfig(mode="sandbox", **directories)
    assert sandbox.getEnv()["AGENT_TEST_HOST"] == "host"
    host.close()
    sandbox.close()


@pytest.mark.integration
def test_child_builds_are_independent_of_product_and_network(factory, monkeypatch, tmp_path):
    builder = AgentConfigBuilder().harness.name("test").harness.options({"nested": [1]})
    spec = ProviderSpec.fromJson(provider_document()[0])
    builder.provider.provider(spec).provider.model(model())
    monkeypatch.setattr(factory, "canCfgBuilderWorks", classmethod(lambda *_: pytest.fail("unexpected product check")))
    monkeypatch.setattr(factory, "getRequiredPaths", classmethod(lambda *_: pytest.fail("unexpected factory query")))
    monkeypatch.setattr(factory, "getOwnedPaths", classmethod(lambda *_: pytest.fail("unexpected factory query")))
    monkeypatch.setattr("agentrig.utils.configbuilder.urlopen", lambda *_a, **_k: pytest.fail("network"))
    product = builder.harness.build()
    selection = builder.provider.build()
    builder.harness.options({"nested": [2]}).provider.provider(None).provider.model(None)
    assert product.options["nested"] == (1,)
    assert selection.spec == spec and selection.model == model()
    builder.env.mode("sandbox")
    env = builder.env.build()
    try:
        workspace = env.workspace
        assert workspace.is_dir() and env.paths == ()
    finally:
        env.close()
    assert not workspace.exists()

    # Direct env.build accepts extra_paths (including a single socket_dir), owned_paths, and extra_env.
    home = tmp_path / "home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    socket_root = home / "cache" / "clits"
    socket_dir = socket_root / "abcd1234"
    socket_dir.mkdir(parents=True)
    with pytest.raises(ValueError, match="HOME_CACHE/clits"):
        builder.env.build(extra_paths=((socket_root, True),))
    with pytest.raises(ValueError, match="HOME_CACHE"):
        builder.env.build(extra_paths=((home / "cache", False),))
    env2 = builder.env.build(extra_paths=((socket_dir, True),), extra_env={"EXTRA_KEY": "ok"})
    try:
        assert (socket_dir, True) in env2.paths
        assert env2.getEnv()["EXTRA_KEY"] == "ok"
    finally:
        env2.close()


@pytest.mark.unit
def test_child_builds_reject_invalid_local_declarations(factory, monkeypatch, tmp_path):
    builder = AgentConfigBuilder().harness.name("test")
    builder.provider.provider(ProviderSpec.fromJson(provider_document()[0]))
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "wrong")
    monkeypatch.setattr(harness, "__all__", [])
    for child, message in ((builder.provider, "model is required"), (builder.env, "home directories"),
                           (builder.harness, "exported HarnessFactory")):
        with pytest.raises(ValueError, match=message):
            child.validate()
        with pytest.raises(ValueError, match=message):
            child.build()


@pytest.mark.integration
def test_host_skips_sandbox_path_discovery(factory, monkeypatch):
    def fail(cls, env_vals, home_cache):
        pytest.fail("host must not discover sandbox paths")
    monkeypatch.setattr(factory, "getRequiredPaths", classmethod(fail))
    monkeypatch.setattr(factory, "getOwnedPaths", classmethod(fail))
    with AgentConfigBuilder().harness.name("test").build() as cfg:
        assert cfg.env.paths == ()


@pytest.mark.integration
def test_config_owns_factory_private_cache(factory, tmp_path, monkeypatch):
    home = tmp_path / "home"
    cache = (home / "cache" / "product" / "agent-test").absolute()
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    monkeypatch.setattr(factory, "getOwnedPaths", classmethod(
        lambda cls, env_vals, home_cache: (cache,)))
    with AgentConfigBuilder().harness.name("test").env.mode("sandbox").build() as cfg:
        assert cache.is_dir()
        assert (cache, True) in cfg.env.paths
        assert cfg.env.owned_paths == (cache,)
    assert not cache.exists()


@pytest.mark.integration
def test_standalone_config_context_closes_workspace_on_exception(factory):
    with pytest.raises(ValueError):
        with AgentConfigBuilder().harness.name("test").build() as cfg:
            workspace = cfg.env.workspace
            assert workspace.is_dir()
            raise ValueError("body error")
    assert not workspace.exists()
    cfg.close()
    assert cfg.env.workspace is None
    with pytest.raises(RuntimeError):
        with cfg:
            pass


@pytest.mark.integration
def test_standalone_config_close_preserves_caller_workspace(factory, tmp_path):
    cfg = AgentConfigBuilder().harness.name("test").env.workspace(tmp_path).build()
    cfg.close()
    cfg.close()
    assert tmp_path.is_dir()
    assert cfg.env.workspace == tmp_path


@pytest.mark.integration
def test_standalone_config_close_can_retry_after_workspace_release_fails(factory, monkeypatch):
    import agentrig.utils.config as module

    cfg = AgentConfigBuilder().harness.name("test").build()
    workspace = cfg.env.workspace
    original = module.shutil.rmtree
    def fail(path):
        raise OSError("release failed")
    monkeypatch.setattr(module.shutil, "rmtree", fail)
    with pytest.raises(OSError):
        cfg.close()
    assert cfg.env.workspace == workspace
    assert cfg.env.owns_workspace
    monkeypatch.setattr(module.shutil, "rmtree", original)
    cfg.close()
    assert not workspace.exists()
    assert cfg.env.workspace is None


@pytest.mark.unit
def test_factory_duplicate_and_conflicting_paths(factory, monkeypatch, tmp_path):
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox")
    builder.env.paths(((tmp_path / "product", True),))
    with pytest.raises(ValueError, match="Conflicting path permissions"):
        builder.build()
    monkeypatch.setattr(harness, "Alias", factory, raising=False)
    monkeypatch.setattr(harness, "__all__", ["TestFactory", "Alias"])
    with pytest.raises(ValueError):
        builder.validate()
    monkeypatch.setattr(harness, "__all__", [])
    with pytest.raises(ValueError):
        builder.validate()


@pytest.mark.unit
def test_factory_class_target_rejects_duplicate_name(monkeypatch):
    class DuplicateNative(harness.NativeHarnessFactory):
        pass

    monkeypatch.setattr(harness, "DuplicateNative", DuplicateNative, raising=False)
    monkeypatch.setattr(harness, "__all__", [*harness.__all__, "DuplicateNative"])
    builder = AgentConfigBuilder().harness.name("opencode")
    with pytest.raises(ValueError):
        builder.harness.name("native")
    with pytest.raises(ValueError):
        builder.harness.name(harness.NativeHarnessFactory)
    with pytest.raises(ValueError):
        builder.harness.default(harness.NativeHarnessFactory)
    assert builder.harness.name() == "opencode" and builder.harness.options() == {"npmOffline": True}


@pytest.mark.integration
def test_default_global_document_and_provider_list(factory, tmp_path, monkeypatch):
    saved_provider = ProviderSpec.fromJson(provider_document()[0])
    saved_model = model().selectEffort("high")
    product_model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "default")
    product_provider = ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://local.test/v1", "local")

    def configure(cls, builder, default=False):
        if default:
            builder.harness.options({"product": True, "policy": {"first": True, "second": True}})
            builder.provider.provider(product_provider).provider.model(product_model)

    monkeypatch.setattr(factory, "setCfgBuilderOptions", classmethod(configure))
    home = tmp_path / ".agents" / "agentrig"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    home.mkdir(parents=True)
    path = home / "config.json"
    document = {"provider_config": provider_document(), "default_harness": factory.name}
    path.write_text(json.dumps(document))
    loaded = AgentConfigBuilder.default()
    assert loaded.harness.name() == factory.name
    assert loaded.harness.options() == {"product": True, "policy": {"first": True, "second": True}}
    assert loaded.provider.model() == product_model
    assert loaded.provider.provider() is None

    document.update(default_auto_compact=False, default_model=saved_model.toJson())
    path.write_text(json.dumps(document))
    loaded = AgentConfigBuilder.default()
    assert loaded.harness.options() == {"product": True, "policy": {"first": True, "second": True}}
    assert loaded.harness.auto_compact() is False
    assert loaded.provider.model() == saved_model
    assert loaded.provider.provider() == saved_provider
    assert AgentConfigBuilder.getProviderList() == [saved_provider]

    document["default_options"] = {"policy": {"first": False}}
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        AgentConfigBuilder.readHomeConfig()


@pytest.mark.integration
def test_provider_list_ignores_invalid_defaults(tmp_path, monkeypatch):
    home = tmp_path / ".agents" / "agentrig"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    home.mkdir(parents=True)
    document = {
        "provider_config": provider_document(),
        "default_model": {"invalid": True},
    }
    (home / "config.json").write_text(json.dumps(document))
    providers = AgentConfigBuilder.getProviderList()
    assert [provider.name for provider in providers] == ["vendor"]
    with pytest.raises(ValueError):
        AgentConfigBuilder.default()


@pytest.mark.integration
def test_home_dynamic_default_and_builder(factory, tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    for name, value in (("HOME", first), ("HOME_CONTEXTS", first / "contexts"), ("HOME_CACHE", first / "cache")):
        monkeypatch.setattr(EnvConfigBuilder, name, value)
    builder = AgentConfigBuilder().harness.name("test")
    cfg = builder.build()
    for name, value in (("HOME", second), ("HOME_CONTEXTS", second / "contexts"), ("HOME_CACHE", second / "cache")):
        monkeypatch.setattr(EnvConfigBuilder, name, value)
    assert (cfg.env.home, cfg.env.home_contexts, cfg.env.home_cache) == (first, first / "contexts", first / "cache")
    with AgentConfigBuilder(cfg).build() as derived:
        assert derived.env.home == second
    cfg.close()
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", first / "cache")
    with pytest.raises(ValueError):
        builder.build()


@pytest.mark.unit
def test_env_config_builder_home_updates_all_path_constants(tmp_path, monkeypatch):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", EnvConfigBuilder.HOME)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", EnvConfigBuilder.HOME_CONTEXTS)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", EnvConfigBuilder.HOME_CACHE)
    target = tmp_path / "custom-home"
    returned = EnvConfigBuilder.home(str(target))
    assert isinstance(returned, Path) and returned == target
    assert isinstance(EnvConfigBuilder.HOME, Path) and EnvConfigBuilder.HOME == target
    assert isinstance(EnvConfigBuilder.HOME_CONTEXTS, Path) and EnvConfigBuilder.HOME_CONTEXTS == target / "contexts"
    assert isinstance(EnvConfigBuilder.HOME_CACHE, Path) and EnvConfigBuilder.HOME_CACHE == target / "cache"
    assert EnvConfigBuilder.home() == target
    assert AgentConfigBuilder().env.home() == target
    for invalid, exc in ((None, TypeError), (123, TypeError), ("", ValueError), ("   ", ValueError)):
        with pytest.raises(exc):
            EnvConfigBuilder.home(invalid)
    assert EnvConfigBuilder.HOME == target
    assert EnvConfigBuilder.HOME_CONTEXTS == target / "contexts"
    assert EnvConfigBuilder.HOME_CACHE == target / "cache"


@pytest.mark.unit
def test_factory_class_and_native_default():
    builder = AgentConfigBuilder()
    assert builder.harness.name(harness.NativeHarnessFactory) is builder
    assert builder.harness.name(harness.OpenCodeHarnessFactory).harness.name() == "opencode"
    assert builder.harness.default("native") is builder
    assert builder.harness.name() == "native"
    assert builder.harness.options() == {"allowedTools": []}
    assert builder.provider.model() is None and builder.provider.provider() is None

    class Unexported(harness.NativeHarnessFactory):
        pass
    for invalid in (Unexported, object, 123):
        with pytest.raises((TypeError, ValueError)):
            builder.harness.name(invalid)
    for invalid in ("unknown", 123):
        with pytest.raises((TypeError, ValueError)):
            builder.harness.default(invalid)
    assert builder.harness.name() == "native"


@pytest.mark.unit
def test_factory_configures_original_builder_for_selection_and_import(factory, monkeypatch):
    builder = AgentConfigBuilder()

    def configure(cls, cfg_builder, default=False):
        assert cfg_builder is builder
        options = cfg_builder.harness.options()
        options.setdefault("offline", True)
        if default:
            cfg_builder.provider.model(model())
        cfg_builder.harness.options(options)

    monkeypatch.setattr(factory, "setCfgBuilderOptions", classmethod(configure))
    builder.harness.name(factory)
    assert builder.harness.options() == {"offline": True}
    assert builder.provider.model() is None
    builder.harness.options({"agent": "review"})
    assert builder.harness.options() == {"offline": True, "agent": "review"}
    builder.harness.options({"offline": False}).harness.default()
    assert builder.harness.options() == {"offline": False, "agent": "review"}
    assert builder.provider.model() == model()


@pytest.mark.unit
def test_load_rejects_legacy_and_duplicate_json(tmp_path):
    for path in ("", "   "):
        with pytest.raises(ValueError, match="must not be empty"):
            AgentConfigBuilder.load(path)
    target = tmp_path / "blueprint.json"
    target.write_text('{"env": {}, "env": {}}', encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(target)
    target.write_text(json.dumps({
        "env": {"home": str(tmp_path), "workspace": None, "paths": [], "env_vals": {}, "mode": "host"},
        "harness": {"name": "native", "options": {}},
        "provider_config": [{"name": "p", "gateway": "https://example.test", "api_key": "x"}],
        "model": None,
    }), encoding="utf-8")
    with pytest.raises(ValueError):
        AgentConfigBuilder.load(target)
    document = {
        "env": {"workspace": "", "paths": [], "env_vals": {}, "mode": "host"},
        "harness": {"name": "native", "options": {}},
        "provider_config": [],
        "model": None,
    }
    target.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="workspace must not be empty"):
        AgentConfigBuilder.load(target)
    document["env"] = {"workspace": None, "paths": [["", False]],
                       "env_vals": {}, "mode": "host"}
    target.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="paths entry must not be empty"):
        AgentConfigBuilder.load(target)


@pytest.mark.unit
def test_gateway_discovery_and_validation(monkeypatch):
    import agentrig.utils.configbuilder as module

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b'{"data":[{"id":"m"}]}'

    def open_url(request, timeout):
        assert request.full_url == "https://example.test/v1/models"
        assert request.get_header("Authorization") == "Bearer secret"
        assert request.get_header("User-agent").startswith("agentrig/")
        assert timeout > 0
        return Response()

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    discovered = ProviderConfigBuilder.getProvidedModelList(spec)
    assert discovered == (ModelSpec("vendor", ApiFormat.OPENAI, "m"),)
    assert ProviderConfigBuilder.validate(spec)
    assert ProviderConfigBuilder.validate(spec, model=discovered[0])
    selected = ModelSpec("vendor", ApiFormat.OPENAI, "m", ("high",), "high")
    assert ProviderConfigBuilder.validate(spec, model=selected)
    assert not ProviderConfigBuilder.validate(spec, model=ModelSpec("vendor", ApiFormat.OPENAI, "missing"))
    assert not ProviderConfigBuilder.validate(spec, model=ModelSpec("other", ApiFormat.OPENAI, "m"))
    assert not ProviderConfigBuilder.validate(spec, model=ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m"))
    with pytest.raises(TypeError):
        ProviderConfigBuilder.getProvidedModelList("vendor")
    with pytest.raises(TypeError):
        ProviderConfigBuilder.validate("vendor")
    with pytest.raises(ValueError):
        ProviderConfigBuilder.validate(spec, model="m")

    def fail(request, timeout):
        raise HTTPError(request.full_url, 401, "secret", {}, None)
    monkeypatch.setattr(module, "urlopen", fail)
    with pytest.raises(RuntimeError) as error:
        ProviderConfigBuilder.validate(spec)
    assert "secret" not in str(error.value)


@pytest.mark.unit
def test_provider_discovery_fetch_details_best_effort(monkeypatch):
    import agentrig.utils.configbuilder as module

    class Response:
        def __init__(self, payload: bytes):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size=-1):
            return self._payload if size < 0 else self._payload[:size]

    def make_http_error(url, code, body):
        return HTTPError(url, code, "Bad Request", {}, io.BytesIO(body.encode("utf-8")))

    seen_requests = []

    def open_url(request, timeout):
        seen_requests.append((request.full_url, request.data))
        if request.full_url.endswith("/models"):
            return Response(b'{"data":[{"id":"gpt-6"},{"id":"plain"},{"id":"unrelated"},{"id":"offline"}]}')
        if request.full_url == "https://models.dev/api.json":
            raise URLError("offline")
        payload = Json.loads(request.data.decode("utf-8"))
        name = payload["model"]
        if name == "gpt-6":
            body = json.dumps({
                "error": {
                    "code": "invalid_value",
                    "message": "Invalid value: '__agentrig_probe__'. Supported values are: 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', and 'max'.",
                    "param": "reasoning.effort",
                    "type": "invalid_request_error",
                }
            })
            raise make_http_error(request.full_url, 400, body)
        if name == "plain":
            return Response(b'{"id":"ok"}')
        if name == "unrelated":
            body = json.dumps({
                "error": {
                    "message": "Invalid value: 'foo'. Supported values are: 'text', 'image'.",
                    "param": "modalities",
                }
            })
            raise make_http_error(request.full_url, 400, body)
        raise URLError("timeout")

    monkeypatch.setattr(module, "urlopen", open_url)
    monkeypatch.setattr(harness, "__all__", [])

    openai_spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    discovered = ProviderConfigBuilder.getProvidedModelList(openai_spec, fetch_details=True)
    assert discovered == (
        ModelSpec("vendor", ApiFormat.OPENAI, "gpt-6", ("none", "minimal", "low", "medium", "high", "xhigh", "max")),
        ModelSpec("vendor", ApiFormat.OPENAI, "plain"),
        ModelSpec("vendor", ApiFormat.OPENAI, "unrelated"),
        ModelSpec("vendor", ApiFormat.OPENAI, "offline"),
    )
    probe_urls = {url for url, data in seen_requests if data is not None}
    assert probe_urls == {"https://example.test/v1/responses"}

    seen_requests.clear()
    compat_spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")
    compat_discovered = ProviderConfigBuilder.getProvidedModelList(compat_spec, fetch_details=True)
    assert compat_discovered[0].efforts == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    assert {url for url, data in seen_requests if data is not None} == {"https://example.test/v1/chat/completions"}

    with pytest.raises(TypeError):
        ProviderConfigBuilder.getProvidedModelList(openai_spec, fetch_details="yes")


@pytest.mark.unit
def test_provider_discovery_passive_extracts_extension_fields_without_extra_requests(monkeypatch):
    import agentrig.utils.configbuilder as module

    seen_urls = []

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, size=-1):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def open_url(request, timeout=None):
        seen_urls.append(request.full_url)
        return FakeResponse(json.dumps({
            "data": [
                {"id": "m1", "context_window": 200000, "max_output_tokens": 16384},
                {"id": "m2", "context_length": 128000, "max_completion_tokens": 8192},
                {"id": "m3", "max_model_len": 64000, "max_tokens": 4096},
                {"id": "m4", "limit": {"context": 32000, "output": 2048}},
                {"id": "m5", "max_context_length": "bad", "max_input_tokens": 16000,
                 "top_provider": {"max_completion_tokens": 1024}},
                {"id": "m6", "context_window": 0, "max_tokens": True},
            ]
        }).encode("utf-8"))

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret")
    models = ProviderConfigBuilder.getProvidedModelList(spec, fetch_details=False)
    assert seen_urls == ["https://example.test/v1/models"]
    assert [(m.name, m.context_window, m.max_tokens, m.efforts) for m in models] == [
        ("m1", 200000, 16384, ()),
        ("m2", 128000, 8192, ()),
        ("m3", 64000, 4096, ()),
        ("m4", 32000, 2048, ()),
        ("m5", 16000, 1024, ()),
        ("m6", None, None, ()),
    ]


@pytest.mark.unit
def test_provider_discovery_fetch_details_merges_models_dev_and_local_harness_precedence(monkeypatch, factory):
    import agentrig.utils.configbuilder as module

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, size=-1):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def make_http_error(url, code, body):
        return HTTPError(url, code, "Bad Request", {}, io.BytesIO(body.encode("utf-8")))

    models_dev_payload = {
        "openai": {
            "models": {
                "gpt-5": {
                    "id": "gpt-5",
                    "limit": {"context": 400000, "output": 128000},
                    "variants": {"low": {}, "medium": {}, "high": {}},
                },
                "openai/prefixed": {
                    "id": "openai/prefixed",
                    "limit": {"context": 256000, "output": 32000},
                    "variants": {"minimal": {}, "high": {}},
                },
                "gw-wins": {
                    "id": "gw-wins",
                    "limit": {"context": 111, "output": 222},
                    "variants": {"low": {}},
                },
            }
        }
    }

    local_models = (
        ModelSpec("test", ApiFormat.OPENAI, "local-only", ("low", "high"), None, 300000, 16000),
        ModelSpec("test", ApiFormat.OPENAI, "gw-wins", ("max",), None, 333, 444),
        ModelSpec("test", ApiFormat.OPENAI, "gpt-5", ("fallback",), None, 999, 888),
    )
    monkeypatch.setattr(factory, "getProvidedModelList", classmethod(lambda cls: local_models))

    def open_url(request, timeout=None):
        if request.full_url == "https://example.test/v1/models":
            return FakeResponse(json.dumps({
                "data": [
                    {"id": "gpt-5"},
                    {"id": "vendor/prefixed"},
                    {"id": "gw-wins", "context_window": 900000, "max_output_tokens": 50000},
                    {"id": "local-only"},
                    {"id": "unknown-model"},
                ]
            }).encode("utf-8"))
        if request.full_url == "https://models.dev/api.json":
            return FakeResponse(json.dumps(models_dev_payload).encode("utf-8"))
        payload = Json.loads(request.data.decode("utf-8"))
        if payload["model"] == "gw-wins":
            body = json.dumps({
                "error": {
                    "message": "Invalid value: '__agentrig_probe__'. Supported values are: 'medium', 'xhigh'.",
                    "param": "reasoning.effort",
                }
            })
            raise make_http_error(request.full_url, 400, body)
        return FakeResponse(b"{}")

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    models = {m.name: m for m in ProviderConfigBuilder.getProvidedModelList(spec, fetch_details=True)}
    assert models["gpt-5"] == ModelSpec("vendor", ApiFormat.OPENAI, "gpt-5", ("low", "medium", "high"), None, 400000, 128000)
    assert models["vendor/prefixed"] == ModelSpec("vendor", ApiFormat.OPENAI, "vendor/prefixed", ("minimal", "high"), None, 256000, 32000)
    assert models["gw-wins"] == ModelSpec("vendor", ApiFormat.OPENAI, "gw-wins", ("medium", "xhigh"), None, 900000, 50000)
    assert models["local-only"] == ModelSpec("vendor", ApiFormat.OPENAI, "local-only", ("low", "high"), None, 300000, 16000)
    assert models["unknown-model"] == ModelSpec("vendor", ApiFormat.OPENAI, "unknown-model", (), None, None, None)


@pytest.mark.unit
def test_provider_discovery_models_dev_failure_falls_back_to_local_harness(monkeypatch, factory):
    import agentrig.utils.configbuilder as module

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, size=-1):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        factory,
        "getProvidedModelList",
        classmethod(lambda cls: (
            ModelSpec("test", ApiFormat.OPENAI, "m-local", ("low", "high"), None, 128000, 8192),
        )),
    )

    def open_url(request, timeout=None):
        if request.full_url == "https://example.test/v1/models":
            return FakeResponse(json.dumps({"data": [{"id": "m-local"}, {"id": "m-miss"}]}).encode("utf-8"))
        if request.full_url == "https://models.dev/api.json":
            raise URLError("models.dev unreachable")
        return FakeResponse(b"{}")

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    models = {m.name: m for m in ProviderConfigBuilder.getProvidedModelList(spec, fetch_details=True)}
    assert models["m-local"] == ModelSpec("vendor", ApiFormat.OPENAI, "m-local", ("low", "high"), None, 128000, 8192)
    assert models["m-miss"] == ModelSpec("vendor", ApiFormat.OPENAI, "m-miss", (), None, None, None)


@pytest.mark.unit
def test_build_rejects_caller_and_owned_path_conflict(tmp_path, monkeypatch, factory):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path / "home")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "home" / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "home" / "cache")
    owned_dir = EnvConfigBuilder.HOME_CACHE / "test" / "agent-1"
    monkeypatch.setattr(
        factory,
        "getOwnedPaths",
        classmethod(lambda cls, env_vals, home_cache: (owned_dir,)),
    )
    builder = (
        AgentConfigBuilder()
        .harness.name("test")
        .env.mode("sandbox")
        .env.paths([(owned_dir, True)])
    )
    with pytest.raises(ValueError, match="Conflicting path ownership"):
        builder.build()
    assert not owned_dir.exists()


@pytest.mark.integration
def test_owned_path_is_validated_before_creating_any_directory(tmp_path, monkeypatch, factory):
    home = tmp_path / "home"
    cache = home / "cache"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", cache)
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "preserve"
    sentinel.touch()
    cache.mkdir(parents=True)
    (cache / "link").symlink_to(external, target_is_directory=True)
    first = cache / "new-parent" / "private"
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox")
    for invalid in (cache / "link" / "target", cache / "nested" / ".." / "target", external):
        monkeypatch.setattr(factory, "getOwnedPaths", classmethod(
            lambda cls, values, home_cache: (first, invalid)))
        with pytest.raises(ValueError, match="Owned cache path"):
            builder.build()
        assert not first.parent.exists()
        assert list(external.iterdir()) == [sentinel]


@pytest.mark.integration
def test_sandbox_rejects_aliases_to_cache_and_cli_socket_paths(tmp_path, monkeypatch, factory):
    home = tmp_path / "home"
    cache = home / "cache"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", cache)
    peer_socket = cache / "clits" / "peer"
    peer_socket.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(peer_socket, target_is_directory=True)
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox")
    for path, message in ((home, "entire HOME_CACHE"), (alias, "Conflicting path ownership")):
        builder.env.paths(((path, False),))
        with pytest.raises(ValueError, match=message):
            builder.build()
    assert peer_socket.is_dir()


@pytest.mark.integration
def test_partial_allocation_rolls_back_created_paths_without_adopting_a_collision(factory, monkeypatch, tmp_path):
    home = tmp_path / "home"
    cache = home / "cache"
    cache.mkdir(parents=True)
    first = cache / "new-parent" / "first"
    collision = cache / "collision"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", cache)
    monkeypatch.setattr(factory, "getOwnedPaths", classmethod(lambda cls, env, root: (first, collision)))
    mkdir = os.mkdir

    def collide(path, mode=0o777, **kwargs):
        if Path(path) == collision:
            assert first.is_dir()
            mkdir(collision)
            (collision / "external").write_text("preserve")
        return mkdir(path, mode)

    monkeypatch.setattr(os, "mkdir", collide)
    with pytest.raises(FileExistsError):
        AgentConfigBuilder().harness.name("test").env.mode("sandbox").build()
    assert not first.parent.exists()
    assert (collision / "external").read_text() == "preserve"


@pytest.mark.integration
def test_failed_final_assembly_reclaims_workspace_and_product_directories(factory, monkeypatch, tmp_path):
    from agentrig import CliTool

    class Tool(CliTool):
        name = "test"
        desc = "Test tool"

        def schema(self):
            return {"type": "object"}

    home = tmp_path / "home"
    cache = home / "cache"
    private = cache / "product" / "private"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", cache)
    monkeypatch.setattr(factory, "getOwnedPaths", classmethod(lambda cls, values, home_cache: (private,)))
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox").clits.add(Tool)
    captured = []
    original_init = EnvConfig.__init__

    def capture(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        assert private.is_dir()
        captured.extend((self.workspace, private))

    def fail_clone(self, source):
        assert source is builder
        raise RuntimeError("snapshot construction failed")

    monkeypatch.setattr(EnvConfig, "__init__", capture)
    monkeypatch.setattr(AgentConfigBuilder, "__init__", fail_clone)
    with pytest.raises(RuntimeError, match="snapshot construction failed"):
        builder.build()
    assert len(captured) == 2 and all(not path.exists() for path in captured)
    assert home.is_dir() and (home / "cache").is_dir()


@pytest.mark.unit
def test_env_close_is_idempotent_when_owned_workspace_was_removed(tmp_path):
    import shutil

    env = EnvConfig(
        workspace=None,
        paths=(),
        env_vals={},
        mode="host",
        home=tmp_path / "home",
        home_contexts=tmp_path / "home" / "contexts",
        home_cache=tmp_path / "home" / "cache",
    )
    assert env.owns_workspace and env.workspace is not None and env.workspace.is_dir()
    shutil.rmtree(env.workspace)
    env.close()
    assert env.workspace is None and not env.owns_workspace
    env.close()


@pytest.mark.unit
def test_provider_spec_headers_validation_redaction_and_roundtrip():
    spec = ProviderSpec(
        "cannbot",
        ApiFormat.OPENAI_COMPATIBLE,
        "https://example.test/v1",
        "jwt-secret",
        (),
        {"x-api-vkey": "vk-secret", "X-Tenant": "team-a"},
    )
    assert dict(spec.headers) == {"x-api-vkey": "vk-secret", "X-Tenant": "team-a"}
    assert "vk-secret" not in repr(spec)
    assert "jwt-secret" not in repr(spec)
    with pytest.raises(TypeError):
        spec.headers["x-api-vkey"] = "mutated"

    exported = spec.toJson()
    assert exported["headers"] == {"x-api-vkey": "vk-secret", "X-Tenant": "team-a"}
    assert ProviderSpec.fromJson(exported) == spec

    legacy = dict(exported)
    del legacy["headers"]
    restored_legacy = ProviderSpec.fromJson(legacy)
    assert dict(restored_legacy.headers) == {}

    for bad_headers in (
        {"Authorization": "Bearer other"},
        {"content-type": "text/plain"},
        {"Host": "evil.test"},
        {"Content-Length": "10"},
        {"x-api-vkey": "a", "X-API-VKEY": "b"},
        {"bad header": "value"},
        {"bad:header": "value"},
        {"x-api-vkey": "line1\r\nInjected: yes"},
        {"x-api-vkey": 123},
        ["not-a-mapping"],
    ):
        with pytest.raises(ValueError):
            ProviderSpec("cannbot", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "jwt", (), bad_headers)


@pytest.mark.unit
def test_provider_model_discovery_forwards_custom_headers(monkeypatch):
    import agentrig.utils.configbuilder as module

    seen_headers = []

    class FakeResponse:
        def __init__(self, body):
            self._body = body

        def read(self, size=-1):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def open_url(request, timeout=None):
        seen_headers.append((request.full_url, {k.lower(): v for k, v in request.header_items()}))
        if request.full_url.endswith("/models"):
            return FakeResponse(json.dumps({"data": [{"id": "m1"}]}).encode("utf-8"))
        return FakeResponse(b"{}")

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec(
        "cannbot",
        ApiFormat.OPENAI_COMPATIBLE,
        "https://example.test/v1",
        "jwt-secret",
        (),
        {"x-api-vkey": "vk-secret"},
    )
    models = ProviderConfigBuilder.getProvidedModelList(spec, fetch_details=True)
    assert [m.name for m in models] == ["m1"]
    gateway_requests = [(url, headers) for url, headers in seen_headers if url.startswith("https://example.test/")]
    models_dev_requests = [(url, headers) for url, headers in seen_headers if url == "https://models.dev/api.json"]
    assert len(gateway_requests) == 2
    for _, headers in gateway_requests:
        assert headers["authorization"] == "Bearer jwt-secret"
        assert headers["x-api-vkey"] == "vk-secret"
    for _, headers in models_dev_requests:
        assert "authorization" not in headers
        assert "x-api-vkey" not in headers


@pytest.mark.unit
def test_harness_abstract_fields_preserve_on_switch_and_persist_compat(tmp_path):
    builder = AgentConfigBuilder()
    for field_name in ("auto_compact", "auto_prune", "allow_commands", "allow_web", "allow_subagents"):
        accessor = getattr(builder.harness, field_name)
        assert accessor() is None
        with pytest.raises(ValueError, match=field_name):
            accessor(1)
        with pytest.raises(ValueError, match=field_name):
            accessor("true")
        assert accessor(True) is builder
        assert accessor() is True
        assert accessor(False) is builder
        assert accessor() is False
        assert accessor(None) is builder
        assert accessor() is None

    builder.harness.name("codex").harness.options({"sandbox": "danger-full-access"})
    builder.harness.auto_compact(False).harness.auto_prune(False).harness.allow_commands(True).harness.allow_web(False).harness.allow_subagents(False)

    # Switching harness clears product options but preserves all five abstract fields.
    builder.harness.name("native")
    assert builder.harness.options() == {}
    assert builder.harness.auto_compact() is False
    assert builder.harness.auto_prune() is False
    assert builder.harness.allow_commands() is True
    assert builder.harness.allow_web() is False
    assert builder.harness.allow_subagents() is False

    # Copy preserves abstract fields.
    cloned = AgentConfigBuilder(builder)
    assert cloned.harness.auto_compact() is False
    assert cloned.harness.auto_prune() is False
    assert cloned.harness.allow_commands() is True
    assert cloned.harness.allow_web() is False
    assert cloned.harness.allow_subagents() is False

    # save() writes only non-None abstract keys; load() restores them.
    saved = tmp_path / "with-flags.json"
    builder.harness.allow_web(None).save(saved)
    doc = json.loads(saved.read_text(encoding="utf-8"))
    assert doc["harness"] == {
        "name": "native",
        "options": {},
        "auto_compact": False,
        "auto_prune": False,
        "allow_commands": True,
        "allow_subagents": False,
    }
    restored = AgentConfigBuilder.load(saved)
    assert restored.harness.auto_compact() is False
    assert restored.harness.auto_prune() is False
    assert restored.harness.allow_commands() is True
    assert restored.harness.allow_web() is None
    assert restored.harness.allow_subagents() is False

    # Home config persists default_auto_prune and restores it.
    prev_home = EnvConfigBuilder.home()
    try:
        EnvConfigBuilder.home(tmp_path / "home")
        builder.writeHomeConfig(providers=())
        home_doc = json.loads((EnvConfigBuilder.home() / "config.json").read_text(encoding="utf-8"))
        assert home_doc["default_auto_prune"] is False
        assert AgentConfigBuilder.readHomeConfig().harness.auto_prune() is False
    finally:
        EnvConfigBuilder.home(prev_home)

    # Legacy file with only name and options loads with None defaults.
    legacy = tmp_path / "legacy.json"
    doc["harness"] = {"name": "native", "options": {}}
    legacy.write_text(json.dumps(doc), encoding="utf-8")
    loaded_legacy = AgentConfigBuilder.load(legacy)
    assert loaded_legacy.harness.auto_compact() is None
    assert loaded_legacy.harness.auto_prune() is None
    assert loaded_legacy.harness.allow_commands() is None
    assert loaded_legacy.harness.allow_web() is None
    assert loaded_legacy.harness.allow_subagents() is None
