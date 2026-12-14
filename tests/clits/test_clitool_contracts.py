import pytest

from agentrig import AgentConfigBuilder, CliTool
from agentrig.harness import HarnessFactory, NativeHarnessFactory, OpenCodeHarnessFactory


pytestmark = pytest.mark.unit


def test_init_hook_receives_business_arguments_and_configuration_before_schema_validation(cli_cfg):
    submissions = []

    class Report(CliTool):
        name = "report"
        desc = "Submit a workspace file"

        def hookInit(self, inbox, *, filename):
            with pytest.raises(RuntimeError, match="no round"):
                self.stop()
            self.inbox = inbox
            self.target = self.cfg.env.workspace / filename

        def schema(self):
            return {"const": str(self.target)}

    tool = Report(cli_cfg, submissions, filename="report.json")
    assert tool.cfg is cli_cfg
    assert tool.inbox is submissions
    assert tool.hookQuery()["schema"] == {"const": str(cli_cfg.env.workspace / "report.json")}


def test_default_init_hook_rejects_unexpected_arguments(cli_cfg):
    class Report(CliTool):
        name = "report"
        desc = "Submit a report"

        def schema(self):
            return {}

    assert Report(cli_cfg).cfg is cli_cfg
    with pytest.raises(TypeError):
        Report(cli_cfg, object())
    with pytest.raises(TypeError):
        Report(cli_cfg, extra=object())
    with pytest.raises(TypeError):
        Report()
    with pytest.raises(TypeError, match="AgentConfig"):
        Report(object())


def test_failed_init_propagates_without_evaluating_schema(cli_cfg):
    failure = ValueError("business initialization failed")

    class Report(CliTool):
        name = "report"
        desc = "Submit a report"

        def hookInit(self):
            raise failure

        def schema(self):
            pytest.fail("schema evaluated after failed initialization")

    with pytest.raises(ValueError) as error:
        Report(cli_cfg)
    assert error.value is failure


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
