from types import MappingProxyType

import pytest

from agentrig import AgentConfigBuilder, AgentResult, CliToolResult
from agentrig.harness import HarnessFactory, NativeHarnessFactory, OpenCodeHarnessFactory


pytestmark = pytest.mark.unit


@pytest.fixture
def cli_result():
    return CliToolResult("report")


def test_set_cli_tools_copies_mapping_and_replaces_results(cli_result):
    result = AgentResult()
    assert result.cli_tools == {}
    source = {cli_result.name: cli_result}

    assert result.setCliTools(MappingProxyType(source)) is result
    source.clear()
    assert result.cli_tools[cli_result.name] is cli_result

    result.setCliTools({})
    assert result.cli_tools == {}


@pytest.mark.parametrize(
    ("invalid_input", "key", "error"),
    [
        ("non-mapping", None, TypeError),
        ("key", 1, TypeError),
        ("key", "", ValueError),
        ("key", "wrong_name", ValueError),
        ("value", "invalid", TypeError),
    ],
)
def test_invalid_cli_tool_results_preserve_previous_mapping(cli_result, invalid_input, key, error):
    result = AgentResult().setCliTools({cli_result.name: cli_result})
    previous = result.cli_tools.copy()
    new_result = CliToolResult("new")
    candidate = {new_result.name: new_result}
    if invalid_input == "non-mapping":
        candidate = list(candidate.items())
    else:
        candidate[key] = cli_result if invalid_input == "key" else {}

    with pytest.raises(error):
        result.setCliTools(candidate)
    assert result.cli_tools == previous


def test_base_factory_does_not_grant_command_execution():
    builder = AgentConfigBuilder().harness.options({"allowedTools": ["run_command"]})
    assert HarnessFactory.canExecuteCommands(builder) is False


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, False),
        ({"allowedTools": []}, False),
        ({"allowedTools": ["run_command"]}, True),
        ({"allowedTools": "run_command"}, False),
        ({"allowedTools": {"run_command": True}}, False),
        ({"allowedTools": ["run_command", "unknown"]}, False),
        ({"allowedTools": ["run_command", True]}, False),
        ({"allowedTools": None}, False),
    ],
)
def test_native_requires_a_valid_tool_grant(options, expected):
    builder = AgentConfigBuilder().harness.name("native").harness.options(options)
    assert NativeHarnessFactory.canExecuteCommands(builder) is expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, False),
        ({"permissions": "deny"}, False),
        ({"permissions": "allow"}, True),
        ({"permissions": "ask"}, False),
        ({"permissions": ["allow"]}, False),
        ({"permissions": {"read": "allow"}}, False),
        ({"permissions": {"bash": "allow"}}, True),
        ({"permissions": {"bash": "deny"}}, False),
        ({"permissions": {"*": "allow"}}, True),
        ({"permissions": {"*": "allow", "bash": "deny"}}, False),
        ({"permissions": {"bash": "allow", "*": "deny"}}, False),
        ({"permissions": {"*": "allow", "bash": "ask"}}, False),
        ({"permissions": {"bash": "allow", "read": "invalid"}}, False),
        ({"permissions": {"bash": {"echo *": "allow"}}}, False),
        ({"permissions": {"*": "allow", "bash": {"echo *": "deny"}}}, False),
        ({"permissions": {"ba*": "allow", "bash": "deny"}}, False),
        ({"permissions": {"bash": "allow", "ba*": "deny"}}, False),
        ({"permissions": {"ba?h": "allow"}}, True),
        ({"permissions": {"b[ae]sh": "allow"}}, False),
    ],
)
def test_opencode_requires_global_bash_permission(options, expected):
    builder = AgentConfigBuilder().harness.name("opencode").harness.options(options)
    assert OpenCodeHarnessFactory.canExecuteCommands(builder) is expected
