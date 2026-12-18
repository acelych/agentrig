"""Product-specific, stateless context projection contracts."""

from abc import ABC, abstractmethod
from base64 import b64encode
from collections.abc import Mapping
from pathlib import Path
from zlib import crc32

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
    def _readFile(path: Path, workspace: Path) -> str:
        """Read an attachment path as original text or a media data URL."""
        if not isinstance(path, Path):
            raise TypeError("Attachment path must be a Path")
        source = path if path.is_absolute() else workspace / path
        if not source.is_file():
            raise ValueError(f"Context file is missing or not a regular file: {source}")
        data = source.read_bytes()
        mime = None
        valid = True
        if data.startswith(b"\x89PNG"):
            mime = "image/png"
            valid = data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            offset = 8
            has_data = False
            has_end = False
            while valid and offset + 12 <= len(data):
                size = int.from_bytes(data[offset:offset + 4], "big")
                kind = data[offset + 4:offset + 8]
                end = offset + 8 + size
                valid = end + 4 <= len(data) and (
                    crc32(memoryview(data)[offset + 4:end]) == int.from_bytes(data[end:end + 4], "big")
                )
                has_data |= kind == b"IDAT" and size > 0
                offset = end + 4
                if kind == b"IEND":
                    has_end = size == 0 and offset == len(data)
                    break
            valid = valid and has_data and has_end
        elif data.startswith(b"\xff\xd8"):
            mime = "image/jpeg"
            valid = data.startswith(b"\xff\xd8\xff") and len(data) > 8 and data.endswith(b"\xff\xd9")
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "image/webp"
            valid = (len(data) >= 20 and int.from_bytes(data[4:8], "little") + 8 == len(data)
                     and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X"))
        elif data.startswith(b"%PDF-"):
            mime = "application/pdf"
            valid = (data[:8] in (b"%PDF-1.0", b"%PDF-1.1", b"%PDF-1.2", b"%PDF-1.3", b"%PDF-1.4",
                                  b"%PDF-1.5", b"%PDF-1.6", b"%PDF-1.7", b"%PDF-2.0")
                     and data[8:9] in (b"\r", b"\n") and data.rstrip().endswith(b"%%EOF"))
        if mime is not None:
            if not valid:
                raise ValueError(f"Damaged {mime} context file: {source}")
            return f"data:{mime};base64,{b64encode(data).decode('ascii')}"

        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ValueError(f"Unknown context file format: {source}") from None
        if any(ord(char) < 32 and char not in "\t\n\r\f" for char in text):
            raise ValueError(f"Unknown context file format: {source}")
        # The str result has no separate media tag. Reserve the emitted headers.
        if text.startswith(("data:image/png;base64,", "data:image/jpeg;base64,",
                            "data:image/webp;base64,", "data:application/pdf;base64,")):
            raise ValueError(f"Text starts with a reserved media data URL header: {source}")
        return text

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
