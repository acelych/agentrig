from abc import ABC, abstractmethod
from types import MappingProxyType

import pytest

from agentrig import AgentResult, CliTool, CliToolResult
from agentrig.utils.misc import Status


pytestmark = pytest.mark.unit


class ReportTool(CliTool):
    name = "report"
    desc = "Submit a report"

    def schema(self):
        return {}


@pytest.mark.parametrize("fields", [
    {"name": "report"}, {"desc": "Submit"}, {"name": "", "desc": "Submit"},
    {"name": "3report", "desc": "Submit"}, {"name": "bad name", "desc": "Submit"},
    {"name": "report\n", "desc": "Submit"}, {"name": "report", "desc": "  "},
])
def test_concrete_tool_needs_valid_class_metadata(fields):
    for bases in ((CliTool,), (CliTool, ABC)):
        with pytest.raises(TypeError):
            type("InvalidTool", bases, {"schema": lambda _: {}, **fields})


def test_intermediate_abstract_tools_can_defer_metadata(cli_cfg):
    class Intermediate(CliTool, ABC):
        def schema(self):
            return {}

        @abstractmethod
        def detail(self): ...

    class StillAbstract(Intermediate):
        pass

    with pytest.raises(TypeError):
        StillAbstract(cli_cfg)
    with pytest.raises(TypeError):
        type("MissingMetadata", (StillAbstract,), {"detail": lambda _: None})

    class Concrete(StillAbstract):
        name = "valid-tool_2"
        desc = "Submit data"

        def detail(self):
            return 42

    assert Concrete(cli_cfg).detail() == 42


@pytest.mark.parametrize("name", ["", 3])
def test_result_requires_nonempty_name(name):
    with pytest.raises(ValueError):
        CliToolResult(name)


def test_fetch_returns_shared_mutable_record(cli_cfg):
    record = CliToolResult("report")
    other = CliToolResult("other")
    assert (record.name, record.status, record.calls, record.answers, record.errors) == (
        "report", Status.PENDING, 0, [], [],
    )
    result = AgentResult()
    with pytest.raises(KeyError):
        ReportTool.fetch(result)
    with pytest.raises(TypeError):
        ReportTool.fetch({"report": record})
    with result._condition:
        result.clits.update(report=record, other=other)
        result._condition.notify_all()
    assert ReportTool.fetch(result) is record
    assert ReportTool(cli_cfg).fetch(result) is record
    record.calls = 1
    record.answers.append({"done": True})
    record.errors.append("test diagnostic")
    assert ReportTool.fetch(result).calls == 1
    assert other.answers == other.errors == []


@pytest.mark.parametrize("schema", [
    [], {"require": []}, {"type": "any"}, {"type": ["null", "null"]}, {"type": []},
    {"properties": []}, {"properties": {1: {}}}, {"properties": {"p": {"pattern": "x"}}},
    {"required": "x"}, {"required": ["x", "x"]}, {"required": [1]},
    {"additionalProperties": 1}, {"items": [{}]}, {"enum": []}, {"enum": [object()]},
    {"const": {1: "key"}}, {"minimum": True}, {"maximum": float("nan")},
    {"minLength": False}, {"maxLength": 1.5}, {"minItems": -1}, {"maxItems": "3"},
    {"description": None}, {"title": 3}, {"validator": False},
])
def test_invalid_schema_fails_during_construction(cli_cfg, schema):
    class Invalid(ReportTool):
        def schema(self):
            return schema

    with pytest.raises(ValueError):
        Invalid(cli_cfg)


def test_query_projects_only_schema_nodes_and_preserves_business_validator_keys(cli_cfg):
    class Nested(ReportTool):
        def schema(self):
            return {"properties": {"validator": {"const": {"validator": 1}, "validator": bool}},
                    "items": {"validator": bool}, "additionalProperties": {"validator": bool},
                    "enum": [{"validator": False}], "validator": bool}

    tool = Nested(cli_cfg)
    assert tool.hookQuery() == {
        "name": "report", "desc": "Submit a report",
        "schema": {"properties": {"validator": {"const": {"validator": 1}}},
                   "items": {}, "additionalProperties": {}, "enum": [{"validator": False}]},
    }


def test_query_normalizes_and_isolates_nested_json_schema_values(cli_cfg):
    items = [1]
    schema = {"enum": [{"value": MappingProxyType({"items": items})}]}

    class Nested(ReportTool):
        def schema(self):
            return schema

    tool = Nested(cli_cfg)
    value = tool.hookQuery()["schema"]["enum"][0]["value"]
    assert type(value) is dict
    value["items"].append(2)
    assert items == [1]


def test_schema_rejects_cyclic_json_const(cli_cfg):
    value = []
    value.append(value)

    class Cyclic(ReportTool):
        def schema(self):
            return {"const": value}

    with pytest.raises(ValueError, match="Circular"):
        Cyclic(cli_cfg)
