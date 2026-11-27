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
