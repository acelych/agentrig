"""Unit tests for configuration values, publication and factory discovery."""
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from agentrig.utils.config import (
    AgentConfigConflict, ApiFormat, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec,
)
from agentrig.utils.configbuilder import AgentConfigBuilder, ProviderConfigBuilder
import agentrig.harness as harness

pytestmark = pytest.mark.unit


@pytest.fixture
def factory(monkeypatch):
    class TestFactory(harness.HarnessFactory):
        name = "test"

        @classmethod
        def validate(cls, builder):
            assert builder.harness.name() == "test"

        @classmethod
        def getRequiredPaths(cls, env_vals):
            return ((Path("product"), False),)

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
    return {"vendor": {"api_format": "openai-compatible", "gateway": "https://example.test/v1",
                       "api_key": "secret", "models": [model().toJson()]}}


def test_model_roundtrip_and_effect_validation():
    selected = model().selectEffect("high")
    assert ModelSpec.fromJson(selected.toJson()) == selected
    assert selected.effect == "high" and model().effect is None
    with pytest.raises(ValueError):
        model().selectEffect("unknown")
    document = selected.toJson()
    del document["effect"]
    with pytest.raises(ValueError):
        ModelSpec.fromJson(document)
    with pytest.raises(ValueError):
        ModelSpec("vendor", "unknown", "m")


def test_provider_validation_and_frozen_values():
    spec = ProviderSpec(ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "secret", (model(),))
    providers = ProviderConfig({"vendor": spec})
    with pytest.raises(TypeError):
        providers.providers["other"] = spec
    with pytest.raises(ValueError):
        ProviderConfig({"other": spec})
    with pytest.raises(ValueError):
        ProviderSpec(ApiFormat.OPENAI_COMPATIBLE, "https://u:p@example.test", "secret")
    with pytest.raises(ValueError):
        ProviderSpec(ApiFormat.OPENAI_COMPATIBLE, "https://example.test", "secret", (model(), model()))
    options = {"nested": [1, {"enabled": True}]}
    frozen = HarnessConfig("test", options)
    options["nested"].append(2)
    assert len(frozen.options["nested"]) == 2
    with pytest.raises(TypeError):
        frozen.options["nested"][1]["enabled"] = False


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
    copied = AgentConfigBuilder(builder)
    assert copied.harness.name() == "other"
    assert copied.harness.options() == {"new": True}


@pytest.mark.parametrize("patch_options", ["omitted", None, {"new": [2]}])
def test_switching_published_harness_replaces_only_explicit_options(tmp_path, patch_options):
    created = AgentConfigBuilder.createFrom(tmp_path, {
        "provider_config": {}, "default_harness": "old", "default_options": {"old": [1]},
    })
    patch = {"default_harness": "new"}
    if patch_options != "omitted":
        patch["default_options"] = patch_options
    seen = []
    updated = AgentConfigBuilder.updateFrom(
        tmp_path, patch, expectedRevision=0,
        validateCandidate=lambda candidate: seen.append(candidate.harness.options()),
    )
    document = updated.publishedDocument()
    assert document["default_harness"] == "new"
    assert document["revision"] == 1
    if patch_options == "omitted":
        assert "default_options" not in document
    else:
        assert document["default_options"] == patch_options
    expected = patch_options if isinstance(patch_options, dict) else {}
    assert seen == [expected]
    assert updated.harness.options() == expected
    assert AgentConfigBuilder.loadFrom(tmp_path).harness.options() == expected
    assert created.publishedDocument()["default_options"] == {"old": [1]}


@pytest.mark.parametrize("original,requested", [(None, "native"), ("native", None), (None, None), ("native", "native")])
@pytest.mark.parametrize("omit_original", [False, True])
def test_effective_native_noop_preserves_published_options(tmp_path, original, requested, omit_original):
    sections = {"provider_config": {}, "default_options": {"native": True}}
    if not omit_original:
        sections["default_harness"] = original
    AgentConfigBuilder.createFrom(tmp_path, sections)
    updated = AgentConfigBuilder.updateFrom(tmp_path, {"default_harness": requested}, expectedRevision=0)
    assert updated.publishedDocument()["default_harness"] == requested
    assert updated.publishedDocument()["default_options"] == {"native": True}
    assert updated.harness.options() == {"native": True}


