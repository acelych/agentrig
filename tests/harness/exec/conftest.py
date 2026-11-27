"""Target EnvConfig contract for execution tests during the config migration."""

import os
from pathlib import Path
import pytest

from agentrig.utils.config import AgentConfig


class TargetEnvConfig:
    def __init__(self, workspace, paths=(), env_vals=None, mode="host"):
        self.workspace = None
        self.paths = ()
        self.runtime_workspace = Path(workspace)
        self.runtime_paths = tuple(paths)
        self.mode = mode
        self.values = dict(os.environ) if mode == "host" else {}
        self.values.update(env_vals or {})

    def runtime_env_vals(self):
        return self.values.copy()

    def setEnv(self, key, value):
        self.values[key] = value

    def updateEnv(self, values):
        self.values.update(values)

    def unsetEnv(self, key):
        self.values.pop(key, None)


@pytest.fixture
def config():
    def create(workspace, *, mode="host", paths=(), env_vals=None):
        return AgentConfig._create(workspace, harness=None, provider_config=None,
            env=TargetEnvConfig(workspace, paths, env_vals, mode), model=None)
    return create
