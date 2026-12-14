"""In-memory CLI tool declarations and the configuration file boundary."""

from queue import Queue

import pytest

from agentrig import AgentConfigBuilder, ApiFormat, CliTool, EnvConfigBuilder, Json, ModelSpec, ProviderSpec


class AbstractTool(CliTool):
    name = "report"
    desc = "Reports results"


class ReportTool(AbstractTool):
    def hookInit(self, *args, **kwargs):
        pytest.fail("Building configuration must not initialize a tool")

    def schema(self):
        pytest.fail("Building configuration must not evaluate a tool schema")


class DuplicateTool(ReportTool):
    pass


class ReviewTool(ReportTool):
    name = "review"


@pytest.mark.unit
def test_clits_registers_concrete_types_by_name_in_order():
    builder = AgentConfigBuilder()
    assert builder.clits.root is builder
    assert builder.clits.tools() == {}

    for invalid in (CliTool, AbstractTool, object.__new__(ReportTool), object, "report"):
        with pytest.raises(TypeError):
            builder.clits.add(invalid)
    assert builder.clits.add(ReviewTool).clits.add(ReportTool, "first") is builder
    with pytest.raises(ValueError):
        builder.clits.add(DuplicateTool, "replacement")
    assert list(builder.clits.tools()) == ["review", "report"]
    assert builder.clits.tools()["report"] == (ReportTool, ("first",), {})

    with pytest.raises(KeyError):
        builder.clits.remove("missing")
    assert builder.clits.remove("review").clits.add(ReviewTool) is builder
    assert list(builder.clits.tools()) == ["report", "review"]
    assert builder.clits.clear() is builder
    assert builder.clits.tools() == {}


@pytest.mark.unit
def test_clits_rejects_reserved_cfg_without_changing_declarations():
    inbox = Queue()
    builder = AgentConfigBuilder().clits.add(ReportTool, inbox, project="AgentRig")
    expected = {"report": (ReportTool, (inbox,), {"project": "AgentRig"})}
    assert builder.clits.tools() == expected

    for tool_type, value in ((ReviewTool, None), (ReportTool, object())):
        with pytest.raises(TypeError, match=r"\bcfg\b.*\breserved\b.*\bAgent\b"):
            builder.clits.add(tool_type, cfg=value)
        assert builder.clits.tools() == expected


@pytest.mark.unit
def test_clits_copies_declaration_containers_and_preserves_business_references(tmp_path):
    inbox = Queue()
    options = {"project": "AgentRig"}
    spec = ProviderSpec("test", ApiFormat.OPENAI_COMPATIBLE, "https://example.test/v1", "test-key")
    model = ModelSpec(spec.name, spec.api_format, "test-model")
    builder = (
        AgentConfigBuilder().env.workspace(tmp_path)
        .provider.providers([spec]).provider.model(model)
        .clits.add(ReportTool, inbox, options=options)
    )

    declarations = builder.clits.tools()
    declarations["report"][2]["options"] = {}
    declarations.clear()

    with builder.build() as cfg:
        copies = (
            builder, AgentConfigBuilder(builder), cfg.builder,
            AgentConfigBuilder(cfg), AgentConfigBuilder(cfg.builder),
        )
        assert not hasattr(cfg, "clits")
        for copy in copies:
            tool_type, args, kwargs = copy.clits.tools()["report"]
            assert tool_type is ReportTool
            assert args[0] is inbox
            assert kwargs["options"] is options

        for index, copy in enumerate(copies):
            copy.clits.remove("report")
            copy.clits.add(ReportTool, object())
            assert all(other.clits.tools()["report"][1][0] is inbox
                       for other in copies[index + 1:])


@pytest.mark.integration
def test_clits_stays_in_memory_across_blueprint_and_home_file_roundtrips(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
    inbox = Queue()
    builder = AgentConfigBuilder().clits.add(ReportTool, inbox).clits.add(ReviewTool, project="AgentRig")
    blueprint = tmp_path / "blueprint.json"
    with monkeypatch.context() as patch:
        patch.setattr(builder.clits, "tools", lambda: pytest.fail("File writes must not read declarations"))
        builder.save(blueprint)
        builder.writeHomeConfig()

    assert set(Json.readFile(blueprint)) == {"env", "harness", "provider_config", "model"}
    assert set(Json.readFile(home / "config.json")) == {
        "provider_config", "default_harness", "default_model", "default_options",
    }
    assert AgentConfigBuilder.load(blueprint).clits.tools() == {}
    assert AgentConfigBuilder.readHomeConfig().clits.tools() == {}
    assert AgentConfigBuilder.default().clits.tools() == {}
    assert builder.clits.tools()["report"][1][0] is inbox
    assert builder.clits.tools()["review"] == (ReviewTool, (), {"project": "AgentRig"})
