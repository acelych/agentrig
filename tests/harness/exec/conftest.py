"""Configuration fixture for execution tests."""

import pytest

from agentrig.utils.config import AgentConfig, EnvConfig


@pytest.fixture
def config():
    def create(workspace, *, mode="host", paths=(), env_vals=None):
        home = workspace / "home"
        env = EnvConfig(workspace, paths, env_vals, mode, home=home,
                        home_contexts=home / "contexts", home_cache=home / "cache")
        return AgentConfig._create(harness=None, provider_config=None, env=env, model=None)
    return create
