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
        self.exe = None
        self.cfg = None
        try:
            factory = builder.harness.resolveFactory()
            self.cfg = builder.build()
            self._harness = factory.createHarness(self.cfg)
            self.exe = Execution(self.cfg)
        except BaseException as error:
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

    def _startStream(self, context, prompt, notify=None, requestCancel=None):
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
            before = {turn.id for turn in context.turns}
            if prompt.id in before:
                raise ValueError("duplicate turn id")
        except BaseException:
            try:
                if context_locked:
                    context.lock.release()
            finally:
                self._run_lock.release()
            raise

        released = False

        def releaseOperation():
            nonlocal released
            if not released:
                released = True
                try:
                    context.lock.release()
                finally:
                    self._run_lock.release()

        try:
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
        except BaseException:
            releaseOperation()
            raise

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
            valid = isinstance(item, TurnContext)
            if valid:
                try:
                    item.validate()
                except Exception:
                    valid = False
            if (not valid or item.id == prompt.id
                    or any(turn.id == item.id for turn in context.turns)):
                failure = "Harness emitted an invalid or duplicate turn"
                if requestCancel is None:
                    self.exe.cancel()
                else:
                    requestCancel()
                return False
            ensurePrompt()
            context.turns.append(item)
            added.append(item)
            return True

        def work():
            nonlocal fatal
            try:
                self._harness.run(self.exe, candidate, result, on_turn=deliver)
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
        try:
            worker.start()
        except BaseException:
            releaseOperation()
            raise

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
                    self.exe.cancel()
                if requestCancel is None and (notify is None or not finished):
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
            yield result

        return iterate(), worker, releaseOperation

    def stream(
        self, context: AgentContext,
        prompt: Prompt | str | tuple[str, list[str | Path] | tuple[str | Path, ...]]
        | tuple[str, list[str | Path] | tuple[str | Path, ...], list[str]],
    ) -> Iterator[TurnContext | AgentResult]:
        operation = None
        releaseOperation = None

        try:
            operation, worker, releaseOperation = self._startStream(context, prompt)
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
                if releaseOperation is not None:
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
        releaseOperation = None

        async def finishAsyncCleanup(task):
            if task is None:
                return
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()

        async def drainAsyncOperation(operation, notifications, task, waiting):
            interrupted = False
            completed = False
            while not task.done():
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
                if task.done():
                    break
                notification = asyncio.create_task(notifications.get())
                try:
                    done, _ = await asyncio.wait(
                        (task, notification),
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
            task.result()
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

        def requestCancel():
            nonlocal cleanup
            if cleanup is None:
                def cancelAndJoin():
                    try:
                        self.exe.cancel()
                    finally:
                        worker.join()
                cleanup = asyncio.create_task(asyncio.to_thread(cancelAndJoin))

        def requestJoin():
            nonlocal cleanup
            if cleanup is None:
                cleanup = asyncio.create_task(asyncio.to_thread(worker.join))
            return cleanup

        operation = None
        completed = False
        waiting = False
        try:
            operation, worker, releaseOperation = self._startStream(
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
                    await drainAsyncOperation(
                        operation, notifications, cleanup, waiting,
                    )
                elif worker is not None and not completed:
                    await asyncio.shield(requestJoin())
                    cleanup.result()
            except BaseException:
                await finishAsyncCleanup(cleanup)
                raise
            finally:
                try:
                    if operation is not None:
                        operation.close()
                finally:
                    if releaseOperation is not None:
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
