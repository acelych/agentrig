from abc import ABC, abstractmethod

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


def test_intermediate_abstract_tools_can_defer_metadata():
    class Intermediate(CliTool, ABC):
        def schema(self):
            return {}

        @abstractmethod
        def detail(self): ...

    class StillAbstract(Intermediate):
        pass

    with pytest.raises(TypeError):
        StillAbstract()
    with pytest.raises(TypeError):
        type("MissingMetadata", (StillAbstract,), {"detail": lambda _: None})

    class Concrete(StillAbstract):
        name = "valid-tool_2"
        desc = "Submit data"

        def detail(self):
            return 42

    assert Concrete().detail() == 42


@pytest.mark.parametrize("name", ["", 3])
def test_result_requires_nonempty_name(name):
    with pytest.raises(ValueError):
        CliToolResult(name)


def test_fetch_returns_shared_mutable_record():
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
    assert ReportTool().fetch(result) is record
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
def test_invalid_schema_fails_during_construction(schema):
    class Invalid(ReportTool):
        def schema(self):
            return schema

    with pytest.raises(ValueError):
        Invalid()


def test_query_projects_only_schema_nodes_and_preserves_business_validator_keys():
    class Nested(ReportTool):
        def schema(self):
            return {"properties": {"validator": {"const": {"validator": 1}, "validator": bool}},
                    "items": {"validator": bool}, "additionalProperties": {"validator": bool},
                    "enum": [{"validator": False}], "validator": bool}

    tool = Nested()
    assert tool.hookQuery() == {
        "name": "report", "desc": "Submit a report",
        "schema": {"properties": {"validator": {"const": {"validator": 1}}},
                   "items": {}, "additionalProperties": {}, "enum": [{"validator": False}]},
    }
