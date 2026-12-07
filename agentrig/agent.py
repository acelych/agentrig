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

    def _acquireOperation(self, context, prompt):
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
        context_locked = False
        try:
            if not context.lock.acquire(blocking=False):
                raise RuntimeError("AgentContext is already in use")
            context_locked = True
            context.validate()
            before = {turn.id for turn in context.turns}
            if prompt.id in before:
                raise ValueError("duplicate turn id")
            return prompt
        except BaseException:
            try:
                if context_locked:
                    context.lock.release()
            finally:
                self._run_lock.release()
            raise

    def _releaseOperation(self, context):
        try:
            context.lock.release()
        finally:
            self._run_lock.release()

    def _startOperation(self, context, prompt, notify=None, requestCancel=None):
        result = AgentResult()
        candidate = AgentContext(
            persist=context.persist,
            turns=[*context.turns, prompt],
        )
        candidate.id = context.id
        candidate.revision = context.revision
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
        worker.start()

        def iterate():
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
                if result.started:
                    ensurePrompt()
                if failure is not None:
                    result.markFailed(failure)
                result.setContextTurns(context.id, [turn.id for turn in context.turns if any(turn is item for item in added)])
            if fatal is not None:
                raise fatal
            yield result

        return iterate(), worker

    @staticmethod
    async def _finishAsyncCleanup(cleanup):
        if cleanup is None:
            return
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()

    @staticmethod
    async def _drainAsyncOperation(operation, notifications, cleanup, waiting):
        interrupted = False
        completed = False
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

    def stream(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> Iterator[TurnContext | AgentResult]:
        prompt = self._acquireOperation(context, prompt)
        operation = None
        released = False

        def releaseOperation():
            nonlocal released
            if not released:
                released = True
                self._releaseOperation(context)

        try:
            operation, worker = self._startOperation(context, prompt)
            for item in operation:
                if isinstance(item, AgentResult):
                    worker.join()
                    try:
                        operation.close()
                    finally:
                        releaseOperation()
                yield item
        finally:
            try:
                if operation is not None:
                    operation.close()
            finally:
                releaseOperation()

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
        worker = None
        cleanup = None
        released = False

        def releaseOperation():
            nonlocal released
            if not released:
                released = True
                self._releaseOperation(context)

        def requestCancel():
            nonlocal cleanup
            if cleanup is None:
                def cancelAndJoin():
                    try:
                        self._execution.cancel()
                    finally:
                        worker.join()
                cleanup = asyncio.create_task(asyncio.to_thread(cancelAndJoin))

        def requestJoin():
            nonlocal cleanup
            if cleanup is None:
                cleanup = asyncio.create_task(asyncio.to_thread(worker.join))
            return cleanup

        prompt = self._acquireOperation(context, prompt)
        operation = None
        completed = False
        waiting = False
        try:
            operation, worker = self._startOperation(
                context, prompt,
                lambda: loop.call_soon_threadsafe(notifications.put_nowait, None),
                requestCancel,
            )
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
                        await asyncio.shield(requestJoin())
                        cleanup.result()
                        try:
                            operation.close()
                        finally:
                            releaseOperation()
                        completed = True
                    yield item
                    if completed:
                        break
        finally:
            try:
                if operation is not None and not completed and operation.gi_frame is not None:
                    requestCancel()
                    await self._drainAsyncOperation(
                        operation, notifications, cleanup, waiting,
                    )
                elif worker is not None and not completed:
                    await asyncio.shield(requestJoin())
                    cleanup.result()
            except BaseException:
                await self._finishAsyncCleanup(cleanup)
                raise
            finally:
                try:
                    if operation is not None:
                        operation.close()
                finally:
                    releaseOperation()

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
                    self._harness.close()
                    self._harness = None
                if self._execution is not None:
                    self._execution.close()
                    self._execution = None
                self._cfg.close()
                self._closed = True
            finally:
                self._run_lock.release()

    def __del__(self) -> None:
        # GC fallback: explicit close remains the normal path.
        try:
            self.close()
        except Exception:
            pass
