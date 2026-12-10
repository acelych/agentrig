"""Configuration value, publication, and factory discovery tests."""
import io
import json
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from agentrig import Json
from agentrig.utils.config import (
    ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec,
)
from agentrig.utils.configbuilder import AgentConfigBuilder, EnvConfigBuilder, ProviderConfigBuilder
import agentrig.harness as harness
from agentrig.harness import RequiredPath

@pytest.fixture
def factory(monkeypatch):
    class TestFactory(harness.HarnessFactory):
        name = "test"

        @classmethod
        def validate(cls, builder):
            assert builder.harness.name() == "test"

        @classmethod
        def default(cls, builder):
            pass

        @classmethod
        def getRequiredPaths(cls, env_vals, home_cache):
            assert home_cache == EnvConfigBuilder.HOME_CACHE
            return (RequiredPath(Path("product")),)

        @classmethod
        def getProvidedModelList(cls):
            return ()

        @classmethod
        def getHarnessOptions(cls):
            return {}

        @classmethod
        def createHarness(cls, config):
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
    assert AgentConfigBuilder().provider.providers([spec]).provider.providers() == {"vendor": spec}
    with pytest.raises(ValueError):
        ProviderSpec("", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret")
    with pytest.raises(ValueError):
        ProviderConfig(ProviderSpec("other", ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret"), selected)
    with pytest.raises(ValueError):
        AgentConfigBuilder().provider.providers({"other": spec})
    with pytest.raises(ValueError):
        AgentConfigBuilder().provider.providers([spec, spec])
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
    with pytest.raises(ValueError):
        builder.harness.name("")
    assert builder.harness.name() == "native"
    assert builder.harness.options() == {"option": [1]}
    builder.harness.name("other")
    assert builder.harness.options() == {}
    builder.harness.options({"new": True})
    with pytest.raises(ValueError):
        builder.harness.options({"invalid": object()})
    assert builder.harness.options() == {"new": True}
    with pytest.raises(ValueError):
        builder.harness.options(None)
    assert builder.harness.options() == {"new": True}
    frozen = HarnessConfig("other", {"nested": [1, {"enabled": True}]})
    builder.harness.options(frozen.options)
    copied_options = builder.harness.options()
    copied_options["nested"].append(2)
    assert builder.harness.options() == {"nested": [1, {"enabled": True}]}
    copied = AgentConfigBuilder(builder)
    assert copied.harness.name() == "other"
    assert copied.harness.options() == {"nested": [1, {"enabled": True}]}


@pytest.mark.integration
def test_factory_build_and_derivation(factory, tmp_path, monkeypatch):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "cache")
    spec = ProviderSpec("vendor", ApiFormat.OPENAI_COMPATIBLE,
                        "https://example.test/v1", "secret", (model(),))
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox").env.paths((("caller", True),))
    builder.env.env_vals({"A": "one"})
    builder.provider.providers([spec]).provider.model(model())
    cfg = builder.build()
    assert cfg.env.paths == ((Path("caller"), True), (Path("product"), False))
    assert cfg.builder.env.paths() == ((Path("caller"), True),)
    assert cfg.env.workspace.is_dir() and cfg.env.owns_workspace
    assert cfg.provider == ProviderConfig(spec, model())
    assert cfg.builder is not builder
    builder.env.paths((("changed", False),)).provider.providers({}).provider.model(None)
    assert cfg.builder.env.paths() == ((Path("caller"), True),)
    assert cfg.builder.provider.providers() == {"vendor": spec}
    assert cfg.builder.provider.model() == model()
    cfg.env.setEnv("A", "runtime")
    derived = AgentConfigBuilder(cfg)
    assert derived.env.paths() == cfg.builder.env.paths()
    assert derived.env.workspace() is None
    assert derived.env.env_vals() == {"A": "one"}
    assert derived.provider.providers() == {"vendor": spec}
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
    assert "AGENT_TEST_HOST" not in sandbox.getEnv()
    host.close()
    sandbox.close()


@pytest.mark.integration
def test_host_skips_sandbox_path_discovery(factory, monkeypatch):
    def fail(cls, env_vals, home_cache):
        pytest.fail("host must not discover sandbox paths")
    monkeypatch.setattr(factory, "getRequiredPaths", classmethod(fail))
    with AgentConfigBuilder().harness.name("test").build() as cfg:
        assert cfg.env.paths == ()


@pytest.mark.integration
def test_config_owns_factory_private_cache(factory, tmp_path, monkeypatch):
    home = tmp_path / "home"
    cache = (home / "cache" / "product" / "agent-test").absolute()
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    monkeypatch.setattr(factory, "getRequiredPaths", classmethod(
        lambda cls, env_vals, home_cache: (RequiredPath(cache, True, True),)))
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
def test_factory_duplicate_and_conflicting_paths(factory, monkeypatch):
    builder = AgentConfigBuilder().harness.name("test").env.mode("sandbox")
    builder.env.paths((("product", True),))
    with pytest.raises(ValueError):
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
    builder = AgentConfigBuilder()
    with pytest.raises(ValueError):
        builder.harness.name(harness.NativeHarnessFactory)
    with pytest.raises(ValueError):
        builder.harness.default(harness.NativeHarnessFactory)
    assert builder.harness.name() == "native" and builder.harness.options() == {}


@pytest.mark.integration
def test_default_global_document_and_provider_list(factory, tmp_path, monkeypatch):
    saved_provider = ProviderSpec.fromJson(provider_document()[0])
    saved_model = model().selectEffort("high")
    product_model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "default")
    product_provider = ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://local.test/v1", "local")

    def configure(cls, builder):
        builder.harness.name(cls.name).harness.options({"product": True, "policy": {"first": True, "second": True}})
        builder.provider.providers([product_provider]).provider.model(product_model)

    monkeypatch.setattr(factory, "default", classmethod(configure))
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
    assert loaded.provider.providers() == {"vendor": saved_provider}

    document.update(default_options={"policy": {"first": False}}, default_model=saved_model.toJson())
    path.write_text(json.dumps(document))
    loaded = AgentConfigBuilder.default()
    assert loaded.harness.options() == {"product": True, "policy": {"first": False}}
    assert loaded.provider.model() == saved_model
    assert loaded.provider.providers() == {"vendor": saved_provider}
    loaded.harness.options({})
    assert loaded.harness.options() == {}
    providers = AgentConfigBuilder.getProviderList()
    assert isinstance(providers, list) and providers == [loaded.provider.providers()["vendor"]]
    assert providers[0].name == "vendor" and providers[0].models == (model(),)
    monkeypatch.setattr(AgentConfigBuilder, "load", classmethod(lambda cls, path: pytest.fail("provider lookup must not load a builder")))
    assert AgentConfigBuilder.getProviderList() == providers
    assert AgentConfigBuilder.getProviderList() == providers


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
def test_factory_class_and_native_default(monkeypatch):
    builder = AgentConfigBuilder()
    assert builder.harness.name(harness.NativeHarnessFactory) is builder
    assert builder.harness.name(harness.OpenCodeHarnessFactory).harness.name() == "opencode"
    assert builder.harness.default("native") is builder
    assert builder.harness.name() == "native"
    assert builder.harness.options() == {"requestTimeout": 60, "allowedTools": []}
    assert builder.provider.model() is None and builder.provider.providers() == {}
    calls = []
    def configure(cls, root):
        calls.append(root)
        root.harness.name(cls.name)
    monkeypatch.setattr(harness.OpenCodeHarnessFactory, "default", classmethod(configure))
    assert builder.harness.default(harness.OpenCodeHarnessFactory) is builder
    assert len(calls) == 1 and calls[0] is not builder
    assert builder.harness.name() == calls[0].harness.name() == "opencode"
    builder.harness.default("native")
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
def test_harness_default_failure_does_not_change_builder(monkeypatch):
    builder = AgentConfigBuilder().harness.options({"requestTimeout": 1})
    original = AgentConfigBuilder(builder)

    def fail(cls, candidate):
        candidate.harness.options({"permissions": "deny"})
        candidate.provider.model(ModelSpec("vendor", ApiFormat.OPENAI, "model"))
        raise ValueError("invalid local config")

    monkeypatch.setattr(harness.OpenCodeHarnessFactory, "default", classmethod(fail))
    with pytest.raises(ValueError):
        builder.harness.default(harness.OpenCodeHarnessFactory)
    assert builder.harness.name() == original.harness.name()
    assert builder.harness.options() == original.harness.options()
    assert builder.provider.model() == original.provider.model()


@pytest.mark.parametrize("field", ["workspace", "paths", "env_vals", "mode", "name"])
@pytest.mark.unit
def test_harness_default_rejects_changes_outside_its_scope(monkeypatch, tmp_path, field):
    builder = AgentConfigBuilder().harness.options({"original": True})
    original = AgentConfigBuilder(builder)

    def change(cls, candidate):
        candidate.harness.options({"changed": True}).provider.model(model())
        if field == "name":
            candidate.harness.name("native")
        else:
            candidate.harness.name(cls.name)
            values = {"workspace": tmp_path,
                      "paths": ((tmp_path, False),), "env_vals": {"A": "B"}, "mode": "sandbox"}
            getattr(candidate.env, field)(values[field])

    monkeypatch.setattr(harness.OpenCodeHarnessFactory, "default", classmethod(change))
    with pytest.raises(ValueError):
        builder.harness.default(harness.OpenCodeHarnessFactory)
    assert (builder.env.workspace(), builder.env.paths(), builder.env.env_vals(), builder.env.mode()) == (
        original.env.workspace(), original.env.paths(), original.env.env_vals(), original.env.mode())
    assert builder.provider.providers() == original.provider.providers()
    assert (builder.harness.name(), builder.harness.options(), builder.provider.model()) == (
        original.harness.name(), original.harness.options(), original.provider.model())


@pytest.mark.unit
def test_harness_default_commits_overwrite_values(monkeypatch, tmp_path):
    spec = ProviderSpec("p", ApiFormat.OPENAI, "https://example.test", "key")
    builder = AgentConfigBuilder().env.env_vals({"A": "B"}).provider.providers([spec])

    def configure(cls, candidate):
        assert candidate.provider.providers() == {"p": spec}
        candidate.provider.providers({})
        candidate.harness.name(cls.name).harness.options({"enabled": True}).provider.model(model())

    monkeypatch.setattr(harness.OpenCodeHarnessFactory, "default", classmethod(configure))
    assert builder.harness.default(harness.OpenCodeHarnessFactory) is builder
    assert (builder.harness.name(), builder.harness.options(), builder.provider.model()) == ("opencode", {"enabled": True}, model())
    assert builder.env.env_vals() == {"A": "B"}
    assert builder.provider.providers() == {}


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
def test_gateway_discovery_and_verification(monkeypatch):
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
        assert request.get_header("User-agent") == "agentrig/0.1.0"
        assert timeout > 0
        return Response()

    monkeypatch.setattr(module, "urlopen", open_url)
    spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    discovered = ProviderConfigBuilder.getProvidedModelList(spec)
    assert discovered == (ModelSpec("vendor", ApiFormat.OPENAI, "m"),)
    assert ProviderConfigBuilder.verified(spec)
    assert ProviderConfigBuilder.verified(spec, model=discovered[0])
    selected = ModelSpec("vendor", ApiFormat.OPENAI, "m", ("high",), "high")
    assert ProviderConfigBuilder.verified(spec, model=selected)
    assert not ProviderConfigBuilder.verified(spec, model=ModelSpec("vendor", ApiFormat.OPENAI, "missing"))
    assert not ProviderConfigBuilder.verified(spec, model=ModelSpec("other", ApiFormat.OPENAI, "m"))
    assert not ProviderConfigBuilder.verified(spec, model=ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m"))
    with pytest.raises(TypeError):
        ProviderConfigBuilder.getProvidedModelList("vendor")
    with pytest.raises(TypeError):
        ProviderConfigBuilder.verified("vendor")

    def fail(request, timeout):
        raise HTTPError(request.full_url, 401, "secret", {}, None)
    monkeypatch.setattr(module, "urlopen", fail)
    with pytest.raises(RuntimeError) as error:
        ProviderConfigBuilder.getProvidedModelList(spec)
    assert "secret" not in str(error.value)


@pytest.mark.unit
def test_provider_discovery_try_efforts_best_effort(monkeypatch):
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

    openai_spec = ProviderSpec("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    discovered = ProviderConfigBuilder.getProvidedModelList(openai_spec, try_efforts=True)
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
    compat_discovered = ProviderConfigBuilder.getProvidedModelList(compat_spec, try_efforts=True)
    assert compat_discovered[0].efforts == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    assert {url for url, data in seen_requests if data is not None} == {"https://example.test/v1/chat/completions"}

    with pytest.raises(TypeError):
        ProviderConfigBuilder.getProvidedModelList(openai_spec, try_efforts="yes")


@pytest.mark.unit
def test_build_rejects_caller_and_owned_path_conflict(tmp_path, monkeypatch, factory):
    monkeypatch.setattr(EnvConfigBuilder, "HOME", tmp_path / "home")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", tmp_path / "home" / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", tmp_path / "home" / "cache")
    owned_dir = EnvConfigBuilder.HOME_CACHE / "test" / "agent-1"
    monkeypatch.setattr(
        factory,
        "getRequiredPaths",
        classmethod(lambda cls, env_vals, home_cache: (RequiredPath(owned_dir, True, True),)),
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
    models = ProviderConfigBuilder.getProvidedModelList(spec, try_efforts=True)
    assert [m.name for m in models] == ["m1"]
    assert len(seen_headers) == 2
    for _, headers in seen_headers:
        assert headers["authorization"] == "Bearer jwt-secret"
        assert headers["x-api-vkey"] == "vk-secret"
