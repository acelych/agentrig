"""Immutable memory records used by the MemoryRecall example."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping

from ....utils.misc import Json


class MemoryKind(str, Enum):
    ORIGINAL = "ORIGINAL"
    MERGED = "MERGED"


class MemoryState(str, Enum):
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    DELETED = "DELETED"


@dataclass(frozen=True)
class MemoryRecord:
    seq: int
    kind: MemoryKind
    state: MemoryState
    created_at: str
    context_id: str | None
    text: str | None
    turns: tuple[Mapping[str, Any], ...]
    sources: tuple[int, ...]
    revision: int

    def __post_init__(self) -> None:
        if type(self.seq) is not int or self.seq <= 0:
            raise ValueError("seq must be a positive integer")
        kind = MemoryKind(self.kind)
        state = MemoryState(self.state)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "state", state)
        if not isinstance(self.created_at, str) or not self.created_at:
            raise ValueError("created_at must be an ISO timestamp")
        try:
            parsed = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("created_at must be an ISO timestamp") from error
        if parsed.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        if self.context_id is not None and not isinstance(self.context_id, str):
            raise ValueError("context_id must be a string or None")
        if state != MemoryState.DELETED and not isinstance(self.text, str):
            raise ValueError("text must be a string")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("revision must be a positive integer")
        if not isinstance(self.turns, (list, tuple)):
            raise ValueError("turns must be a sequence")
        Json.validate(list(self.turns))
        frozen_turns = tuple(self._freezeJson(turn) for turn in self.turns)
        if any(not isinstance(turn, Mapping) for turn in frozen_turns):
            raise ValueError("turns must contain JSON objects")
        object.__setattr__(self, "turns", frozen_turns)
        if not isinstance(self.sources, (list, tuple)):
            raise ValueError("sources must be a sequence")
        if any(type(source) is not int or source <= 0 for source in self.sources):
            raise ValueError("sources must contain positive integers")
        frozen_sources = tuple(self.sources)
        if len(set(frozen_sources)) != len(frozen_sources):
            raise ValueError("sources must be unique")
        object.__setattr__(self, "sources", frozen_sources)
        if state is MemoryState.DELETED:
            if self.text is not None or self.context_id is not None or frozen_turns:
                raise ValueError("deleted memory cannot retain content")
            return
        if kind is MemoryKind.ORIGINAL:
            if not self.context_id or not frozen_turns or frozen_sources:
                raise ValueError("ORIGINAL records require context_id and no sources")
        elif self.context_id is not None or frozen_turns or len(frozen_sources) < 2 or not self.text.strip():
            raise ValueError("MERGED records require text and at least two sources without context_id or turns")

    @classmethod
    def _freezeJson(cls, value: Any):
        if isinstance(value, Mapping):
            return MappingProxyType({key: cls._freezeJson(item) for key, item in value.items()})
        if isinstance(value, list):
            return tuple(cls._freezeJson(item) for item in value)
        return value

    @classmethod
    def _editableJson(cls, value: Any):
        if isinstance(value, Mapping):
            return {key: cls._editableJson(item) for key, item in value.items()}
        if isinstance(value, tuple):
            return [cls._editableJson(item) for item in value]
        return value

    def _metadata(self) -> dict[str, Any]:
        return {"seq": self.seq, "kind": self.kind.value, "state": self.state.value,
                "created_at": self.created_at, "revision": self.revision, "sources": list(self.sources)}

    def toJson(self) -> dict[str, Any]:
        data = self._metadata()
        if self.state is not MemoryState.DELETED:
            data.update(context_id=self.context_id, text=self.text, turns=self._editableJson(self.turns))
        return data

    def preview(self) -> dict[str, Any]:
        data = self._metadata()
        if self.text is not None:
            data.update(context_id=self.context_id, text=self.text[:240], truncated=len(self.text) > 240)
        return data

    @staticmethod
    def textValue(turns: list[dict]) -> str:
        ignored = {"id", "call_id", "session_id", "status", "type", "timestamp", "state"}

        def readable(value: Any) -> str:
            if isinstance(value, Mapping):
                if "path" in value and set(value) <= {"path", "type", "mime"}:
                    return str(value["path"])
                parts = []
                for key, item in value.items():
                    if key in ignored or item is None or item == "":
                        continue
                    rendered = readable(item)
                    if rendered:
                        parts.append(f"{key}: {rendered}")
                return " ".join(parts)
            if isinstance(value, (list, tuple)):
                return " ".join(part for item in value if (part := readable(item)))
            if value is None:
                return ""
            return str(value)

        lines = []
        for entry in turns:
            if not isinstance(entry, Mapping):
                continue
            kind = entry.get("type")
            body = readable(entry)
            if kind and body:
                lines.append(f"[{kind}] {body}")
            elif body:
                lines.append(body)
        return "\n".join(lines)
