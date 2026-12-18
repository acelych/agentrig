"""Product-specific, stateless context projection contracts."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path

from ..utils.context import AgentContext, PersistContext, TurnContext


class HarnessContext(ABC):
    """Base for a product's private representation of one context."""


class HarnessSerializer(ABC):
    """Translate contexts without retaining per-run state.

    A product that cannot represent an otherwise valid context raises
    NotImplementedError from serialize or deserialize. Serialization can pass
    an unsupported Status as the first argument to report a specific reason.
    """

    @abstractmethod
    def serialize(self, context: AgentContext, workspace: Path) -> HarnessContext:
        raise NotImplementedError

    @abstractmethod
    def deserialize(self, actx: AgentContext, hctx: HarnessContext) -> tuple[
        PersistContext | None, list[TurnContext] | None
    ]:
        """Merge the supplied fragment and return the newly translated records."""
        raise NotImplementedError

    @abstractmethod
    def tokenUsage(self, context: HarnessContext, unit: str) -> int | None:
        raise NotImplementedError

    @staticmethod
    def _resolveSkills(skills, workspace: Path, names=None) -> list[dict[str, str]]:
        if not isinstance(skills, Mapping):
            raise ValueError("skills must be a mapping")
        if isinstance(names, (set, frozenset)):
            selected = sorted(names)
        else:
            selected = list(skills) if names is None else list(names)
        resolved = []
        for name in selected:
            if name not in skills:
                raise ValueError(f"Unregistered skill: {name}")
            cue, body = skills[name]
            if isinstance(body, str):
                resolved.append({"name": name, "cue": cue, "content": body})
                continue
            if not isinstance(body, Path):
                raise ValueError("Skill body must be text or a Path")
            path = body
            source = path if path.is_absolute() else workspace / path
            if not source.exists() or not (source.is_file() or source.is_dir()):
                raise ValueError(f"Skill path is missing or invalid: {path}")
            resolved.append({"name": name, "cue": cue, "path": str(source)})
        return resolved
