"""The configured work subject and its result value."""

from collections.abc import AsyncIterator, Iterator, Mapping
import asyncio
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import tempfile
from threading import Lock, Thread
from typing import Literal
import warnings

from .utils.config import AgentConfig
from .utils.configbuilder import AgentConfigBuilder
from .utils.context import AgentContext, Prompt, TurnContext
from .utils.result import AgentResult
from .exec.execution import Execution


class Agent:
    """A configured work subject; the active Harness performs each run."""

    def __init__(self, builder: AgentConfigBuilder) -> None:
        if not isinstance(builder, AgentConfigBuilder):
            raise TypeError("Agent requires an AgentConfigBuilder")
        self._run_lock = Lock()
        self._cancel_lock = Lock()
        self._context_save_lock = Lock()
        self._closed = False
        self._closing = False
        self._harness = None
        self._execution = None
        self._cfg = None
        try:
            factory = builder.harness._resolveFactory()
            self._cfg = builder.build()
            self._harness = factory.createHarness(self._cfg)
            self._execution = Execution(self._cfg)
        except BaseException:
            for resource in (self._execution, self._harness, self._cfg):
                try:
                    if resource is not None:
                        resource.close()
                except Exception:
                    pass
            self._closed = True
            raise

    def _releaseHarness(self) -> None:
        self._harness.close()

    def _releaseConfiguration(self) -> None:
        """Release config-owned resources; the Agent is their sole owner."""
        self._cfg.close()

    @property
    def cfg(self) -> AgentConfig:
        return self._cfg

    @property
    def exe(self) -> Execution:
        return self._execution

    def __enter__(self) -> "Agent":
        with self._cancel_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot enter a closed agent")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> Literal[False]:
        self.close()
        return False

    def loadContext(self, id: str) -> AgentContext:
        path = self._contextPath(id)
        self._requireRegularFile(path, id)
        document = self._readDocument(path, id)
        context = AgentContext.fromJson(document)
        context.validate()
        if context.id != id:
            raise ValueError(f"Context id does not match its file: {id}")
        return context

    def saveContext(self, context: AgentContext) -> None:
        if not isinstance(context, AgentContext):
            raise TypeError("saveContext requires an AgentContext")
        context.validate()
        identifier = self._validateContextId(context.id)
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot save context while the agent is running")
        try:
            with self._context_save_lock:
                self._saveContextLocked(context, identifier)
        finally:
            self._run_lock.release()

    def _saveContextLocked(self, context: AgentContext, identifier: str) -> None:
        directory = self._contextDirectory()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        path = directory / f"{identifier}.json"
        if os.path.lexists(path):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Context target is not a regular file: {identifier}")
            existing = AgentContext.fromJson(self._readDocument(path, identifier))
            if existing.id != identifier:
                raise ValueError(
                    f"Context id does not match its file: {identifier}"
                )
            if existing.revision != context.revision:
                raise ValueError(
                    f"Context revision conflict for {identifier}: "
                    f"stored {existing.revision}, current {context.revision}"
                )
        elif context.revision != 0:
            raise ValueError(f"Context revision conflict for {identifier}: file is missing")
        newRevision = context.revision + 1
        document = context.toJson()
        document["revision"] = newRevision
        self._publish(path, directory, document)
        context.setRevision(newRevision)

    def listContexts(self) -> list[str]:
        directory = self._contextDirectory()
        if not directory.exists():
            return []
        return sorted(
            entry.stem for entry in directory.iterdir()
            if entry.is_file() and not entry.is_symlink() and entry.suffix == ".json"
            and self._isReadableContext(entry.stem)
        )

    def _isReadableContext(self, identifier: str) -> bool:
        try:
            self.loadContext(identifier)
            return True
        except (ValueError, OSError):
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
            env = self._cfg.env
            if env.workspace is not None:
                warnings.warn(
                    "copyWorkspace has no effect for a caller-provided workspace",
                    stacklevel=2,
                )
                return None
            if not env.owns_workspace:
                warnings.warn(
                    "copyWorkspace has no Agent-owned workspace to export",
                    stacklevel=2,
                )
                return None
            workspace = env.runtime_workspace
            if not workspace.is_dir():
                warnings.warn(
                    "copyWorkspace has no Agent-owned workspace to export",
                    stacklevel=2,
                )
                return None
            target = Path(destination)
            self._validateWorkspaceDestination(target, workspace)
            existing = target.exists()
            if existing and not target.is_dir():
                raise NotADirectoryError(target)
            shutil.copytree(
                workspace, target, dirs_exist_ok=existing, symlinks=True,
            )
            return target
        finally:
            self._run_lock.release()

    @staticmethod
    def _validateWorkspaceDestination(destination: Path, workspace: Path) -> None:
        """Keep an export destination from overlapping the owned workspace."""
        resolvedSource = workspace.resolve()
        resolvedTarget = destination.resolve()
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

    def _operation(self, context: AgentContext, prompt, notify=None):
        if not isinstance(context, AgentContext):
            raise TypeError("Agent run requires an AgentContext")
        prompt = Prompt.fromInput(prompt)
        with self._cancel_lock:
            if not self._run_lock.acquire(blocking=False):
                raise RuntimeError("Agent does not support overlapping runs")
            try:
                if self._closed or self._closing:
                    raise RuntimeError("Cannot run a closed agent")
                self._execution.resetCancellation()
            except BaseException:
                self._run_lock.release()
                raise
        contextAcquired = False
        try:
            if not context._run_lock.acquire(blocking=False):
                raise RuntimeError(
                    "Agent context is already in use by another run"
                )
            contextAcquired = True
            context.validate()
            before = {turn.id for turn in context.turns}
            if prompt.id in before:
                raise ValueError("duplicate turn id")
            result = AgentResult()
            context.turns.append(prompt)
            queue = Queue()
            done = object()
            added = [prompt]
            failure = None
            fatal = None

            def deliver(item):
                queue.put(item)
                if notify is not None:
                    notify()

            def appendTurn(item):
                nonlocal failure
                if not isinstance(item, TurnContext) or any(turn.id == item.id for turn in context.turns):
                    failure = "Harness emitted an invalid or duplicate turn"
                    self._execution.cancel()
                    return False
                context.turns.append(item)
                added.append(item)
                return True

            def work():
                nonlocal fatal
                try:
                    self._harness.run(self._execution, context, result, on_turn=deliver)
                except KeyboardInterrupt:
                    result.markCancelled()
                except Exception as error:
                    result.markFailed(f"{type(error).__name__}: {error}")
                except BaseException as error:
                    result.markFailed(f"{type(error).__name__}: {error}")
                    fatal = error
                finally:
                    deliver(done)

            worker = Thread(target=work, daemon=True)
            worker.start()
            finished = False
            try:
                while True:
                    if notify is not None:
                        yield None
                    item = queue.get()
                    if item is done:
                        finished = True
                        break
                    if appendTurn(item):
                        yield item
            finally:
                if not finished:
                    self._execution.cancel()
                if notify is None or not finished:
                    worker.join()
                while not queue.empty():
                    item = queue.get_nowait()
                    if item is not done:
                        appendTurn(item)
                if failure is not None:
                    result.markFailed(failure)
                result.setContextTurns(context.id, [turn.id for turn in context.turns if any(turn is item for item in added)])
            if fatal is not None:
                raise fatal
        finally:
            if contextAcquired:
                context._run_lock.release()
            self._run_lock.release()
        yield result

    def stream(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> Iterator[TurnContext | AgentResult]:
        operation = self._operation(context, prompt)
        try:
            yield from operation
        finally:
            operation.close()

    def run(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> AgentResult:
        for item in self.stream(context, prompt):
            if isinstance(item, AgentResult):
                return item
        raise RuntimeError("Agent operation did not return a result")

    async def astream(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> AsyncIterator[TurnContext | AgentResult]:
        loop = asyncio.get_running_loop()
        notifications = asyncio.Queue()
        operation = self._operation(
            context, prompt,
            lambda: loop.call_soon_threadsafe(notifications.put_nowait, None),
        )
        completed = False
        waiting = False
        try:
            while True:
                try:
                    item = next(operation)
                except StopIteration:
                    completed = True
                    break
                if item is None:
                    waiting = True
                    await notifications.get()
                    waiting = False
                else:
                    if isinstance(item, AgentResult):
                        operation.close()
                        completed = True
                    yield item
                    if completed:
                        break
        finally:
            try:
                if not completed and operation.gi_frame is not None:
                    self._execution.cancel()
                    # Keep consuming on the event-loop thread while the worker exits.
                    interrupted = False
                    while True:
                        if waiting:
                            try:
                                await notifications.get()
                            except asyncio.CancelledError:
                                interrupted = True
                                continue
                            waiting = False
                        try:
                            item = next(operation)
                        except StopIteration:
                            break
                        if item is None:
                            waiting = True
                    if interrupted:
                        raise asyncio.CancelledError
            finally:
                operation.close()

    async def arun(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> AgentResult:
        async for item in self.astream(context, prompt):
            if isinstance(item, AgentResult):
                return item
        raise RuntimeError("Agent operation did not return a result")

    def tokenUsage(self, context: AgentContext, unit: str = "tokens") -> int | None:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot count tokens while the agent is running")
        try:
            if self._closed or self._closing:
                raise RuntimeError("Cannot count tokens for a closed agent")
            return self._harness.tokenUsage(context, unit)
        finally:
            self._run_lock.release()

    def cancel(self) -> None:
        with self._cancel_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot cancel a closed agent")
            self._execution.cancel()

    def close(self) -> None:
        """Release Agent-owned execution resources; idempotent and idle-only."""
        with self._cancel_lock:
            if not self._run_lock.acquire(blocking=False):
                raise RuntimeError("Cannot close the agent while it is running")
            try:
                if self._closed:
                    return
                self._closing = True
                if self._harness is not None:
                    self._releaseHarness()
                    self._harness = None
                if self._execution is not None:
                    self._execution.close()
                    self._execution = None
                self._releaseConfiguration()
                self._closed = True
            finally:
                self._run_lock.release()

    def __del__(self) -> None:
        # GC fallback: explicit close remains the normal path.
        try:
            self.close()
        except Exception:
            pass

    def _contextDirectory(self) -> Path:
        return self._cfg.env.home / "contexts"

    def _validateContextId(self, identifier: str) -> str:
        if (not isinstance(identifier, str) or not identifier or identifier in {".", ".."}
                or any(c in identifier for c in ("/", "\\", "\0"))):
            raise ValueError("Invalid context id")
        return identifier

    def _contextPath(self, identifier: str) -> Path:
        return self._contextDirectory() / f"{self._validateContextId(identifier)}.json"

    def _requireRegularFile(self, path: Path, identifier: str) -> None:
        if path.is_symlink():
            raise ValueError(f"Context must not be a symlink: {identifier}")
        if not path.exists():
            raise FileNotFoundError(f"Context does not exist: {identifier}")
        if not path.is_file():
            raise ValueError(f"Context is not a regular file: {identifier}")

    def _readDocument(self, path: Path, identifier: str) -> Mapping[str, object]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Context does not exist: {identifier}") from error
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Context is not valid JSON: {identifier}") from error
        if not isinstance(document, Mapping):
            raise ValueError(f"Context document must be a mapping: {identifier}")
        return document

    def _publish(
        self, path: Path, directory: Path, document: Mapping[str, object],
    ) -> None:
        payload = json.dumps(
            document, ensure_ascii=False, indent=2, allow_nan=False,
        ) + "\n"
        descriptor, temporary = tempfile.mkstemp(
            prefix=".context-", suffix=".tmp", dir=directory,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.chmod(temporary, 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
