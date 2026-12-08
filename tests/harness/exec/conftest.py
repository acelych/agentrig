"""Configuration fixture for execution tests."""

import pytest

from agentrig.utils.config import AgentConfig, EnvConfig, HarnessConfig, ProviderConfig
from agentrig.utils.configbuilder import AgentConfigBuilder


@pytest.fixture
def config():
    def create(workspace, *, mode="host", paths=(), env_vals=None):
        home = workspace / "home"
        env = EnvConfig(workspace, paths, env_vals, mode, home=home,
                        home_contexts=home / "contexts", home_cache=home / "cache")
        builder = AgentConfigBuilder().harness.name("test")
        builder.env.workspace(workspace).env.paths(paths).env.env_vals({} if env_vals is None else env_vals).env.mode(mode)
        return AgentConfig(harness=HarnessConfig("test"), provider=ProviderConfig(), env=env, builder=builder)
    return create
