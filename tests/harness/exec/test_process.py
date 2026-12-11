"""Integration tests for real subprocess lifecycle."""

from concurrent.futures import ThreadPoolExecutor
import os
import signal
import socket
import sys
from threading import Event, Thread, get_ident

import pytest

from agentrig import Agent, AgentConfigBuilder, ApiFormat, ModelSpec, ProviderSpec, Status
from agentrig.exec import Execution

pytestmark = pytest.mark.integration


@pytest.fixture
def execution_for(config):
    return lambda path: Execution(config(path))


def test_output_exit_failure_and_timeout(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    result = execution.execute([sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(3)"], stdin="hello")
    assert result.status is Status.FAILED and result.returncode == 3 and result.error is None
    assert result.stdout.strip() == "hello"
    result = execution.execute(["/nonexistent-execution-test"])
    assert result.status is Status.FAILED and result.returncode is None and result.error
    result = execution.execute([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)
    assert result.status is Status.TIMEOUT and result.error
    result = execution.execute([
        sys.executable, "-c", "import os; os.write(1, b'\\xff')",
    ])
    assert result.status is Status.SUCCEEDED and result.stdout == "\ufffd"
    execution.close()


def test_cancel_overlap_reset_and_close(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    results = []
    started = Event()
    thread = Thread(target=lambda: results.append(execution.execute(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
        on_stdout=lambda line: started.set())))
    thread.start()
    try:
        assert started.wait(5)
        with pytest.raises(RuntimeError):
            execution.execute([sys.executable, "-c", "pass"])
        with pytest.raises(RuntimeError):
            execution.resetCancellation()
    finally:
        execution.cancel()
        thread.join(5)
    assert not thread.is_alive() and results[0].status is Status.CANCELLED
    assert results[0].returncode is not None and results[0].error is None
    assert execution.execute([sys.executable]).status is Status.CANCELLED
    execution.resetCancellation()
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()
    execution.close()
    with pytest.raises(RuntimeError):
        execution.execute([sys.executable])


def test_cleanup_preserves_cancellation_and_ordinary_commands_remain_blocked(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    command = [sys.executable, "-c", "print('exported')"]
    execution.cancel()
    observed = []
    try:
        result = execution.execute(command, timeout=5, cleanup=True,
                                   on_stdout=lambda _: observed.append(execution.cancellationRequested()))
        assert result.status is Status.SUCCEEDED and result.stdout == "exported\n"
        assert observed == [True]
        assert execution.waitForCancellation(0)
        blocked = execution.execute(command)
        assert blocked.status is Status.CANCELLED and blocked.returncode is None
        assert blocked.stdout == ""
        execution.resetCancellation()
        assert not execution.cancellationRequested()
        assert execution.execute(command).status is Status.SUCCEEDED
    finally:
        execution.close()


@pytest.mark.parametrize("interrupt", ["cancel", "close"])
def test_cleanup_is_interrupted_by_a_new_request(tmp_path, execution_for, interrupt):
    execution = execution_for(tmp_path)
    execution.cancel()
    ready = Event()
    command = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"]
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            running = workers.submit(execution.execute, command, timeout=8, cleanup=True,
                                     on_stdout=lambda _: ready.set())
            assert ready.wait(3)
            assert execution.cancellationRequested()
            workers.submit(getattr(execution, interrupt)).result(timeout=3)
            result = running.result(timeout=3)
            assert result.status is Status.CANCELLED and result.returncode == -signal.SIGTERM
            assert execution.cancellationRequested()
    finally:
        execution.close()


def test_cleanup_honors_timeout_after_cancellation(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    try:
        execution.cancel()
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        result = execution.execute(command, timeout=0.1, cleanup=True)
        assert result.status is Status.TIMEOUT and result.returncode is not None
        assert execution.cancellationRequested()
    finally:
        execution.close()


@pytest.mark.parametrize("timeout", [None, 0, -1, True, float("inf"), float("nan"), "1"])
def test_cleanup_requires_a_finite_positive_timeout(tmp_path, timeout, execution_for):
    execution = execution_for(tmp_path)
    try:
        execution.cancel()
        with pytest.raises(ValueError, match="timeout"):
            execution.execute([sys.executable, "-c", "pass"], timeout=timeout, cleanup=True)
        assert execution.cancellationRequested()
    finally:
        execution.close()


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
    assert result.status is Status.FAILED and result.error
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
    assert result.status is Status.SUCCEEDED and result.returncode == 0
    assert result.stdout == "a" * 200000 + str(len(data))
    assert result.stderr == "b" * 200000
    execution.close()


def test_timeout_terminates_descendant_after_parent_exits(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    code = ("import subprocess,sys; "
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
            "print('parent exited', flush=True)")
    result = execution.execute([sys.executable, "-c", code], timeout=0.5)
    assert result.status is Status.TIMEOUT
    assert result.stdout == "parent exited\n"
    assert result.returncode is not None
    execution.close()


@pytest.mark.parametrize("exit_code", [0, 7, -signal.SIGTERM])
def test_cancellation_during_output_delivery_preserves_natural_exit(tmp_path, execution_for, exit_code):
    execution = execution_for(tmp_path)

    def cancel_after_exit(line):
        try:
            os.waitid(os.P_PID, int(line), os.WEXITED | os.WNOWAIT)
        except ChildProcessError:
            pass  # Execution already observed and reaped the process.
        execution.cancel()

    code = "import os,signal,sys; print(os.getpid(), flush=True); "
    code += "os.kill(os.getpid(), signal.SIGTERM)" if exit_code < 0 else f"sys.exit({exit_code})"
    result = execution.execute([sys.executable, "-c", code], on_stdout=cancel_after_exit)
    assert result.status is (Status.SUCCEEDED if exit_code == 0 else Status.FAILED)
    assert result.returncode == exit_code and result.error is None
    execution.close()


def test_timeout_is_preserved_when_cancellation_arrives_during_drain(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    code = ("import signal,sys,time; "
            "signal.signal(signal.SIGTERM, lambda *_: (print('terminated', flush=True), sys.exit(0))); "
            "time.sleep(30)")
    result = execution.execute([sys.executable, "-c", code], timeout=0.5,
                               on_stdout=lambda _: execution.cancel())
    assert execution.cancellationRequested()
    assert result.status is Status.TIMEOUT and result.returncode == 0 and result.error
    execution.close()


def test_cancel_terminates_child_while_output_callback_is_blocked(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    entered, exited = Event(), Event()
    results, pids = [], []

    def wait_for_child(line):
        pids.append(int(line))
        entered.set()
        try:
            os.waitid(os.P_PID, int(line), os.WEXITED | os.WNOWAIT)
        except ChildProcessError:
            pass
        exited.set()

    command = [sys.executable, "-c", "import os,time; print(os.getpid(), flush=True); time.sleep(5)"]
    worker = Thread(target=lambda: results.append(execution.execute(command, on_stdout=wait_for_child)))
    worker.start()
    try:
        assert entered.wait(3)
        execution.cancel()
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)
        assert exited.wait(3)
    finally:
        worker.join(6)
        execution.close()
    assert not worker.is_alive() and results[0].status is Status.CANCELLED


def test_cancel_terminates_descendant_before_returning(tmp_path, execution_for, monkeypatch):
    execution = execution_for(tmp_path)
    release_monitor = Event()
    caller = get_ident()
    killpg = os.killpg

    def hold_monitor_escalation(group, sig):
        if sig == signal.SIGKILL and get_ident() != caller:
            release_monitor.wait(5)
        killpg(group, sig)

    monkeypatch.setattr(os, "killpg", hold_monitor_escalation)
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as workers:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        child = ("import signal, socket, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"conn = socket.create_connection({listener.getsockname()!r}); time.sleep(30)")
        parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
        running = workers.submit(execution.execute, [sys.executable, "-c", parent], timeout=6)
        try:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(1)
                execution.cancel()
                assert connection.recv(1) == b""
        finally:
            release_monitor.set()
        result = running.result(timeout=3)
        assert result.status is Status.CANCELLED and result.returncode == -signal.SIGTERM
    execution.close()


def test_agent_close_waits_for_public_execution_before_releasing_workspace():
    model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "test")
    provider = ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "http://127.0.0.1", "unused", (model,))
    builder = AgentConfigBuilder().provider.providers([provider]).provider.model(model)
    agent = Agent(builder)
    execution, workspace = agent.exe, agent.cfg.env.workspace
    entered, release = Event(), Event()

    def hold_output(_):
        entered.set()
        assert release.wait(5)
        assert workspace.is_dir()

    command = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"]
    with agent, ThreadPoolExecutor(max_workers=2) as workers:
        running = workers.submit(execution.execute, command, timeout=6, on_stdout=hold_output)
        try:
            assert entered.wait(3)
            closing = workers.submit(agent.close)
            assert execution.waitForCancellation(3)
            with pytest.raises(TimeoutError):
                closing.result(timeout=0.15)
            assert workspace.is_dir()
        finally:
            release.set()
        result = running.result(timeout=3)
        closing.result(timeout=3)
        assert result.status is Status.CANCELLED and result.returncode == -signal.SIGTERM
        assert not workspace.exists()


def test_public_execution_callback_cannot_close_itself():
    model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "test")
    provider = ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "http://127.0.0.1", "unused", (model,))
    agent = Agent(AgentConfigBuilder().provider.providers([provider]).provider.model(model))
    execution, workspace = agent.exe, agent.cfg.env.workspace
    results = []

    def close_from_callback(_):
        with pytest.raises(RuntimeError):
            agent.exe.close()
        assert workspace.is_dir()
        assert not execution.cancellationRequested()

    command = [sys.executable, "-c", "print('ready', flush=True)"]
    worker = Thread(target=lambda: results.append(execution.execute(command, on_stdout=close_from_callback)),
                    daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive()
    try:
        assert results[0].status is Status.SUCCEEDED
        assert execution.execute([sys.executable, "-c", "pass"]).status is Status.SUCCEEDED
    finally:
        agent.close()
    assert not workspace.exists()


def test_close_retries_failed_process_cleanup(tmp_path, execution_for, monkeypatch):
    execution = execution_for(tmp_path)
    pids = []

    def refuse_termination(process):
        raise PermissionError

    def fail_callback(line):
        pids.append(int(line))
        raise ValueError

    command = [sys.executable, "-c", "import os,time; print(os.getpid(), flush=True); time.sleep(30)"]
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Execution, "terminate", staticmethod(refuse_termination))
            result = execution.execute(command, on_stdout=fail_callback)
            assert result.status is Status.FAILED and result.returncode is None
            with pytest.raises(PermissionError):
                execution.close()
            os.kill(pids[0], 0)
            with pytest.raises(RuntimeError):
                execution.execute([sys.executable, "-c", "pass"])
    finally:
        execution.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


def test_base_exception_in_callback_reaps_child(tmp_path, execution_for):
    execution = execution_for(tmp_path)
    def interrupt(line):
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        execution.execute([sys.executable, "-c",
            "import os,time; os.write(1,b'hello\\n'); time.sleep(30)"], on_stdout=interrupt)
    assert execution.execute([sys.executable, "-c", "pass"]).returncode == 0
    execution.close()
