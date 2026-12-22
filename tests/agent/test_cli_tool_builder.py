"""In-memory CLI tool declarations and the configuration file boundary."""

from queue import Queue

import pytest

from agentrig import AgentConfigBuilder, ApiFormat, CliTool, EnvConfigBuilder, Json, ModelSpec, ProviderSpec


class AbstractTool(CliTool):
    name = "report"
    desc = "Reports results"


class ReportTool(AbstractTool):
    def schema(self):
        return {"type": "object"}


class DuplicateTool(ReportTool):
    pass


class ReviewTool(ReportTool):
    name = "review"


@pytest.fixture
def configured_builder(tmp_path):
    spec = ProviderSpec("test", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "test-key")
    model = ModelSpec(spec.name, spec.api_format, "test-model")
    return AgentConfigBuilder().env.workspace(tmp_path).provider.provider(spec).provider.model(model)


@pytest.mark.unit
def test_clits_rejects_nonconcrete_tool_types(configured_builder):
    with configured_builder.build() as cfg:
        for invalid in (CliTool, AbstractTool, ReportTool(cfg), object, "report"):
            with pytest.raises(TypeError):
                configured_builder.clits.add(invalid)
    assert configured_builder.clits.tools() == {}


@pytest.mark.unit
def test_clits_rejects_duplicate_and_unknown_names_without_changing_declarations():
    builder = AgentConfigBuilder().clits.add(ReportTool, "first")
    with pytest.raises(ValueError):
        builder.clits.add(DuplicateTool, "replacement")
    with pytest.raises(KeyError):
        builder.clits.remove("missing")
    assert builder.clits.tools() == {"report": (ReportTool, ("first",), {})}


@pytest.mark.unit
def test_clits_rejects_reserved_cfg_without_changing_declarations():
    builder = AgentConfigBuilder().clits.add(ReportTool)
    with pytest.raises(TypeError, match=r"\bcfg\b"):
        builder.clits.add(ReviewTool, cfg=None)
    assert set(builder.clits.tools()) == {"report"}


@pytest.mark.unit
def test_clits_introspection_isolates_mutable_declaration_containers():
    inbox = Queue()
    builder = AgentConfigBuilder().clits.add(ReportTool, inbox, project="AgentRig")
    declarations = builder.clits.tools()
    declarations["report"][2]["project"] = "other"
    declarations.clear()
    assert builder.clits.tools() == {"report": (ReportTool, (inbox,), {"project": "AgentRig"})}


@pytest.mark.integration
def test_clits_derivation_isolates_declarations_and_shares_dependencies(configured_builder, monkeypatch, tmp_path):
    for name in ("HOME", "HOME_CONTEXTS", "HOME_CACHE"):
        monkeypatch.setattr(EnvConfigBuilder, name, getattr(EnvConfigBuilder, name))
    EnvConfigBuilder.home(tmp_path)
    configured_builder.harness.options({"allowedTools": ["run_command"]})
    inbox = Queue()
    options = {"project": "AgentRig"}
    builder = configured_builder.clits.add(ReportTool, inbox, options=options)

    with builder.build() as cfg:
        from_builder = AgentConfigBuilder(builder)
        from_config = AgentConfigBuilder(cfg)
        from_snapshot = AgentConfigBuilder(cfg.builder)
        builder.clits.clear()

        assert not builder.clits.tools()
        for derived in (from_builder, cfg.builder, from_config, from_snapshot):
            tool_type, args, kwargs = derived.clits.tools()["report"]
            assert tool_type is ReportTool
            assert args[0] is inbox
            assert kwargs["options"] is options

        from_config.clits.remove("report").clits.add(ReviewTool)
        assert set(from_config.clits.tools()) == {"review"}
        assert set(cfg.builder.clits.tools()) == {"report"}


@pytest.mark.integration
def test_clits_stays_in_memory_across_blueprint_and_home_file_roundtrips(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    inbox = Queue()
    builder = AgentConfigBuilder().clits.add(ReportTool, inbox).clits.add(ReviewTool, project="AgentRig")
    blueprint = tmp_path / "blueprint.json"
    builder.save(blueprint)
    builder.writeHomeConfig()

    for path in (blueprint, home / "config.json"):
        assert "clits" not in Json.readFile(path)
    assert not AgentConfigBuilder.load(blueprint).clits.tools()
    assert not AgentConfigBuilder.readHomeConfig().clits.tools()
    assert not AgentConfigBuilder.default().clits.tools()
    assert builder.clits.tools() == {
        "report": (ReportTool, (inbox,), {}),
        "review": (ReviewTool, (), {"project": "AgentRig"}),
    }


@pytest.mark.integration
def test_clits_build_accepts_explicit_inputs_without_sibling_coupling(tmp_path):
    import sys
    from pathlib import Path

    builder = AgentConfigBuilder().clits.add(ReportTool)
    cache = tmp_path / "cache"
    clits_cfg = builder.clits.build(mode="sandbox", env_vals={"PATH": "/usr/bin"}, home_cache=cache)
    socket_dir = clits_cfg.socket_dir
    try:
        assert socket_dir is not None
        assert socket_dir.parent == cache / "clits"
        assert socket_dir.is_dir()
        path_map = dict(clits_cfg.paths)
        assert path_map[socket_dir] is True
        assert path_map[Path("/bin/sh")] is False
        assert path_map[Path(sys.executable)] is False
        assert "/etc/resolv.conf" not in {str(p) for p in path_map}
    finally:
        clits_cfg.close()
    assert not socket_dir.exists()
