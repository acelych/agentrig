"""Product factory and shared harness lifecycle."""

from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from ..exec.execution import Execution
from ..utils.config import AgentConfig, ModelSpec
from ..utils.context import AgentContext, Prompt, SubagentToolCall
from ..utils.misc import Status
from ..utils.result import AgentResult
from .serializer import HarnessContext, HarnessSerializer

if TYPE_CHECKING:
    from ..utils.configbuilder import AgentConfigBuilder


class HarnessFactory(ABC):
    """Stateless construction contract for a matching product family."""

    name: str = ""

    @classmethod
    @abstractmethod
    def canCfgBuilderWorks(cls, builder: AgentConfigBuilder) -> None:
        raise NotImplementedError

    @classmethod
    @abstractmethod
    def setCfgBuilderOptions(cls, cfg_builder: AgentConfigBuilder, default: bool = False) -> None:
        """Fill missing unattended options; read local settings only when requested."""
        raise NotImplementedError

    @classmethod
    def getProvidedModelList(cls) -> tuple[ModelSpec, ...]:
        return ()

    @classmethod
    def getRequiredPaths(cls, env_vals: Mapping[str, str], home_cache: Path) -> tuple[tuple[Path, bool], ...]:
        """Declare existing sandbox paths and their write permissions."""
        return ()

    @classmethod
    def getOwnedPaths(cls, env_vals: Mapping[str, str], home_cache: Path) -> tuple[Path, ...]:
        """Declare exclusive writable cache directories for the builder to create."""
        return ()

    @classmethod
    @abstractmethod
    def getHarness(cls, config: AgentConfig) -> Harness:
        raise NotImplementedError


class HarnessState(str, Enum):
    READY = "ready"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"
    FAULTED = "faulted"


