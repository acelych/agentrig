"""Product factory and shared harness lifecycle."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
import platform
from pathlib import Path
import ssl
import sysconfig
from threading import Lock
from typing import TYPE_CHECKING

from ..exec.execution import Execution
from ..utils.config import AgentConfig, ModelSpec
from ..utils.context import AgentContext, TurnContext
from ..utils.result import AgentResult, AgentResultStatus
from .serializer import HarnessContext, HarnessSerializer

if TYPE_CHECKING:
    from ..utils.configbuilder import AgentConfigBuilder


@dataclass(frozen=True)
class RequiredPath:
    """A product path grant with explicit configuration ownership."""

    path: Path
    writable: bool = False
    owned: bool = False

    def __post_init__(self):
        if not isinstance(self.path, (str, Path)) or isinstance(self.path, str) and not self.path.strip():
            raise ValueError("RequiredPath path must be a path")
        if type(self.writable) is not bool or type(self.owned) is not bool:
            raise ValueError("RequiredPath flags must be bool values")
        path = Path(self.path)
        if self.owned and (not self.writable or not path.is_absolute() or ".." in path.parts):
            raise ValueError("Owned RequiredPath must be a writable absolute path without '..'")
        object.__setattr__(self, "path", path)


class HarnessFactory(ABC):
    """Stateless construction contract for a matching product family."""

    name: str = ""

    @classmethod
    @abstractmethod
    def validate(cls, builder: AgentConfigBuilder) -> None:
        raise NotImplementedError

    @classmethod
    @abstractmethod
    def default(cls, builder: AgentConfigBuilder) -> None:
        raise NotImplementedError

    @classmethod
    def getProvidedModelList(cls) -> tuple[ModelSpec, ...]:
        return ()

    @classmethod
    def getHarnessOptions(cls) -> Mapping[str, object] | None:
        return None

    @classmethod
    def getRequiredPaths(cls, env_vals: Mapping[str, str], home_cache: Path) -> tuple[RequiredPath, ...]:
        return ()

    @classmethod
    def _getPosixRuntimePaths(cls, executable: Path) -> tuple[RequiredPath, ...]:
        executable = Path(executable)
        candidates = [executable]
        if executable.exists():
            target = executable.resolve()
            candidates.append(target)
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
        verify = ssl.get_default_verify_paths()
        candidates.extend(Path(value) for value in (verify.openssl_cafile, verify.openssl_capath,
                          "/etc/ssl/certs", "/etc/ssl/cert.pem",
                          "/etc/pki/tls/certs/ca-bundle.crt",
                          "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
                          "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf") if value)
        paths = []
        forbidden = (Path("/"), Path("/proc"), Path("/dev"), Path.home())
        for candidate in candidates:
            if not candidate.exists():
                continue
            for path in (candidate, candidate.resolve()):
                if path in forbidden or path.is_relative_to("/proc") or path.is_relative_to("/dev"):
                    continue
                item = RequiredPath(path)
                if item not in paths:
                    paths.append(item)
        return tuple(paths)

    @classmethod
    @abstractmethod
    def createHarness(cls, config: AgentConfig) -> Harness:
        raise NotImplementedError


class HarnessState(str, Enum):
    READY = "ready"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"
    FAULTED = "faulted"


class Harness(ABC):
    """Serialize, execute and restore one caller-owned context at a time."""

    def __init__(self, cfg: AgentConfig, serializer: HarnessSerializer):
        if not isinstance(cfg, AgentConfig):
            raise TypeError("Harness requires an AgentConfig")
        if not isinstance(serializer, HarnessSerializer):
            raise TypeError("Harness requires a HarnessSerializer")
        self._cfg = cfg
        self._serializer = serializer
        self._run_lock = Lock()
        self._state = HarnessState.READY

    @property
    def state(self) -> HarnessState:
        return self._state

    @property
    def serializer(self) -> HarnessSerializer:
        return self._serializer

    def run(self, execution: Execution, context: AgentContext, result: AgentResult,
            on_turn: Callable[[TurnContext], None] | None = None) -> AgentResult:
        if not isinstance(execution, Execution):
            raise TypeError("execution must be an Execution")
        if not isinstance(context, AgentContext):
            raise TypeError("context must be an AgentContext")
        if not isinstance(result, AgentResult):
            raise TypeError("result must be an AgentResult")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Harness is already running")
        try:
            if self._state is not HarnessState.READY:
                raise RuntimeError(f"Harness is {self._state.value}")
            context.validate()
            self._state = HarnessState.RUNNING
            product = None
            try:
                try:
                    product = self._serializer.serialize(context, self._cfg.env.runtime_workspace)
                    if not isinstance(product, HarnessContext):
                        raise TypeError("serialize must return a HarnessContext")
                except NotImplementedError as error:
                    result.markUnsupported(str(error) or type(error).__name__)
                else:
                    result.markRunning()
                    self._run(execution, product, result, on_turn=on_turn)
                    if result.status not in {AgentResultStatus.SUCCEEDED, AgentResultStatus.FAILED, AgentResultStatus.CANCELLED, AgentResultStatus.UNSUPPORTED}:
                        result.markFailed("Harness execution did not set a terminal status")
            except KeyboardInterrupt:
                result.markCancelled()
            except BaseException as error:
                result.markFailed(f"{type(error).__name__}: {error}")
                if not isinstance(error, Exception):
                    raise
            finally:
                if product is not None and isinstance(product, HarnessContext):
                    try:
                        for turn in self._serializer.deserialize(product):
                            if on_turn is not None:
                                on_turn(turn)
                    except NotImplementedError as error:
                        if result.status not in (AgentResultStatus.FAILED, AgentResultStatus.CANCELLED):
                            result.markFailed(str(error) or type(error).__name__)
                    except KeyboardInterrupt:
                        result.markCancelled()
                    except BaseException as error:
                        result.markFailed(f"{type(error).__name__}: {error}")
                        if not isinstance(error, Exception):
                            raise
            return result
        finally:
            if self._state is HarnessState.RUNNING:
                self._state = HarnessState.READY
            self._run_lock.release()

    def tokenUsage(self, context: AgentContext, unit: str) -> int | None:
        if not isinstance(context, AgentContext):
            raise TypeError("context must be an AgentContext")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Harness is already running")
        try:
            if self._state is not HarnessState.READY:
                raise RuntimeError(f"Harness is {self._state.value}")
            context.validate()
            product = self._serializer.serialize(context, self._cfg.env.runtime_workspace)
            if not isinstance(product, HarnessContext):
                raise TypeError("serialize must return a HarnessContext")
            return self._serializer.tokenUsage(product, unit)
        finally:
            self._run_lock.release()

    def close(self) -> None:
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot close a harness while it is running")
        try:
            if self._state is HarnessState.CLOSED:
                return
            self._state = HarnessState.CLOSING
            self._state = HarnessState.CLOSED
        finally:
            self._run_lock.release()

    @abstractmethod
    def _run(self, execution: Execution, context: HarnessContext, result: AgentResult,
             on_turn: Callable[[TurnContext], None] | None = None) -> AgentResult:
        raise NotImplementedError
