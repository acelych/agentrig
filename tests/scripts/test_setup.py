from subprocess import CompletedProcess

import pytest

from scripts import setup


@pytest.mark.unit
@pytest.mark.parametrize("has_setuptools,exit_code", [(False, 0), (True, 0), (True, 1)])
def test_install_validates_target_interpreter_after_success(monkeypatch, tmp_path, has_setuptools, exit_code):
    python = setup.TargetPython("target-python", "3.11.0")
    monkeypatch.setattr(setup, "repo_version", lambda executable: "0.2.2")
    monkeypatch.setattr(setup, "git_describe_dir", lambda root: "test-version")
    monkeypatch.setattr(setup, "has_setuptools", lambda executable: has_setuptools)
    monkeypatch.setattr(setup, "build_local_wheel", lambda *args: tmp_path / "agentrig.whl")
    monkeypatch.setattr(setup, "record_git_describe_metadata", lambda *args: None)
    monkeypatch.setattr(setup.subprocess, "run", lambda cmd: CompletedProcess(cmd, exit_code))

    def probe(executable, code):
        assert exit_code == 0 and executable == python.executable
        return CompletedProcess([executable], 1, stderr="missing transport.py")

    monkeypatch.setattr(setup, "_run_py", probe)
    expected = "install failed with exit code 1" if exit_code else "validation failed: missing transport.py"
    with pytest.raises(setup.SetupError, match=expected):
        setup.run_pip_install(python, "pip", force_reinstall=False, editable=False, with_test=False)
