"""Integration checks for execution environment and sandbox boundaries."""

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from agentrig.exec import Execution

pytestmark = pytest.mark.integration


def test_host_environment_is_resident_and_overrides_are_local(tmp_path, monkeypatch, config):
    monkeypatch.setenv("EXEC_TEST_VALUE", "host")
    cfg = config(tmp_path, env_vals={"EXEC_TEST_VALUE": "initial"})
    execution = Execution(cfg)
    assert not any(hasattr(execution, name) for name in ("_env_vals", "env_vals", "setEnv", "updateEnv", "unsetEnv"))
    assert not hasattr(execution, "cfg") and not hasattr(execution, "active_process")
    snapshot = cfg.env.runtime_env_vals()
    cfg.env.setEnv("EXEC_TEST_VALUE", "resident")
    cfg.env.updateEnv({"EXEC_EXTRA": "yes"})
    code = "import os,json; print(json.dumps([os.getcwd(),os.getenv('EXEC_TEST_VALUE'),os.getenv('EXEC_EXTRA')]))"
    result = execution.execute([sys.executable, "-c", code], env={"EXEC_TEST_VALUE": "local"})
    assert result.status == "exited" and result.returncode == 0
    assert json.loads(result.stdout) == [str(tmp_path), "local", "yes"]
    assert snapshot["EXEC_TEST_VALUE"] == "initial"
    assert cfg.env.runtime_env_vals()["EXEC_TEST_VALUE"] == "resident"
    assert os.environ["EXEC_TEST_VALUE"] == "host"
    cfg.env.unsetEnv("EXEC_EXTRA")
    assert json.loads(execution.execute([sys.executable, "-c", code]).stdout) == [str(tmp_path), "resident", None]
    execution.close()


def test_host_does_not_check_whitelist(tmp_path, config):
    execution = Execution(config(tmp_path, paths=((tmp_path / "missing", False),)))
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()


def test_sandbox_command_uses_only_original_mounts(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    resource = tmp_path / "resource"
    resource.write_text("data")
    execution = Execution(config(tmp_path, mode="sandbox", paths=((resource, False),), env_vals={"HOME": "/provided"}))
    command = execution._command(["program"], execution._cfg.env.runtime_workspace, execution._cfg.env.runtime_paths)
    assert ["--bind", str(tmp_path), str(tmp_path)] == command[command.index("--bind"):][:3]
    assert ["--ro-bind", str(resource), str(resource)] == command[command.index("--ro-bind"):][:3]
    assert "--tmpfs" not in command and "/tmp" not in command
    assert dict(execution._cfg.env.runtime_env_vals()) == {"HOME": "/provided"}
    execution.close()


def test_sandbox_missing_backend_fails_closed(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    execution = Execution(config(tmp_path, mode="sandbox"))
    result = execution.execute(["anything"])
    assert result.status == "failed" and "bwrap" in result.error
    execution.close()


def test_sandbox_root_and_system_mounts_rejected(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    for path in (Path("/"), Path("/proc"), Path("/dev/null")):
        execution = Execution(config(tmp_path, mode="sandbox", paths=((path, False),)))
        assert execution.execute(["anything"]).status == "failed"
        execution.close()


def test_real_sandbox_boundary(tmp_path, config):
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap unavailable")
    executable = Path("/usr/bin/true")
    if not executable.exists():
        pytest.skip("sandbox probe executable unavailable")
    paths = tuple((Path(p), False) for p in ("/usr", "/lib", "/lib64") if Path(p).exists())
    execution = Execution(config(tmp_path, mode="sandbox", paths=paths))
    result = execution.execute([str(executable)], timeout=5)
    if result.status == "failed" and result.error and "bwrap:" in result.error:
        pytest.skip(f"bwrap unavailable: {result.error}")
    assert result.status == "exited" and result.returncode == 0, result.stderr
    execution.close()
