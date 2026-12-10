"""Integration checks for execution environment and sandbox boundaries."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agentrig import Status
from agentrig.exec import Execution

@pytest.mark.integration
def test_host_environment_is_resident_and_overrides_are_local(tmp_path, monkeypatch, config):
    monkeypatch.setenv("EXEC_TEST_VALUE", "host")
    cfg = config(tmp_path, env_vals={"EXEC_TEST_VALUE": "initial"})
    execution = Execution(cfg)
    assert not any(hasattr(execution, name) for name in ("_env_vals", "env_vals", "setEnv", "updateEnv", "unsetEnv"))
    assert execution.cfg is cfg and not hasattr(execution, "active_process")
    snapshot = cfg.env.getEnv()
    cfg.env.setEnv("EXEC_TEST_VALUE", "resident")
    cfg.env.updateEnv({"EXEC_EXTRA": "yes"})
    code = "import os,json; print(json.dumps([os.getcwd(),os.getenv('EXEC_TEST_VALUE'),os.getenv('EXEC_EXTRA')]))"
    result = execution.execute([sys.executable, "-c", code], env={"EXEC_TEST_VALUE": "local"})
    assert result.status is Status.SUCCEEDED and result.returncode == 0
    assert json.loads(result.stdout) == [str(tmp_path), "local", "yes"]
    assert snapshot["EXEC_TEST_VALUE"] == "initial"
    assert cfg.env.getEnv()["EXEC_TEST_VALUE"] == "resident"
    assert os.environ["EXEC_TEST_VALUE"] == "host"
    cfg.env.unsetEnv("EXEC_EXTRA")
    assert json.loads(execution.execute([sys.executable, "-c", code]).stdout) == [str(tmp_path), "resident", None]
    execution.close()


@pytest.mark.integration
def test_host_does_not_check_whitelist(tmp_path, config):
    execution = Execution(config(tmp_path, paths=((tmp_path / "missing", False),)))
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()


@pytest.mark.unit
def test_sandbox_command_uses_only_original_mounts(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    resource = tmp_path / "resource"
    resource.write_text("data")
    execution = Execution(config(tmp_path, mode="sandbox", paths=((resource, False),), env_vals={"HOME": "/provided"}))
    command = execution.buildCommand(["program"], execution.cfg.env.workspace, execution.cfg.env.paths)
    assert ["--bind", str(tmp_path), str(tmp_path)] == command[command.index("--bind"):][:3]
    assert ["--ro-bind", str(resource), str(resource)] == command[command.index("--ro-bind"):][:3]
    assert "--tmpfs" not in command and "/tmp" not in command
    assert dict(execution.cfg.env.getEnv()) == {"HOME": "/provided"}
    execution.close()


@pytest.mark.unit
def test_sandbox_missing_backend_fails_closed(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    execution = Execution(config(tmp_path, mode="sandbox"))
    result = execution.execute(["anything"])
    assert result.status is Status.FAILED and result.error
    execution.close()


@pytest.mark.unit
def test_sandbox_root_and_system_mounts_rejected(tmp_path, monkeypatch, config):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    for path in (Path("/"), Path("/proc"), Path("/dev/null")):
        execution = Execution(config(tmp_path, mode="sandbox", paths=((path, False),)))
        result = execution.execute(["anything"])
        assert result.status is Status.REJECTED and result.returncode is None and result.error
        execution.close()


@pytest.mark.integration
def test_real_sandbox_boundary(tmp_path, config):
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap unavailable")
    executable = Path("/usr/bin/python3")
    if not executable.exists():
        pytest.skip("sandbox probe executable unavailable")
    probe = subprocess.run([shutil.which("bwrap"), "--unshare-user", "--unshare-pid",
                            "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL",
                            "--ro-bind", "/", "/", "--", str(executable)],
                           capture_output=True, timeout=5)
    if probe.returncode != 0:
        pytest.skip("sandbox namespaces unavailable")
    readonly = tmp_path.parent / (tmp_path.name + "-readonly.txt")
    hidden = tmp_path.parent / (tmp_path.name + "-hidden.txt")
    readonly.write_text("visible", encoding="utf-8")
    hidden.write_text("secret", encoding="utf-8")
    paths = tuple((Path(p), False) for p in ("/usr", "/lib", "/lib64") if Path(p).exists()) + ((readonly, False),)
    execution = Execution(config(tmp_path, mode="sandbox", paths=paths))
    script = (
        "from pathlib import Path; "
        f"readonly=Path({str(readonly)!r}); hidden=Path({str(hidden)!r}); "
        "assert readonly.read_text() == 'visible'; assert not hidden.exists(); "
        "failed=False; "
        "\ntry: readonly.write_text('changed')"
        "\nexcept OSError: failed=True"
        "\nassert failed"
        "\nPath('created.txt').write_text('workspace')"
    )
    result = execution.execute([str(executable), "-c", script], timeout=5)
    assert result.status is Status.SUCCEEDED and result.returncode == 0, result.stderr
    assert readonly.read_text(encoding="utf-8") == "visible"
    assert hidden.read_text(encoding="utf-8") == "secret"
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "workspace"

    backend_failure = execution.execute(["/nonexistent-agentrig-sandbox-command"], timeout=5)
    assert backend_failure.status is Status.FAILED and backend_failure.returncode == 1
    assert backend_failure.error

    command_failure = execution.execute([str(executable), "-c",
        "import sys; print('bwrap: command diagnostic', file=sys.stderr); sys.exit(1)"], timeout=5)
    assert command_failure.status is Status.FAILED and command_failure.returncode == 1
    assert command_failure.error is None
    execution.close()
