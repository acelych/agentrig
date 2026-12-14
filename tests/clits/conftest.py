import pytest

from agentrig import AgentConfig, AgentConfigBuilder
from agentrig.utils import EnvConfig, HarnessConfig, ProviderConfig


@pytest.fixture
def cli_cfg(tmp_path):
    home = tmp_path / "home"
    builder = AgentConfigBuilder().env.workspace(tmp_path).harness.name("native")
    with AgentConfig(
        harness=HarnessConfig("native"),
        provider=ProviderConfig(),
        env=EnvConfig(workspace=tmp_path, home=home, home_contexts=home / "contexts", home_cache=home / "cache"),
        builder=builder,
    ) as cfg:
        yield cfg
