"""Zero-configuration live OpenCode test through the public ``agentrig`` API.

The builder is given only the project workspace and the OpenCode installation
assembler. Execution policy, native configuration and the session database come
from the host OpenCode installation; host authentication and sessions remain
native to OpenCode. The test verifies this zero-configuration host assembly path
and does not make always-on prompt assertions. Run explicitly with::

    AGENTRIG_LIVE=1 python -m pytest \
        tests_e2e/agent_live/test_agent_opencode_zero_config.py -q -s
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import answerText, assertCleanImport, describeTurns, preflight, runRound  # noqa: E402

from agentrig import Agent, AgentConfigBuilder, AgentContext, Status  # noqa: E402


pytestmark = [pytest.mark.e2e, pytest.mark.real_model]

REPO = Path(__file__).resolve().parents[2]


def test_agent_opencode_zero_config(tmp_path):
    preflight(requireSandbox=False)
    assertCleanImport(REPO)
    project = tmp_path / "project"
    project.mkdir()

    builder = AgentConfigBuilder().env.workspace(project)
    builder.harness.name("opencode")
    agent = Agent(builder)
    try:
        context = AgentContext()
        result = runRound(agent, context, "Reply with exactly PONG and nothing else.")

        assert result.status is Status.SUCCEEDED, (
            f"status={result.status.name.lower()} turns={describeTurns(result.turns)}"
        )
        assert "PONG" in answerText(result)
    finally:
        agent.close()
