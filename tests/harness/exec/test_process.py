"""Integration tests for real subprocess lifecycle."""

import sys
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from agentrig.exec import Execution

pytestmark = pytest.mark.integration


@pytest.fixture
def execution_for(config):
    return lambda path: Execution(config(path))


def test_output_exit_failure_and_timeout(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    result = execution.execute([sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(3)"], stdin="hello")
    assert (result.status, result.returncode, result.stdout.strip()) == ("exited", 3, "hello")
    assert execution.execute(["/nonexistent-execution-test"]).status == "failed"
    result = execution.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)
    assert result.status == "timed_out"
    result = execution.execute([
        sys.executable, "-c", "import os; os.write(1, b'\\xff')",
    ])
    assert result.status == "exited" and result.stdout == "\ufffd"
    execution.close()


def test_cancel_overlap_reset_and_close(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    results = []
    thread = Thread(target=lambda: results.append(execution.execute([sys.executable, "-c", "import time; time.sleep(30)"])))
    thread.start()
    deadline = monotonic() + 5
    while execution._active_process is None and monotonic() < deadline:
        sleep(0.01)
    assert execution._active_process is not None
    with pytest.raises(RuntimeError):
        execution.execute([sys.executable, "-c", "pass"])
    with pytest.raises(RuntimeError):
        execution.resetCancellation()
    execution.cancel()
    thread.join(5)
    assert not thread.is_alive() and results[0].status == "cancelled"
    assert execution.execute([sys.executable]).status == "cancelled"
    execution.resetCancellation()
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()
    execution.close()
    with pytest.raises(RuntimeError):
        execution.execute([sys.executable])


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_invalid_timeout(tmp_path, timeout, execution_for):
    execution = execution_for(tmp_path)
    with pytest.raises(ValueError):
        execution.execute([sys.executable], timeout=timeout)
    execution.close()


def test_invalid_env_is_atomic(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        execution.execute([sys.executable], env={"VALID": "yes", "INVALID": "\0"})
    execution.close()


def test_streams_arrive_before_exit_and_preserve_partial_and_invalid_utf8(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    received = Event()
    release = tmp_path / "release"
    stdout, stderr, results = [], [], []
    code = ("import os,time; from pathlib import Path; "
            "os.write(1,b'first\\n'); os.write(2,b'err\\n'); "
            f"p=Path({str(release)!r}); "
            "exec('while not p.exists():\\n time.sleep(.01)'); "
            "os.write(1,b'partial\\xff'); os.write(2,b'last')")
    def on_stdout(line):
        stdout.append(line)
        received.set()
    thread = Thread(target=lambda: results.append(execution.execute(
        [sys.executable, "-c", code], on_stdout=on_stdout, on_stderr=stderr.append)))
    thread.start()
    try:
        assert received.wait(5)
        assert thread.is_alive()
    finally:
        release.touch()
        thread.join(5)
        if thread.is_alive():
            execution.cancel()
            thread.join(5)
    assert not thread.is_alive()
    assert stdout == ["first\n", "partial\ufffd"]
    assert stderr == ["err\n", "last"]
    assert results[0].stdout == "".join(stdout)
    assert results[0].stderr == "".join(stderr)
    execution.close()


def test_callback_failure_terminates_and_reaps_child(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    def fail(line):
        raise ValueError("callback failed")
    result = execution.execute([sys.executable, "-c",
        "import os,time; os.write(1,b'hello\\n'); time.sleep(30)"], on_stdout=fail)
    assert result.status == "failed" and "callback failed" in result.error
    assert result.stdout == "hello\n" and result.returncode is not None
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()


def test_large_stdin_and_both_output_pipes_are_drained(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    data = "x" * 400000
    code = ("import os,sys; "
            "os.write(1,b'a'*200000); os.write(2,b'b'*200000); "
            "os.write(1,str(len(sys.stdin.read())).encode())")
    result = execution.execute([sys.executable, "-c", code], stdin=data, timeout=10)
    assert result.status == "exited" and result.returncode == 0
    assert result.stdout == "a" * 200000 + str(len(data))
    assert result.stderr == "b" * 200000
    execution.close()


def test_timeout_terminates_descendant_after_parent_exits(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    code = ("import subprocess,sys; "
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
            "print('parent exited', flush=True)")
    result = execution.execute([sys.executable, "-c", code], timeout=0.5)
    assert result.status == "timed_out"
    assert result.stdout == "parent exited\n"
    assert result.returncode is not None
    execution.close()


def test_base_exception_in_callback_reaps_child(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    def interrupt(line):
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        execution.execute([sys.executable, "-c",
            "import os,time; os.write(1,b'hello\\n'); time.sleep(30)"], on_stdout=interrupt)
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()
