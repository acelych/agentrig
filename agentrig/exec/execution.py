"""Resident execution and original-path sandbox isolation."""

from dataclasses import dataclass
import math
import os
from pathlib import Path
import platform
import selectors
import shutil
import signal
import ssl
import subprocess
import sysconfig
from threading import Event, Lock, RLock, Thread
from time import monotonic

from ..utils.config import AgentConfig
from ..utils.misc import Json, Status


@dataclass(frozen=True)
class ExecutionResult:
    """The immutable outcome of one operating-system command."""

    status: Status
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None

    def __post_init__(self):
        if not isinstance(self.status, Status):
            raise TypeError("execution status must be a Status member")
        if self.status not in (Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.REJECTED, Status.TIMEOUT):
            raise ValueError("Invalid execution status")
        if self.returncode is not None and type(self.returncode) is not int:
            raise TypeError("returncode must be an integer or None")
        if not isinstance(self.stdout, str) or not isinstance(self.stderr, str):
            raise TypeError("stdout and stderr must be strings")
        if self.error is not None and not isinstance(self.error, str):
            raise TypeError("error must be a string or None")
        if self.status == Status.SUCCEEDED and self.returncode != 0:
            raise ValueError("success requires a zero returncode")
        if self.status == Status.REJECTED and self.returncode is not None:
            raise ValueError("a rejected command cannot have a returncode")
        if self.status in (Status.SUCCEEDED, Status.CANCELLED) and self.error is not None:
            raise ValueError("success and cancellation cannot have an error")
        if (self.status in (Status.REJECTED, Status.TIMEOUT) or
                self.status == Status.FAILED and self.returncode in (None, 0)) and not self.error:
            raise ValueError("execution status requires a diagnostic")
        if self.error == "":
            raise ValueError("error must be nonempty or None")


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
        self._cancel_generation: int = 0
        self._cancel_lock = Lock()
        self._process_lock = RLock()
        self._closed = False

    def buildCommand(self, argv, workspace, paths):
        if self.cfg.env.mode == "host":
            return list(argv)
        backend = shutil.which("bwrap")
        if backend is None:
            raise RuntimeError("Sandbox backend not found: bwrap")
        mounts = ((workspace, True), *paths)
        merged: dict[Path, bool] = {}
        executables: list[Path] = []
        for index, (path, writable) in enumerate(mounts):
            if path == Path("/") or path == Path("/proc") or path == Path("/dev") or Path("/proc") in path.parents or Path("/dev") in path.parents:
                raise PermissionError(f"Forbidden sandbox path: {path}")
            if not path.exists():
                raise FileNotFoundError(path)
            if not (path.is_file() or path.is_dir()):
                raise ValueError(f"Sandbox path must be a file or directory: {path}")
            merged[path] = writable or merged.get(path, False)
            if index != 0 and path.is_file() and os.access(path, os.X_OK):
                executables.append(path)
        forbidden = (Path("/"), Path("/proc"), Path("/dev"), Path.home())

        def addReadOnly(candidate: Path, *, dir_only: bool = False) -> None:
            if not candidate.exists():
                return
            for path in (candidate, candidate.resolve()):
                if path in forbidden or path.is_relative_to("/proc") or path.is_relative_to("/dev"):
                    continue
                if dir_only and not path.is_dir():
                    continue
                if not dir_only and not (path.is_file() or path.is_dir()):
                    continue
                if path in merged or any(parent in merged for parent in path.parents):
                    continue
                if any((w or existing.is_symlink()) and existing.is_relative_to(path)
                       for existing, w in merged.items()):
                    continue
                for existing in [k for k, w in merged.items() if k != path and not w and k.is_relative_to(path)]:
                    del merged[existing]
                merged[path] = False

        path_value = self.cfg.env.getEnv().get("PATH", "")
        if isinstance(path_value, str) and path_value:
            for raw in path_value.split(os.pathsep):
                if raw:
                    addReadOnly(Path(raw), dir_only=True)
        if argv:
            entry = Path(argv[0])
            if entry.is_file():
                executables.insert(0, entry)
        if executables:
            candidates: list[Path] = []
            for executable in executables:
                candidates.append(executable)
                candidates.append(executable.resolve())
            multiarch = sysconfig.get_config_var("MULTIARCH")
            if isinstance(multiarch, str) and multiarch:
                candidates.extend(Path(root) / multiarch for root in ("/lib", "/usr/lib"))
            loader = {"x86_64": "ld-linux-x86-64.so.2", "aarch64": "ld-linux-aarch64.so.1",
                      "armv7l": "ld-linux-armhf.so.3", "i686": "ld-linux.so.2",
                      "ppc64le": "ld64.so.2", "s390x": "ld64.so.2",
                      "riscv64": "ld-linux-riscv64-lp64d.so.1"}.get(platform.machine())
            if loader:
                candidates.extend(Path(root) / loader for root in ("/lib", "/lib64", "/usr/lib", "/usr/lib64"))
                if isinstance(multiarch, str) and multiarch:
                    candidates.append(Path("/lib") / multiarch / loader)
            cert_paths = ssl.get_default_verify_paths()
            candidates.extend(Path(value) for value in (cert_paths.openssl_cafile, cert_paths.openssl_capath,
                              "/etc/ssl/certs", "/etc/ssl/cert.pem",
                              "/etc/pki/tls/certs/ca-bundle.crt",
                              "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
                              "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf") if value)
            for candidate in candidates:
                addReadOnly(candidate)
        command = [backend, "--die-with-parent", "--unshare-user", "--unshare-pid",
                   "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL"]
        for path, writable in sorted(merged.items(), key=lambda item: len(item[0].parts)):
            command.extend(["--bind" if writable else "--ro-bind", str(path), str(path)])
        command.extend(["--proc", "/proc", "--dev", "/dev", "--chdir", str(workspace), "--"])
        return [*command, *argv]

    def execute(self, argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None, cleanup=False):
        """Run a command; bounded cleanup is reserved for resource or record finalization."""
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
        if cleanup and timeout is None:
            raise ValueError("cleanup requires a finite, positive timeout")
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

        def cancelled(generation):
            with self._cancel_lock:
                if cleanup:
                    return self._cancel_generation != generation
                return self._cancel_requested.is_set()

        def run():
            with self._cancel_lock:
                if self._closed:
                    raise RuntimeError("Execution is closed")
                generation = self._cancel_generation
            if self._active_process is not None:
                raise RuntimeError("Execution already has an active process")
            if cancelled(generation):
                return ExecutionResult(Status.CANCELLED, None)
            workspace = self.cfg.env.workspace
            paths = self.cfg.env.paths
            values = dict(self.cfg.env.getEnv())
            values.update(overrides)
            try:
                command = self.buildCommand(argv, workspace, paths)
            except PermissionError as error:
                status = Status.REJECTED if error.errno is None else Status.FAILED
                return ExecutionResult(status, None, error=str(error) or type(error).__name__)
            except (OSError, ValueError, RuntimeError) as error:
                return ExecutionResult(Status.FAILED, None, error=str(error) or type(error).__name__)
            status_read = status_write = None
            process = None
            try:
                if self.cfg.env.mode == "sandbox":
                    status_read, status_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                    command[1:1] = ["--json-status-fd", str(status_write)]
                if cancelled(generation):
                    return ExecutionResult(Status.CANCELLED, None)
                process = subprocess.Popen(command, cwd=workspace, env=values,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True, pass_fds=() if status_write is None else (status_write,))
            except BaseException as error:
                if isinstance(error, (OSError, ValueError, RuntimeError)):
                    return ExecutionResult(Status.FAILED, None, error=str(error) or type(error).__name__)
                raise
            else:
                self._active_process = process
                return collect(process, status_read, status_write, generation)
            finally:
                if process is None:
                    for fd in (status_write, status_read):
                        if fd is not None:
                            os.close(fd)

        def collect(process, status_read, status_write, generation):
            interruption = None
            error = None
            output = {"stdout": bytearray(), "stderr": bytearray()}
            pending = {"stdout": bytearray(), "stderr": bytearray()}
            callbacks = {"stdout": on_stdout, "stderr": on_stderr}
            deadline = None if timeout is None else monotonic() + timeout
            finished = Event()
            status_lock = Lock()
            monitor_error = None
            natural_returncode = None
            reaped = False

            def recordFailure(exc):
                nonlocal error
                detail = str(exc) or type(exc).__name__
                error = detail if error is None else f"{error}; {detail}"

            def monitorInterruption():
                nonlocal interruption, monitor_error, natural_returncode, reaped
                while not finished.is_set():
                    with status_lock:
                        if finished.is_set():
                            return
                        if cancelled(generation):
                            reason = Status.CANCELLED
                        elif deadline is not None and monotonic() >= deadline:
                            reason = Status.TIMEOUT
                        else:
                            reason = None
                        if reason is not None:
                            try:
                                natural_returncode = process.poll()
                                try:
                                    os.killpg(process.pid, 0)
                                except ProcessLookupError:
                                    natural_returncode = process.wait()
                                else:
                                    interruption = reason
                                    self.terminate(process)
                                reaped = True
                            except Exception as exc:
                                monitor_error = exc
                            return
                    delay = 0.05 if deadline is None else min(0.05, max(0, deadline - monotonic()))
                    finished.wait(delay)

            monitor = Thread(target=monitorInterruption)
            monitoring = False
            try:
                if status_write is not None:
                    os.close(status_write)
                monitor.start()
                monitoring = True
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
                    while True:
                        with status_lock:
                            if monitor_error is not None:
                                raise monitor_error
                            returncode = process.poll()
                            if returncode is not None and interruption is None and error is None:
                                natural_returncode = returncode
                            if not selector.get_map() and returncode is not None:
                                reaped = True
                                finished.set()
                                break
                        for key, _ in selector.select(0.1):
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
                                        recordFailure(exc)
                                        callbacks = {"stdout": None, "stderr": None}
                                        with status_lock:
                                            finished.set()
                                            if not reaped:
                                                self.terminate(process)
                                                reaped = True
            except Exception as exc:
                recordFailure(exc)
            finally:
                finished.set()
                if monitoring:
                    monitor.join()
                if not reaped:
                    try:
                        self.terminate(process)
                        reaped = True
                    except Exception as exc:
                        recordFailure(exc)
                if status_read is not None:
                    try:
                        if natural_returncode is not None:
                            # Only an exec-confirmed child gets a bwrap exit record.
                            data = os.read(status_read, 4096)
                            records = [Json.loads(line.decode("utf-8")) for line in data.splitlines()]
                            codes = [item["exit-code"] for item in records
                                     if isinstance(item, dict) and "exit-code" in item]
                            if len(codes) != 1 or type(codes[0]) is not int or codes[0] != natural_returncode:
                                raise RuntimeError("Bubblewrap did not report a matching command exit via --json-status-fd")
                    except (OSError, ValueError, RuntimeError) as exc:
                        recordFailure(exc)
                    finally:
                        try:
                            os.close(status_read)
                        except OSError as exc:
                            recordFailure(exc)
                streams = (process.stdin, process.stdout, process.stderr)
                for stream in streams:
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except Exception as exc:
                            recordFailure(exc)
                if reaped and all(stream is None or stream.closed for stream in streams):
                    self._active_process = None
            stdout = output["stdout"].decode("utf-8", errors="replace")
            stderr = output["stderr"].decode("utf-8", errors="replace")
            if error is not None or natural_returncode not in (None, 0):
                status = Status.FAILED
            elif interruption == Status.TIMEOUT:
                status, error = Status.TIMEOUT, "Command timed out"
            elif interruption == Status.CANCELLED:
                status = Status.CANCELLED
            else:
                status = Status.SUCCEEDED
            return ExecutionResult(status, process.returncode, stdout, stderr, error)

        if not self._process_lock.acquire(blocking=False):
            raise RuntimeError("Execution already has an active operation")
        try:
            return run()
        finally:
            self._process_lock.release()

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
        with self._cancel_lock:
            if self._closed:
                raise RuntimeError("Execution is closed")
            process = self._active_process
            self._cancel_generation += 1
            self._cancel_requested.set()
        if process is not None:
            process.wait()
            if self._active_process is process:
                # The monitor records the cause before it signals the group.
                # A reaped leader alone does not mean its group is terminated.
                self.terminate(process)

    def resetCancellation(self):
        if not self._process_lock.acquire(blocking=False):
            raise RuntimeError("Cannot reset cancellation while execution is active")
        try:
            with self._cancel_lock:
                if self._closed:
                    raise RuntimeError("Execution is closed")
                if self._active_process is not None:
                    raise RuntimeError("Cannot reset cancellation while a process is active")
                self._cancel_requested.clear()
        finally:
            self._process_lock.release()

    def cancellationRequested(self):
        return self._cancel_requested.is_set()

    def waitForCancellation(self, timeout=None):
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and nonnegative")
        return self._cancel_requested.wait(timeout)

    def close(self):
        # Use the ownership check also used by threading.Condition.
        if self._process_lock._is_owned():
            raise RuntimeError("Cannot close execution from its owning thread")
        with self._cancel_lock:
            self._closed = True
            self._cancel_generation += 1
            self._cancel_requested.set()
        with self._process_lock:
            process = self._active_process
            if process is not None:
                self.terminate(process)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()
                self._active_process = None
