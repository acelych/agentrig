"""The configured work subject and its result value."""

from collections.abc import AsyncIterator, Iterator
import asyncio
from pathlib import Path
from queue import Queue
import shutil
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

    def _operation(self, context: AgentContext, prompt, notify=None, requestCancel=None, workers=None, heldLocks=None):
        if not isinstance(context, AgentContext):
            raise TypeError("Agent run requires an AgentContext")
        prompt = Prompt.fromInput(prompt)
        with self._cancel_lock:
            if not self._run_lock.acquire(blocking=False):
                raise RuntimeError("Agent does not support overlapping runs")
            if heldLocks is not None:
                heldLocks.append(self._run_lock)
            try:
                if self._closed or self._closing:
                    raise RuntimeError("Cannot run a closed agent")
                self._execution.resetCancellation()
            except BaseException:
                if heldLocks is None:
                    self._run_lock.release()
                raise
        contextAcquired = False
        try:
            if not context._run_lock.acquire(blocking=False):
                raise RuntimeError(
                    "Agent context is already in use by another run"
                )
            contextAcquired = True
            if heldLocks is not None:
                heldLocks.append(context._run_lock)
            context.validate()
            before = {turn.id for turn in context.turns}
            if prompt.id in before:
                raise ValueError("duplicate turn id")
            result = AgentResult()
            candidate = AgentContext(
                context.id,
                revision=context.revision,
                persist=context.persist,
                turns=[*context.turns, prompt],
            )
            queue = Queue()
            done = object()
            added = []
            promptAppended = False
            failure = None
            fatal = None

            def ensurePrompt():
                nonlocal promptAppended
                if not promptAppended:
                    context.turns.append(prompt)
                    added.append(prompt)
                    promptAppended = True

            def deliver(item):
                queue.put(item)
                if notify is not None:
                    notify()

            def appendTurn(item):
                nonlocal failure
                ensurePrompt()
                if not isinstance(item, TurnContext) or any(turn.id == item.id for turn in context.turns):
                    failure = "Harness emitted an invalid or duplicate turn"
                    if requestCancel is None:
                        self._execution.cancel()
                    else:
                        requestCancel()
                    return False
                context.turns.append(item)
                added.append(item)
                return True

            def work():
                nonlocal fatal
                try:
                    self._harness.run(self._execution, candidate, result, on_turn=deliver)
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
            if workers is not None:
                workers.append(worker)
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
                if not finished and requestCancel is None:
                    self._execution.cancel()
                if requestCancel is None and (notify is None or not finished):
                    worker.join()
                while not queue.empty():
                    item = queue.get_nowait()
                    if item is not done:
                        appendTurn(item)
                if result._started:
                    ensurePrompt()
                if failure is not None:
                    result.markFailed(failure)
                result.setContextTurns(context.id, [turn.id for turn in context.turns if any(turn is item for item in added)])
            if fatal is not None:
                raise fatal
        finally:
            if heldLocks is None:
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
        workers = []
        heldLocks = []
        cleanup = None

        def requestCancel():
            nonlocal cleanup
            if cleanup is None:
                def cancelAndJoin():
                    try:
                        self._execution.cancel()
                    finally:
                        workers[0].join()
                cleanup = asyncio.create_task(asyncio.to_thread(cancelAndJoin))

        operation = self._operation(
            context, prompt,
            lambda: loop.call_soon_threadsafe(notifications.put_nowait, None),
            requestCancel, workers, heldLocks,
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
                        if cleanup is not None:
                            await asyncio.shield(cleanup)
                            cleanup.result()
                        try:
                            operation.close()
                        finally:
                            for lock in reversed(heldLocks):
                                lock.release()
                            heldLocks.clear()
                        completed = True
                    yield item
                    if completed:
                        break
        finally:
            try:
                if not completed and operation.gi_frame is not None:
                    requestCancel()
                    # Keep consuming on the event-loop thread while the worker exits.
                    interrupted = False
                    while not cleanup.done():
                        while not waiting or not notifications.empty():
                            if waiting:
                                notifications.get_nowait()
                                waiting = False
                            try:
                                item = next(operation)
                            except StopIteration:
                                completed = True
                                break
                            if item is None:
                                waiting = True
                        if cleanup.done():
                            break
                        notification = asyncio.create_task(notifications.get())
                        try:
                            done, _ = await asyncio.wait(
                                (cleanup, notification),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        except asyncio.CancelledError:
                            interrupted = True
                            if notification.done() and not notification.cancelled():
                                notification.result()
                                waiting = False
                            else:
                                notification.cancel()
                            continue
                        if notification in done:
                            notification.result()
                            waiting = False
                        else:
                            notification.cancel()
                    cleanup.result()
                    while not completed:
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
            except BaseException:
                if cleanup is not None:
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            continue
                    cleanup.result()
                raise
            finally:
                try:
                    operation.close()
                finally:
                    for lock in reversed(heldLocks):
                        lock.release()
                    heldLocks.clear()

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
