"""The configured work subject and its result value."""

from collections.abc import Sequence
from copy import deepcopy
import os
from pathlib import Path
import shutil
import sys
import sysconfig
import tempfile
from threading import Event, Lock, Thread
from typing import Literal
import warnings

from .clits import CliTool, CliToolResult
from .utils.configbuilder import AgentConfigBuilder
from .utils.context import AgentContext, Compaction, PersistContext, Prompt, TurnContext
from .utils.result import AgentResult
from .utils.misc import Status
from .exec.execution import Execution


_CLITS_DIR = Path(__file__).resolve().with_name("clits")
_CLI_SKILL = "agentrig-cli-tools"
_CLI_CUE = "{name}: {desc}\n  Query: AGENTRIG_TOOL {name}\n  Submit: AGENTRIG_TOOL {name} '<json>'"


class Agent:
    """A configured work subject; the active Harness performs each run."""

    def __init__(
        self, builder: AgentConfigBuilder, cli_tools: CliTool | Sequence[CliTool] | None = None,
    ) -> None:
        if not isinstance(builder, AgentConfigBuilder):
            raise TypeError("Agent requires an AgentConfigBuilder")
        self._run_lock = Lock()
        self._cancel_lock = Lock()
        self._closed = False
        self._closing = False
        self._harness = None
        self.exe = None
        self.cfg = None
        self._cli_tools: dict[str, CliTool] = {}
        self._cli_socket_dir: Path | None = None
        if isinstance(cli_tools, CliTool):
            cli_tools = (cli_tools,)
        if cli_tools is not None:
            if not isinstance(cli_tools, Sequence) or isinstance(cli_tools, (str, bytes, bytearray)):
                raise TypeError("cli_tools must be a CliTool or a sequence of CliTool instances")
            for tool in cli_tools:
                if not isinstance(tool, CliTool):
                    raise TypeError("cli_tools entries must be CliTool instances")
                name = type(tool).name
                if name in self._cli_tools:
                    raise ValueError(f"Duplicate CLI tool name: {name}")
                self._cli_tools[name] = tool

        try:
            factory = builder.harness.resolveFactory()
            if self._cli_tools:
                if not factory.canExecuteCommands(builder):
                    raise ValueError("CLI tools require explicit Harness command execution permission")
                blueprint = AgentConfigBuilder(builder)
                runtime_builder = AgentConfigBuilder(blueprint)
                self._cli_socket_dir = Path(tempfile.mkdtemp(prefix="arig-", dir="/tmp"))
                env = dict(runtime_builder.env.env_vals())
                path = env.get("PATH", os.environ.get("PATH", ""))
                env.update(
                    PATH=os.pathsep.join((str(_CLITS_DIR), path)) if path else str(_CLITS_DIR),
                    AGENTRIG_TOOL=str(_CLITS_DIR / "AGENTRIG_TOOL"),
                    AGENTRIG_TOOL_SOCKET_DIR=str(self._cli_socket_dir),
                    AGENTRIG_TOOL_PYTHON=sys.executable,
                    AGENTRIG_TOOL_CLIENT=str(_CLITS_DIR / "client.py"),
                )
                runtime_builder.env.env_vals(env)
                if runtime_builder.env.mode() == "sandbox":
                    shell = Path("/bin/sh")
                    read_only = [_CLITS_DIR, shell, shell.resolve(strict=True)]
                    read_only.extend(item.path for item in factory.getPosixRuntimePaths(Path(sys.executable)))
                    for value in (
                        sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"),
                        sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LIBPL"),
                    ):
                        if isinstance(value, str) and value and (path := Path(value)).exists():
                            read_only.extend((path, path.resolve()))
                    workspace = runtime_builder.env.workspace()
                    if workspace in read_only:
                        raise ValueError(f"Conflicting path permissions: {workspace}")
                    runtime_builder.env.paths((
                        *runtime_builder.env.paths(),
                        *((path, False) for path in dict.fromkeys(read_only)),
                        (self._cli_socket_dir, True),
                    ))
                self.cfg = runtime_builder.build()
                self.cfg.builder = blueprint
            else:
                self.cfg = builder.build()
            self._harness = factory.createHarness(self.cfg)
            self.exe = Execution(self.cfg)
        except BaseException as error:
            self._cli_tools.clear()  # Construction has not acquired any tool round.
            try:
                self.close()
            except BaseException as cleanup_error:
                raise cleanup_error from error
            raise

    def __enter__(self) -> "Agent":
        with self._cancel_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot enter a closed agent")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> Literal[False]:
        self.close()
        return False

    def copyWorkspace(self, destination: str | Path) -> Path | None:
        """Export the Agent-owned temporary workspace to ``destination``."""
        if not isinstance(destination, (str, Path)):
            raise TypeError("copyWorkspace destination must be a path")
        if isinstance(destination, str) and not destination.strip():
            raise ValueError("copyWorkspace destination must not be empty")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot copy the workspace while the agent is running")
        try:
            if self._closed or self._closing:
                raise RuntimeError("Cannot copy the workspace of a closed agent")
            env = self.cfg.env
            if not env.owns_workspace:
                warnings.warn(
                    "copyWorkspace has no effect for a caller-provided workspace",
                    stacklevel=2,
                )
                return None
            workspace = env.workspace
            if not workspace.is_dir():
                warnings.warn(
                    "copyWorkspace has no Agent-owned workspace to export",
                    stacklevel=2,
                )
                return None
            target = Path(destination)
            resolvedSource = workspace.resolve()
            resolvedTarget = target.resolve()
            if (
                resolvedTarget == resolvedSource
                or resolvedTarget.is_relative_to(resolvedSource)
            ):
                raise ValueError(
                    "copyWorkspace destination must not be inside the Agent workspace"
                )
            if resolvedSource.is_relative_to(resolvedTarget):
                raise ValueError(
                    "copyWorkspace destination must not contain the Agent workspace"
                )
            existing = target.exists()
            if existing and not target.is_dir():
                raise NotADirectoryError(target)
            shutil.copytree(
                workspace, target, dirs_exist_ok=existing, symlinks=True,
            )
            return target
        finally:
            self._run_lock.release()

    def _start(self, context, prompt, background) -> AgentResult:
        if not isinstance(context, AgentContext):
            raise TypeError("Agent run requires an AgentContext")
        prompt = Prompt.fromInput(prompt)
        with self._cancel_lock:
            if not self._run_lock.acquire(blocking=False):
                raise RuntimeError("Agent does not support overlapping runs")
            try:
                if self._closed or self._closing:
                    raise RuntimeError("Cannot run a closed agent")
                self.exe.resetCancellation()
            except BaseException:
                self._run_lock.release()
                raise
        context_locked = False
        try:
            if not context.lock.acquire(blocking=False):
                raise RuntimeError("AgentContext is already in use")
            context_locked = True
            context.validate()
            turn_ids = {turn.id for turn in context.turns}
            if prompt.id in turn_ids:
                raise ValueError("duplicate turn id")
            result = AgentResult()
            result._clits_names = set(self._cli_tools)
            candidate = self._candidate(context, [*context.turns, prompt])
        except BaseException:
            try:
                if context_locked:
                    context.lock.release()
            finally:
                self._run_lock.release()
            raise

        def releaseOperation():
            try:
                context.lock.release()
            finally:
                self._run_lock.release()

        invalid_turn = False
        fatal = None

        def appendTurn(item):
            nonlocal invalid_turn
            if invalid_turn:
                return
            try:
                if not isinstance(item, TurnContext):
                    raise TypeError("Harness emitted a non-turn record")
                item.validate()
                if item.id == prompt.id or item.id in turn_ids:
                    raise ValueError("Harness emitted a duplicate turn")
                if (isinstance(item, Compaction) and item.replaces_through != prompt.id
                        and item.replaces_through not in turn_ids):
                    raise ValueError("Compaction must reference an earlier turn")
            except Exception:
                invalid_turn = True
                self.exe.cancel()
                return
            with result._condition:
                if not result.turns:
                    context.turns.append(prompt)
                    result.turns.append(prompt)
                context.turns.append(item)
                result.turns.append(item)
                turn_ids.add(item.id)
            result._publish(Status.UPDATED)

        def work():
            nonlocal fatal
            started = []
            cleanup_done = Event()
            cancel_errors = []
            cancel_worker = None
            cleanup_failed = False
            status = Status.FAILED

            def broadcastCancel():
                for _, tool in reversed(started):
                    try:
                        tool.stop(cancel=True)
                    except BaseException as error:
                        cancel_errors.append(error)

            def watchCancellation():
                # The active Execution publishes cancellation before terminating its process.
                # Keep observing through normal drain, when the worker can be blocked in stop().
                while not cleanup_done.is_set():
                    if self.exe.waitForCancellation(timeout=0.02):
                        broadcastCancel()
                        return

            try:
                if not self.exe.cancellationRequested():
                    result._publish(Status.RUNNING)
                for name, tool in self._cli_tools.items():
                    if self.exe.cancellationRequested():
                        break
                    socket_path = self._cli_socket_dir / f"{name}.sock"
                    path_existed = socket_path.exists()
                    try:
                        record = tool.start(socket_path)
                    except BaseException:
                        # A new socket at our path identifies a failed bind-and-start
                        # rollback. A rejected start may still refer to another round.
                        if not path_existed and socket_path.is_socket():
                            try:
                                record = tool.stop()
                                cleanup_failed = record.status.base() not in (Status.SUCCEEDED, Status.CANCELLED)
                            except BaseException as error:
                                cleanup_failed = True
                                if not isinstance(error, Exception):
                                    fatal = error
                        raise
                    started.append((name, tool))
                    if not isinstance(record, CliToolResult) or record.name != name:
                        raise ValueError(f"CLI tool {name} returned an invalid round record")
                    with result._condition:
                        result.clits[name] = record
                        result._condition.notify_all()
                if started:
                    thread = Thread(target=watchCancellation, daemon=True)
                    thread.start()
                    cancel_worker = thread
                if self.exe.cancellationRequested():
                    status = Status.CANCELLED
                else:
                    status = self._harness.run(self.exe, candidate, result, on_turn=appendTurn)
            except KeyboardInterrupt:
                status = Status.CANCELLED
            except BaseException as error:
                status = Status.FAILED
                if not isinstance(error, Exception) and fatal is None:
                    fatal = error
            finally:
                try:
                    try:
                        if started and self.exe.cancellationRequested():
                            if cancel_worker is not None:
                                cancel_worker.join()
                            else:
                                broadcastCancel()
                        for name, tool in reversed(started):
                            try:
                                record = tool.stop()
                                if (record is not result.clits.get(name)
                                        or record.status.base() not in (Status.SUCCEEDED, Status.CANCELLED)):
                                    cleanup_failed = True
                            except BaseException as error:
                                cleanup_failed = True
                                if not isinstance(error, Exception) and fatal is None:
                                    fatal = error
                    finally:
                        cleanup_done.set()
                        if cancel_worker is not None:
                            cancel_worker.join()
                    cleanup_failed = cleanup_failed or bool(cancel_errors)
                    for error in cancel_errors:
                        if not isinstance(error, Exception) and fatal is None:
                            fatal = error
                except BaseException as error:
                    cleanup_failed = True
                    if not isinstance(error, Exception) and fatal is None:
                        fatal = error
                finally:
                    # Keep the final cancellation check and publication in the same
                    # lifecycle boundary, while releasing both run locks before notifying.
                    with self._cancel_lock:
                        if cleanup_failed:
                            self._closing = True
                        if cleanup_failed or invalid_turn:
                            status = Status.FAILED
                        elif status is Status.SUCCEEDED and self.exe.cancellationRequested():
                            status = Status.CANCELLED
                        releaseOperation()
                        result._publish(status)
            if fatal is not None and background:
                raise fatal

        try:
            Thread(target=work, daemon=True).start()
        except BaseException:
            releaseOperation()
            raise

        if not background:
            try:
                with result._condition:
                    result._condition.wait_for(lambda: result._finished)
            except BaseException:
                try:
                    with self._cancel_lock:
                        if not result._finished:
                            self.exe.cancel()
                finally:
                    with result._condition:
                        result._condition.wait_for(lambda: result._finished)
                raise
            if fatal is not None:
                raise fatal
        return result

    def run(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> AgentResult:
        """Run a round and return its result after cleanup."""
        return self._start(context, prompt, background=False)

    def arun(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> AgentResult:
        """Start a round and return its result while the worker runs."""
        return self._start(context, prompt, background=True)

    def _candidate(self, context: AgentContext, turns: list[TurnContext]) -> AgentContext:
        persist = context.persist
        if self._cli_tools:
            if _CLI_SKILL in persist.skills:
                raise ValueError(f"Reserved CLI tool skill already registered: {_CLI_SKILL}")
            persist = PersistContext.fromJson(persist.toJson())
            persist.skills[_CLI_SKILL] = (
                "\n".join(_CLI_CUE.format(name=name, desc=type(tool).desc)
                          for name, tool in self._cli_tools.items()),
                _CLITS_DIR / _CLI_SKILL,
            )
            turns = deepcopy(turns)
        candidate = AgentContext(persist=persist, turns=turns)
        candidate.id = context.id
        candidate.revision = context.revision
        return candidate

    def tokenUsage(self, context: AgentContext, unit: str = "tokens") -> int | None:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot count tokens while the agent is running")
        try:
            if self._closed or self._closing:
                raise RuntimeError("Cannot count tokens for a closed agent")
            if self._cli_tools:
                if not isinstance(context, AgentContext):
                    raise TypeError("context must be an AgentContext")
                if not context.lock.acquire(blocking=False):
                    raise RuntimeError("AgentContext is already in use")
                try:
                    context.validate()
                    candidate = self._candidate(context, context.turns)
                finally:
                    context.lock.release()
                return self._harness.tokenUsage(candidate, unit)
            return self._harness.tokenUsage(context, unit)
        finally:
            self._run_lock.release()

    def cancel(self) -> None:
        with self._cancel_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot cancel a closed agent")
            self.exe.cancel()

    def close(self) -> None:
        """Release Agent-owned execution resources; idempotent and idle-only."""
        with self._cancel_lock:
            if not self._run_lock.acquire(blocking=False):
                raise RuntimeError("Cannot close the agent while it is running")
            if self._closed:
                self._run_lock.release()
                return
            self._closing = True
        try:
            if self._harness is not None:
                self._harness.close()
                self._harness = None
            if self.exe is not None:
                self.exe.close()
                self.exe = None
            if self._cli_socket_dir is not None:
                failed = []
                for name, tool in reversed(self._cli_tools.items()):
                    try:
                        record = tool.stop()
                    except RuntimeError as error:
                        if type(error) is RuntimeError and error.args == ("CLI tool has no round to stop",):
                            continue
                        raise
                    if record.status not in (Status.SUCCEEDED, Status.CANCELLED):
                        failed.append(name)
                if failed:
                    raise RuntimeError(f"CLI tools could not be closed: {', '.join(failed)}")
                try:
                    self._cli_socket_dir.lstat()
                except FileNotFoundError:
                    pass
                else:
                    shutil.rmtree(self._cli_socket_dir)
                self._cli_socket_dir = None
            if self.cfg is not None:
                self.cfg.close()
            with self._cancel_lock:
                self._closed = True
        finally:
            self._run_lock.release()

    def __del__(self) -> None:
        # GC fallback: explicit close remains the normal path.
        try:
            self.close()
        except Exception:
            pass
