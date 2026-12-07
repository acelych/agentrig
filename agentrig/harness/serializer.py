"""Product-specific, stateless context projection contracts."""

from abc import ABC, abstractmethod
from pathlib import Path

from ..utils.context import AgentContext, TurnContext


class HarnessContext(ABC):
    """Base for a product's private representation of one context."""


class HarnessSerializer(ABC):
    """Translate contexts without retaining per-run state.

    A product that cannot represent an otherwise valid context raises
    NotImplementedError from serialize or deserialize.
    """

    @abstractmethod
    def serialize(self, context: AgentContext, workspace: Path) -> HarnessContext:
        raise NotImplementedError

    @abstractmethod
    def deserialize(self, source: HarnessContext) -> list[TurnContext]:
        raise NotImplementedError

    @abstractmethod
    def tokenUsage(self, context: HarnessContext, unit: str) -> int | None:
        raise NotImplementedError

    @staticmethod
    def _file(path: Path, workspace: Path, optional: bool = False) -> str | None:
        source = path if path.is_absolute() else workspace / path
        if optional and not source.exists():
            return None
        if not source.is_file():
            raise ValueError(f"Context file is missing or not a regular file: {path}")
        try:
            return source.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ValueError(f"Context file is not readable UTF-8: {path}") from None
