"""Resident execution and original-path sandbox isolation."""

from dataclasses import dataclass
import math
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
from threading import Event, Lock
from time import monotonic

from ..utils.config import AgentConfig


@dataclass(frozen=True)
class ExecutionResult:
    """The immutable outcome of one operating-system command."""

    status: str
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None

    def __post_init__(self):
        if self.status not in {"exited", "timed_out", "cancelled", "failed"}:
            raise ValueError("Invalid execution status")
        if self.returncode is not None and type(self.returncode) is not int:
            raise TypeError("returncode must be an integer or None")
        if not isinstance(self.stdout, str) or not isinstance(self.stderr, str):
            raise TypeError("stdout and stderr must be strings")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("error must be a string or None")
        if self.status == "exited" and self.returncode is None:
            raise ValueError("exited requires a returncode")


class Execution:
    """One Agent's persistent environment and single active process."""

    def __init__(self, cfg: AgentConfig):
        if not isinstance(cfg, AgentConfig):
            raise TypeError("Execution requires an AgentConfig")
        if cfg.env.mode not in {"host", "sandbox"}:
            raise ValueError("Invalid execution mode")
        self.cfg = cfg
        self._active_process = None
        self._cancel_requested = Event()
        self._process_lock = Lock()
        self._closed = False

    def buildCommand(self, argv, workspace, paths):
        if self.cfg.env.mode == "host":
            return list(argv)
        backend = shutil.which("bwrap")
        if backend is None:
            raise RuntimeError("Sandbox backend not found: bwrap")
        mounts = ((workspace, True), *paths)
        command = [backend, "--die-with-parent", "--unshare-user", "--unshare-pid",
                   "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL"]
        for path, writable in sorted(mounts, key=lambda item: len(item[0].parts)):
            if path == Path("/") or path == Path("/proc") or path == Path("/dev") or Path("/proc") in path.parents or Path("/dev") in path.parents:
                raise ValueError(f"Forbidden sandbox path: {path}")
            if not path.exists():
                raise FileNotFoundError(path)
            if not (path.is_file() or path.is_dir()):
                raise ValueError(f"Sandbox path must be a file or directory: {path}")
            command.extend(["--bind" if writable else "--ro-bind", str(path), str(path)])
        command.extend(["--proc", "/proc", "--dev", "/dev", "--chdir", str(workspace), "--"])
        return [*command, *argv]

    def execute(self, argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None):
        if not isinstance(argv, (list, tuple)) or not argv:
            raise ValueError("argv must be a nonempty sequence")
        if any(not isinstance(arg, str) or "\0" in arg for arg in argv) or not argv[0]:
            raise ValueError("argv must contain strings without NUL and a nonempty executable")
        if not isinstance(stdin, str):
            raise TypeError("stdin must be a string")
        try:
            stdin.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("stdin must be UTF-8 encodable") from error
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        overrides = {} if env is None else env
        if not isinstance(overrides, dict):
            from collections.abc import Mapping
            if not isinstance(overrides, Mapping):
                raise ValueError("Environment must be a mapping")
        overrides = dict(overrides)
        for name, value in overrides.items():
            if not isinstance(name, str) or not name or "=" in name or "\0" in name:
                raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("Environment values must be strings without NUL")
        if any(callback is not None and not callable(callback) for callback in (on_stdout, on_stderr)):
            raise TypeError("stream callbacks must be callable")
        with self._process_lock:
            if self._closed:
                raise RuntimeError("Execution is closed")
            if self._active_process is not None:
                raise RuntimeError("Execution already has an active process")
            if self._cancel_requested.is_set():
                return ExecutionResult("cancelled", None)
            workspace = self.cfg.env.workspace
            paths = self.cfg.env.paths
            values = dict(self.cfg.env.getEnv())
            values.update(overrides)
            try:
                command = self.buildCommand(argv, workspace, paths)
                process = subprocess.Popen(command, cwd=workspace, env=values,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True)
            except (OSError, ValueError, RuntimeError) as error:
                return ExecutionResult("failed", None, error=str(error))
            self._active_process = process
        status = "exited"
        error = None
        output = {"stdout": bytearray(), "stderr": bytearray()}
        pending = {"stdout": bytearray(), "stderr": bytearray()}
        callbacks = {"stdout": on_stdout, "stderr": on_stderr}
        deadline = None if timeout is None else monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                for name in ("stdout", "stderr"):
                    stream = getattr(process, name)
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                input_data = stdin.encode("utf-8")
                if input_data:
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    process.stdin.close()
                while selector.get_map() or process.poll() is None:
                    if deadline is not None and monotonic() >= deadline and status == "exited":
                        status = "timed_out"
                        self.terminate(process)
                        deadline = None
                    wait = 0.1 if deadline is None else max(0, min(0.1, deadline - monotonic()))
                    for key, _ in selector.select(wait):
                        stream, name = key.fileobj, key.data
                        if name == "stdin":
                            try:
                                written = os.write(stream.fileno(), input_data[:65536])
                                input_data = input_data[written:]
                            except BrokenPipeError:
                                input_data = b""
                            if not input_data:
                                selector.unregister(stream)
                                stream.close()
                            continue
                        chunk = os.read(stream.fileno(), 65536)
                        if chunk:
                            output[name].extend(chunk)
                            pending[name].extend(chunk)
                        if not chunk:
                            selector.unregister(stream)
                            stream.close()
                        while b"\n" in pending[name] or (not chunk and pending[name]):
                            end = pending[name].find(b"\n") + 1
                            if not end:
                                end = len(pending[name])
                            line = bytes(pending[name][:end]).decode("utf-8", errors="replace")
                            del pending[name][:end]
                            if callbacks[name] is not None:
                                try:
                                    callbacks[name](line)
                                except Exception as exc:
                                    status, error = "failed", str(exc)
                                    callbacks = {"stdout": None, "stderr": None}
                                    deadline = None
                                    self.terminate(process)
                process.wait()
            with self._process_lock:
                if self._cancel_requested.is_set() and status != "failed":
                    status = "cancelled"
            stdout = output["stdout"].decode("utf-8", errors="replace")
            stderr = output["stderr"].decode("utf-8", errors="replace")
            if self.cfg.env.mode == "sandbox" and status == "exited" and process.returncode and stderr.startswith("bwrap:"):
                status, error = "failed", stderr.strip()
        except Exception as exc:
            status, error = "failed", str(exc)
            self.terminate(process)
            stdout = output["stdout"].decode("utf-8", errors="replace")
            stderr = output["stderr"].decode("utf-8", errors="replace")
        except BaseException:
            self.terminate(process)
            raise
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            with self._process_lock:
                if self._active_process is process:
                    self._active_process = None
        return ExecutionResult(status, process.returncode, stdout, stderr, error)

    @staticmethod
    def terminate(process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            process.wait()
            return
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def cancel(self):
        with self._process_lock:
            if self._closed:
                raise RuntimeError("Execution is closed")
            self._cancel_requested.set()
            if self._active_process is not None:
                self.terminate(self._active_process)

    def resetCancellation(self):
        with self._process_lock:
            if self._closed:
                raise RuntimeError("Execution is closed")
            if self._active_process is not None:
                raise RuntimeError("Cannot reset cancellation while a process is active")
            self._cancel_requested.clear()

    def cancellationRequested(self):
        return self._cancel_requested.is_set()

    def waitForCancellation(self, timeout=None):
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and nonnegative")
        return self._cancel_requested.wait(timeout)

    def close(self):
        with self._process_lock:
            if self._closed and self._active_process is None:
                return
            self._closed = True
            self._cancel_requested.set()
            if self._active_process is not None:
                self.terminate(self._active_process)