class Harness(ABC):
    """Project and execute one caller-owned context at a time."""

    def __init__(self, cfg: AgentConfig, serializer: HarnessSerializer):
        if not isinstance(cfg, AgentConfig):
            raise TypeError("Harness requires an AgentConfig")
        if not isinstance(serializer, HarnessSerializer):
            raise TypeError("Harness requires a HarnessSerializer")
        self.cfg = cfg
        self.serializer: HarnessSerializer = deepcopy(serializer)
        if self.serializer is serializer:
            raise TypeError("Harness requires an independent serializer copy")
        self._run_lock = Lock()
        self.state = HarnessState.READY

    def __call__(self, execution: Execution, actx: AgentContext, result: AgentResult) -> Status:
        """Run a validated context and return the product outcome for the Agent."""
        if not isinstance(execution, Execution):
            raise TypeError("execution must be an Execution")
        if not isinstance(actx, AgentContext):
            raise TypeError("actx must be an AgentContext")
        if not isinstance(result, AgentResult):
            raise TypeError("result must be an AgentResult")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Harness is already running")
        try:
            if self.state is not HarnessState.READY:
                raise RuntimeError(f"Harness is {self.state.value}")
            self.state = HarnessState.RUNNING
            try:
                terminal = {
                    Status.SUCCEEDED, Status.FAILED, Status.CANCELLED,
                    Status.TIMEOUT, Status.UNSUPPORTED, Status.REJECTED,
                    Status.UNSUPPORTED_IMAGE, Status.UNSUPPORTED_PDF,
                    Status.FAILED_EARLY_EXIT, Status.FAILED_USAGE,
                    Status.FAILED_CONTEXT_OVERFLOW, Status.FAILED_CONTEXT_VERIFY,
                    Status.CANCELLED_INTERRUPT,
                }
                running_children: set[str] = set()
                seen_calls: dict[tuple[str | None, str], SubagentToolCall | None] = {}
                pending_receipts: dict[str, list[tuple[str | None, str]]] = {}
                staged_children: dict[str, AgentContext] = {}
                main_translation_failed = False
                main_start = len(actx.turns)
                prompt_staged = main_start > 0 and isinstance(actx.turns[-1], Prompt)

                def finishChild(child_id: str, status: Status) -> None:
                    if child_id not in running_children:
                        result._publish(Status.RUNNING, session_id=child_id)
                    result._publish(status, session_id=child_id)
                    running_children.discard(child_id)

                def emit(fragment: HarnessContext, *, session_id: str | None = None) -> None:
                    nonlocal main_translation_failed
                    if not active:
                        raise RuntimeError("emit is only available during this product run")
                    if session_id is not None and (not isinstance(session_id, str) or not session_id):
                        raise ValueError("session_id must be a nonempty string")
                    if not isinstance(fragment, HarnessContext):
                        raise TypeError("fragment must be a HarnessContext")
                    if session_id is None:
                        target = actx
                    else:
                        target = result.subagent_ctxs.get(session_id)
                        if target is None:
                            target = staged_children.get(session_id)
                            if target is None:
                                target = staged_children[session_id] = AgentContext()
                    start = len(target.turns)
                    try:
                        self.serializer.deserialize(target, fragment)
                    except BaseException:
                        if session_id is None:
                            main_translation_failed = True
                        raise
                    finally:
                        # Read the written suffix even if deserialization stopped partway.
                        if len(target.turns) > start:
                            with result._condition:
                                if session_id is None and prompt_staged and start == main_start:
                                    start -= 1
                                elif session_id is not None and session_id not in running_children:
                                    if session_id in staged_children:
                                        result.subagent_ctxs[session_id] = staged_children.pop(session_id)
                                    running_children.add(session_id)
                                    result._publish(Status.RUNNING, session_id=session_id)
                                for index in range(start, len(target.turns)):
                                    turn = target.turns[index]
                                    result._publish(Status.UPDATED, turn, session_id)
                                    if isinstance(turn, SubagentToolCall) and turn.session_id:
                                        key = (session_id, turn.call_id)
                                        if key in seen_calls:
                                            continue
                                        if (turn.session_id in running_children
                                                and turn.session_id not in pending_receipts):
                                            seen_calls[key] = None
                                            finishChild(turn.session_id, turn.status)
                                        else:
                                            seen_calls[key] = turn
                                            pending_receipts.setdefault(turn.session_id, []).append(key)
                                if session_id is not None:
                                    # A merged child history is delivered once, ahead of its queued results.
                                    for key in pending_receipts.pop(session_id, ()):
                                        receipt = seen_calls[key]
                                        if receipt is not None:
                                            seen_calls[key] = None
                                            finishChild(session_id, receipt.status)

                try:
                    product = self.serializer.serialize(actx, self.cfg.env.workspace)
                    if not isinstance(product, HarnessContext):
                        raise TypeError("serialize must return a HarnessContext")
                except NotImplementedError as error:
                    reason = " ".join(str(error).split())
                    if (len(error.args) == 1 and isinstance(error.args[0], Status)
                            and error.args[0].base() == Status.UNSUPPORTED):
                        return error.args[0] if error.args[0].desc is not None else error.args[0]("stage=serialize; unsupported")
                    return Status.UNSUPPORTED(f"stage=serialize; {reason}" if reason else "stage=serialize; unsupported")
                active = True
                try:
                    status = self.run(execution, product, emit)
                finally:
                    active = False
                    if type(product.token_usage) is int and product.token_usage >= 0:
                        with result._condition:
                            result.token_usage = product.token_usage
                    staged_children.clear()
                    if pending_receipts:
                        with result._condition:
                            # The deduplication index preserves arrival order across child queues.
                            for receipt in seen_calls.values():
                                if receipt is None:
                                    continue
                                child_id = receipt.session_id
                                if child_id is not None and child_id in result.subagent_ctxs:
                                    finishChild(child_id, receipt.status)
                    pending_receipts.clear()
                    seen_calls.clear()
                if not isinstance(status, Status) or status not in terminal:
                    return Status.FAILED(f"stage=harness; invalid terminal status {status!r}")
                if status == Status.SUCCEEDED and main_translation_failed:
                    return Status.FAILED("stage=deserialize; main translation failed")
                return status
            except KeyboardInterrupt:
                return Status.CANCELLED_INTERRUPT
            except Exception as error:
                return Status.FAILED(f"stage=harness; {type(error).__name__}: {error}")
        finally:
            if self.state is HarnessState.RUNNING:
                self.state = HarnessState.READY
            self._run_lock.release()

    def close(self) -> None:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot close a harness while it is running")
        try:
            if self.state is HarnessState.CLOSED:
                return
            self.state = HarnessState.CLOSING
            self.state = HarnessState.CLOSED
        finally:
            self._run_lock.release()

    @abstractmethod
    def run(self, execution: Execution, hctx: HarnessContext, emit: Callable[..., None]) -> Status:
        """Drive the product protocol, emit new fragments, and return the main terminal status."""
        raise NotImplementedError