def test_factory_build_and_derivation(factory):
    builder = AgentConfigBuilder().harness.name("test").env.paths((("caller", True),))
    builder.env.env_vals({"A": "one"})
    cfg = builder.build()
    assert cfg.env.runtime_paths == ((Path("caller"), True), (Path("product"), False))
    assert cfg.env.paths == ((Path("caller"), True),)
    assert cfg.env.workspace is None and cfg.env.runtime_workspace.is_dir()
    cfg.env.setEnv("A", "runtime")
    derived = cfg.toBuilder()
    assert derived.env.paths() == cfg.env.paths
    assert derived.env.workspace() is None
    assert derived.env.env_vals() == {"A": "one"}
    assert derived.revision is None
    assert derived.publishedDocument() is None
    assert not hasattr(cfg.harness, "impl")
    cfg.close()


def test_standalone_config_context_closes_workspace_on_exception(factory):
    with pytest.raises(ValueError, match="body error"):
        with AgentConfigBuilder().harness.name("test").build() as cfg:
            workspace = cfg.env.runtime_workspace
            assert workspace.is_dir()
            raise ValueError("body error")
    assert not workspace.exists()
    cfg.close()
    with pytest.raises(RuntimeError, match="closed"):
        cfg.env.runtime_workspace
    with pytest.raises(RuntimeError, match="closed"):
        with cfg:
            pass


def test_standalone_config_close_preserves_caller_workspace(factory, tmp_path):
    cfg = AgentConfigBuilder().harness.name("test").env.workspace(tmp_path).build()
    cfg.close()
    cfg.close()
    assert tmp_path.is_dir()
    with pytest.raises(RuntimeError, match="closed"):
        cfg.env.runtime_workspace


def test_standalone_config_close_can_retry_after_workspace_release_fails(factory, monkeypatch):
    import agentrig.utils.config as module

    cfg = AgentConfigBuilder().harness.name("test").build()
    workspace = cfg.env.runtime_workspace
    original = module.shutil.rmtree
    def fail(path):
        raise OSError("release failed")
    monkeypatch.setattr(module.shutil, "rmtree", fail)
    with pytest.raises(OSError, match="release failed"):
        cfg.close()
    assert cfg.env.runtime_workspace == workspace
    assert cfg.env.owns_workspace
    monkeypatch.setattr(module.shutil, "rmtree", original)
    cfg.close()
    assert not workspace.exists()
    with pytest.raises(RuntimeError, match="closed"):
        cfg.env.runtime_workspace


def test_factory_duplicate_and_conflicting_paths(factory, monkeypatch):
    builder = AgentConfigBuilder().harness.name("test")
    builder.env.paths((("product", True),))
    with pytest.raises(ValueError, match="Conflicting"):
        builder.build()
    monkeypatch.setattr(harness, "Alias", factory, raising=False)
    monkeypatch.setattr(harness, "__all__", ["TestFactory", "Alias"])
    with pytest.raises(ValueError, match="found 2"):
        builder.harness.factory()
    monkeypatch.setattr(harness, "__all__", [])
    with pytest.raises(ValueError, match="found 0"):
        builder.harness.factory()


def test_publication_and_revision(tmp_path):
    original = AgentConfigBuilder.createFrom(tmp_path, {"provider_config": provider_document()})
    assert original.revision == 0
    loaded = AgentConfigBuilder.loadFrom(tmp_path)
    assert loaded.provider.providers()["vendor"].models == (model(),)
    assert loaded.harness.name() == "native"
    assert set(json.loads((tmp_path / "config.json").read_text())) == {"provider_config", "revision"}
    saved = loaded.saveTo(expectedRevision=0)
    assert saved.revision == 1 and loaded.revision == 0
    with pytest.raises(AgentConfigConflict):
        loaded.saveTo(expectedRevision=0)
    updated = AgentConfigBuilder.updateFrom(tmp_path, {"provider_config": {"vendor": None}}, expectedRevision=1)
    assert updated.revision == 2 and not updated.provider.providers()
    assert not (tmp_path / "models.json").exists()


