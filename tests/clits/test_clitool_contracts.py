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


def test_clitool_hooks_configure_and_validate_allow_commands():
    class Sample(CliTool):
        name = "sample"
        desc = "Sample tool"

        def schema(self):
            return {"type": "object"}

    builder = AgentConfigBuilder()
    assert builder.harness.allow_commands() is None
    builder.clits.add(Sample)
    assert builder.harness.allow_commands() is True
    builder.clits.validate()

    builder.harness.allow_commands(False)
    with pytest.raises(ValueError, match="allow_commands=True"):
        builder.clits.validate()

    builder.harness.allow_commands(None)
    with pytest.raises(ValueError, match="allow_commands=True"):
        builder.clits.validate()

    denied = AgentConfigBuilder().harness.allow_commands(False)
    with pytest.raises(ValueError, match="explicitly False"):
        denied.clits.add(Sample)
    assert denied.clits.tools() == {}


def test_memrecall_hooks_configure_and_validate_auto_compact(tmp_path):
    from agentrig.clits.examples.memrecall.tool import MemoryRecallTool

    builder = AgentConfigBuilder()
    builder.clits.add(MemoryRecallTool, tmp_path / "memories")
    assert builder.harness.allow_commands() is True
    assert builder.harness.auto_compact() is False
    builder.clits.validate()

    builder.harness.auto_compact(True)
    with pytest.raises(ValueError, match="auto_compact=False"):
        builder.clits.validate()

    conflict = AgentConfigBuilder().harness.auto_compact(True)
    with pytest.raises(ValueError, match="explicitly True"):
        conflict.clits.add(MemoryRecallTool, tmp_path / "memories")
    assert conflict.clits.tools() == {}
