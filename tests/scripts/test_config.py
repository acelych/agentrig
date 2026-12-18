from dataclasses import replace

import pytest

from agentrig import ApiFormat, EnvConfigBuilder, ModelSpec, ProviderConfigBuilder, ProviderSpec
from scripts import config


@pytest.fixture
def manager(tmp_path, monkeypatch):
    for field in ("HOME", "HOME_CONTEXTS", "HOME_CACHE"):
        monkeypatch.setattr(EnvConfigBuilder, field, getattr(EnvConfigBuilder, field))
    return config.ConfigManager(tmp_path / "home")


def _provider(name):
    api_format = ApiFormat.OPENAI_COMPATIBLE
    model = ModelSpec(name, api_format, "example-model")
    return ProviderSpec(name, api_format, "https://example.test/v1", "test-key", (model,))


@pytest.mark.integration
def test_library_edits_and_default_selection_keep_separate_state(manager, monkeypatch):
    alpha, beta = _provider("alpha"), _provider("beta")
    builder = manager.ensure_initialized()
    builder = manager.apply_patch(builder, {}, {
        "provider_config": {alpha.name: alpha, beta.name: beta},
        "default_model": alpha.models[0],
    })
    assert builder is not None

    builder, providers, _, error = manager.load()
    assert error is None
    assert list(providers.values()) == [alpha, beta]
    assert builder.provider.provider() == alpha

    choices = iter(("declared", beta.models[0]))
    monkeypatch.setattr(config, "select_one", lambda *args, **kwargs: next(choices))
    manager._set_default_model(builder, providers)
    assert builder.provider.provider() == alpha

    builder, providers, _, error = manager.load()
    assert error is None
    assert builder.provider.provider() == beta
    assert builder.provider.model() == beta.models[0]
    updated_beta = replace(beta, gateway="https://updated.example.test/v1")
    builder = manager.apply_patch(builder, providers, {"provider_config": {beta.name: updated_beta}})
    assert builder.provider.provider() == updated_beta
    assert providers[beta.name] == beta

    builder, providers, _, error = manager.load()
    assert error is None
    monkeypatch.setattr(config, "prompt_confirm", lambda *args, **kwargs: True)
    assert manager._delete_provider(builder, providers, alpha.name)
    builder, providers, _, error = manager.load()
    assert error is None
    assert list(providers.values()) == [updated_beta]
    assert builder.provider.provider() == updated_beta

    assert manager._delete_provider(builder, providers, beta.name)
    builder, providers, _, error = manager.load()
    assert error is None
    assert not providers
    assert builder.provider.provider() is None
    assert builder.provider.model() is None


@pytest.mark.integration
def test_native_default_cannot_be_rebound_by_same_named_library_entry(manager, monkeypatch, capsys):
    vendor = _provider("vendor")
    builder = manager.ensure_initialized()
    builder = manager.apply_patch(builder, {}, {"provider_config": {vendor.name: vendor}})
    assert builder is not None
    before = manager.config_file.read_bytes()

    builder, providers, _, error = manager.load()
    assert error is None
    factory = builder.harness.resolveFactory()
    monkeypatch.setattr(factory, "getProvidedModelList", staticmethod(lambda: vendor.models))
    choices = iter(("factory", vendor.models[0]))
    monkeypatch.setattr(config, "select_one", lambda *args, **kwargs: next(choices))
    manager._set_default_model(builder, providers)

    assert manager.config_file.read_bytes() == before
    assert "conflicts with provider_config" in capsys.readouterr().err


@pytest.mark.unit
def test_provider_menu_passes_selected_model_to_validate(manager, monkeypatch, capsys):
    vendor = _provider("vendor")
    monkeypatch.setattr(manager, "load", lambda: (object(), {vendor.name: vendor}, None, None))
    choices = iter(("validate", vendor.models[0], "back"))
    monkeypatch.setattr(config, "select_one", lambda *args, **kwargs: next(choices))
    calls = []

    def validate(spec, *, model):
        calls.append((spec, model))
        return False

    monkeypatch.setattr(ProviderConfigBuilder, "validate", staticmethod(validate))
    manager.flow_provider_detail(vendor.name)

    assert calls == [(vendor, vendor.models[0])]
    assert "was not found" in capsys.readouterr().out