def test_published_document_is_detached_from_edits_copies_and_publication(tmp_path):
    assert AgentConfigBuilder().publishedDocument() is None
    created = AgentConfigBuilder.createFrom(tmp_path, {"provider_config": {}, "default_harness": None, "default_options": {"nested": [1]}})
    loaded = AgentConfigBuilder.loadFrom(tmp_path)
    assert loaded.publishedDocument() == created.publishedDocument()
    assert loaded.publishedDocument()["revision"] == loaded.revision == 0
    snapshot = created.publishedDocument()
    snapshot["default_options"]["nested"].append(2)
    derived = AgentConfigBuilder(created)
    derived.harness.options({"different": True})
    assert derived.revision is None
    assert derived.publishedDocument() is None
    assert AgentConfigBuilder(loaded).publishedDocument() is None
    assert created.publishedDocument()["default_options"] == {"nested": [1]}
    assert "default_model" not in created.publishedDocument()
    updated = AgentConfigBuilder.updateFrom(tmp_path, {"default_model": None}, expectedRevision=0)
    assert updated.publishedDocument()["default_model"] is None
    assert updated.publishedDocument()["revision"] == updated.revision == 1
    assert "default_model" not in created.publishedDocument()
    saved = derived.saveTo(tmp_path, expectedRevision=1)
    assert saved.publishedDocument()["default_options"] == {"different": True}
    assert saved.publishedDocument()["revision"] == saved.revision == 2
    assert derived.publishedDocument() is None


def test_candidate_is_read_only_and_publication_does_not_need_factory(tmp_path):
    def mutate(candidate):
        candidate.harness.name("changed")
    with pytest.raises(ValueError, match="must not modify"):
        AgentConfigBuilder.createFrom(tmp_path, {"provider_config": {}}, validateCandidate=mutate)
    assert not (tmp_path / "config.json").exists()
    AgentConfigBuilder.createFrom(tmp_path, {"provider_config": {}}, validateCandidate=lambda candidate: AgentConfigBuilder(candidate).harness.name("other"))


def test_publication_snapshots_defaults_before_callback(tmp_path):
    sections = {"provider_config": {}, "default_harness": None, "default_options": {"nested": [1]}}

    def mutate_create_input(candidate):
        sections["default_options"]["nested"].append(2)
        sections["default_harness"] = ""

    AgentConfigBuilder.createFrom(tmp_path, sections, validateCandidate=mutate_create_input)
    document = json.loads((tmp_path / "config.json").read_text())
    assert document["default_harness"] is None
    assert document["default_options"] == {"nested": [1]}
    assert "default_model" not in document
    patch = {"default_options": {"nested": [3]}, "default_model": None}

    def mutate_update_input(candidate):
        patch["default_options"]["nested"].append(4)
        patch["default_model"] = {"invalid": True}

    AgentConfigBuilder.updateFrom(tmp_path, patch, expectedRevision=0, validateCandidate=mutate_update_input)
    document = json.loads((tmp_path / "config.json").read_text())
    assert document["default_options"] == {"nested": [3]}
    assert document["default_model"] is None and document["default_harness"] is None
    assert AgentConfigBuilder.loadFrom(tmp_path).revision == 1


def test_load_rejects_legacy_and_duplicate_json(tmp_path):
    target = tmp_path / "config.json"
    target.write_text('{"provider_config": {}, "revision": 0, "revision": 1}')
    with pytest.raises(ValueError, match="Duplicate"):
        AgentConfigBuilder.loadFrom(tmp_path)
    target.write_text(json.dumps({"provider_config": {"p": {"gateway": "https://example.test", "api_key": "x"}}, "revision": 0}))
    with pytest.raises(ValueError):
        AgentConfigBuilder.loadFrom(tmp_path)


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
    args = ("vendor", ApiFormat.OPENAI, "https://example.test/v1", "secret")
    discovered = ProviderConfigBuilder.getProvidedModelList(*args)
    assert discovered == (ModelSpec("vendor", ApiFormat.OPENAI, "m"),)
    assert ProviderConfigBuilder.verified(*args, model=discovered[0])
    selected = ModelSpec("vendor", ApiFormat.OPENAI, "m", ("high",), "high")
    assert ProviderConfigBuilder.verified(*args, model=selected)
    assert not ProviderConfigBuilder.verified(*args, model=ModelSpec("vendor", ApiFormat.OPENAI, "missing"))
    assert not ProviderConfigBuilder.verified(*args, model=ModelSpec("other", ApiFormat.OPENAI, "m"))
    assert not ProviderConfigBuilder.verified(*args, model=ModelSpec("vendor", ApiFormat.OPENAI_COMPATIBLE, "m"))

    def fail(request, timeout):
        raise HTTPError(request.full_url, 401, "secret", {}, None)
    monkeypatch.setattr(module, "urlopen", fail)
    with pytest.raises(RuntimeError) as error:
        ProviderConfigBuilder.getProvidedModelList(*args)
    assert "secret" not in str(error.value)
