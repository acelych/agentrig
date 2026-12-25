"""Shared file references, execution status and JSON operations."""

import json
import math
import os
from base64 import b64encode
import stat
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TypeAlias
from zlib import crc32


class FileType(str, Enum):
    UNKNOWN = "unknown"
    TEXT = "text"
    IMAGE = "image"
    PDF = "pdf"


@dataclass(frozen=True, slots=True)
class File:
    """An absolute reference to a caller-managed regular file."""

    path: Path
    type: FileType = field(init=False)

    def __post_init__(self):
        if not isinstance(self.path, Path):
            raise TypeError("File path must be a Path")
        path = self.path.resolve(strict=True)
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError(f"File path must refer to a regular file: {path}")
        suffix = path.suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
            kind = FileType.IMAGE
        elif suffix == ".pdf":
            kind = FileType.PDF
        elif suffix in {".txt", ".md", ".markdown", ".csv", ".json", ".svg"}:
            kind = FileType.TEXT
        else:
            kind = FileType.UNKNOWN
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "type", kind)

    def read(self) -> tuple[str, str]:
        """Read the current contents as (content, mime); media uses ASCII base64."""
        try:
            data = self.path.read_bytes()
        except OSError as error:
            raise ValueError(f"Context file is missing or not a regular file: {self.path}") from error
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
                    crc32(memoryview(data)[offset + 4:end])
                    == int.from_bytes(data[end:end + 4], "big")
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
                raise ValueError(f"Damaged {mime} context file: {self.path}")
            return b64encode(data).decode("ascii"), mime
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ValueError(f"Unknown context file format: {self.path}") from None
        if any(ord(char) < 32 and char not in "\t\n\r\f" for char in text):
            raise ValueError(f"Unknown context file format: {self.path}")
        if text.startswith(("data:image/png;base64,", "data:image/jpeg;base64,",
                            "data:image/webp;base64,", "data:application/pdf;base64,")):
            raise ValueError(f"Text starts with a reserved media data URL header: {self.path}")
        return text, "text/plain"

    def toBase64(self) -> str:
        """Return the current file bytes as ASCII base64."""
        try:
            data = self.path.read_bytes()
        except OSError as error:
            raise ValueError(f"Context file is missing or not a regular file: {self.path}") from error
        return b64encode(data).decode("ascii")

    def toDataUrl(self) -> str:
        """Return the current binary contents as a media data URL."""
        encoded, mime = self.read()
        if mime == "text/plain":
            raise ValueError(f"Text file has no media data URL: {self.path}")
        return f"data:{mime};base64,{encoded}"


class Status(int):
    """Immutable execution status code with optional diagnostic description."""

    SUCCEEDED = 0
    PENDING = 6
    RUNNING = 7
    UPDATED = 8
    FAILED = 100
    FAILED_CLEANUP = 101
    FAILED_EARLY_EXIT = 102
    FAILED_USAGE = 103
    FAILED_CONTEXT_OVERFLOW = 104
    FAILED_CONTEXT_VERIFY = 105
    CANCELLED = 200
    CANCELLED_INTERRUPT = 201
    TIMEOUT = 300
    UNSUPPORTED = 400
    UNSUPPORTED_IMAGE = 401
    UNSUPPORTED_PDF = 402
    REJECTED = 500

    _BY_VALUE: dict[int, "Status"] = {}

    @classmethod
    def _initialize(cls) -> None:
        by_value: dict[int, Status] = {}
        for name, value in list(cls.__dict__.items()):
            if name.isupper() and type(value) is int:
                member = int.__new__(cls, value)
                object.__setattr__(member, "_name", name)
                object.__setattr__(member, "_desc", None)
                setattr(cls, name, member)
                by_value[value] = member
        cls._BY_VALUE = by_value

    @classmethod
    def members(cls) -> tuple["Status", ...]:
        return tuple(cls._BY_VALUE.values())

    def __new__(cls, value: int, desc: str | None = None) -> "Status":
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"Status value must be an int, got {type(value).__name__}")
        raw = int(value)
        if raw not in cls._BY_VALUE:
            raise ValueError(f"{raw} is not a valid Status")
        canonical = cls._BY_VALUE[raw]
        if desc is None:
            return canonical
        return canonical(desc)

    def __call__(self, desc: str) -> "Status":
        if not isinstance(desc, str):
            raise TypeError("Status description must be a string")
        cleaned = " ".join(desc.split())
        if not cleaned:
            raise ValueError("Status description must not be empty")
        instance = int.__new__(type(self), int(self))
        object.__setattr__(instance, "_name", self._name)
        object.__setattr__(instance, "_desc", cleaned)
        return instance

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Status is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Status is immutable")

    def __reduce__(self):
        if self._desc is None:
            return (type(self), (int(self),))
        return (type(self), (int(self), self._desc))

    @property
    def name(self) -> str:
        return self._name

    @property
    def value(self) -> int:
        return int(self)

    @property
    def desc(self) -> str | None:
        return self._desc

    def base(self) -> "Status":
        if self < 100:
            return self._BY_VALUE.get(int(self), self)
        return self._BY_VALUE.get(int(self) // 100 * 100, self._BY_VALUE.get(int(self), self))

    def __repr__(self) -> str:
        if self._desc is None:
            return f"<Status.{self._name}: {int(self)}>"
        return f"<Status.{self._name}: {int(self)} ({self._desc!r})>"


Status._initialize()


JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)


class Json:
    """Handle strict JSON values, text and files."""

    @staticmethod
    def validate(value: object) -> None:
        """Check an in-memory value without modifying or copying it."""
        active = set()

        def visit(item):
            kind = type(item)
            if item is None or kind in (str, bool, int):
                return
            if kind is float:
                if not math.isfinite(item):
                    raise ValueError("Non-finite JSON number")
                return
            identity = id(item)
            if identity in active:
                raise ValueError("Circular reference in JSON value")
            # Track only ancestors so that shared, acyclic subtrees are allowed.
            active.add(identity)
            if isinstance(item, Mapping):
                for key, child in item.items():
                    if not isinstance(key, str):
                        raise ValueError("JSON object keys must be strings")
                    visit(child)
            elif isinstance(item, list):
                for child in item:
                    visit(child)
            else:
                raise ValueError("value must be JSON")
            active.remove(identity)

        try:
            visit(value)
        except RecursionError as error:
            raise ValueError("JSON value is nested too deeply") from error

    @staticmethod
    def expectKeys(value: object, keys: Iterable[str]) -> None:
        if not isinstance(value, Mapping) or set(value) != set(keys):
            raise ValueError("invalid document fields")

    @staticmethod
    def copy(value: object) -> JsonValue:
        """Check and copy an in-memory value, normalizing mappings to dicts."""
        Json.validate(value)

        def clone(item):
            if isinstance(item, Mapping):
                mapping = {}
                for key, child in item.items():
                    mapping[key] = clone(child)
                return mapping
            if isinstance(item, list):
                array = []
                for child in item:
                    array.append(clone(child))
                return array
            return item

        try:
            return clone(value)
        except RecursionError as error:
            raise ValueError("JSON value is nested too deeply") from error

    @staticmethod
    def decode(text: str, index: int = 0) -> tuple[JsonValue, int]:
        """Decode one value starting at index, returning its exclusive end."""
        if not isinstance(text, str):
            raise TypeError("JSON text must be a string")

        def objectPairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"Duplicate JSON key: {key!r}")
                result[key] = value
            return result

        def invalidConstant(token):
            raise ValueError(f"Invalid JSON constant: {token}")

        def finiteFloat(token):
            number = float(token)
            if not math.isfinite(number):
                raise ValueError("Non-finite JSON number")
            return number

        decoder = json.JSONDecoder(object_pairs_hook=objectPairs,
                                   parse_constant=invalidConstant, parse_float=finiteFloat)
        return decoder.raw_decode(text, index)

    @staticmethod
    def loads(text: str, *, jsonc: bool = False) -> JsonValue:
        if not isinstance(text, str):
            raise TypeError("JSON text must be a string")

        if jsonc:
            # Preserve strings and token boundaries; the decoder checks the grammar.
            chunks = []
            index = 0
            previous = None
            trailing = None
            while index < len(text):
                char = text[index]
                if text.startswith("//", index):
                    index += 2
                    while index < len(text) and text[index] not in "\r\n":
                        index += 1
                    chunks.append(" ")
                    continue
                if text.startswith("/*", index):
                    end = text.find("*/", index + 2)
                    if end < 0:
                        raise ValueError("Unterminated JSONC comment")
                    index = end + 2
                    chunks.append(" ")
                    continue
                end = index + 1
                if char == '"':
                    _, end = json.decoder.scanstring(text, end)
                if char not in " \t\r\n":
                    if char in "]}" and trailing is not None:
                        chunks[trailing] = " "
                    trailing = (len(chunks) if char == "," and previous is not None
                                and previous not in "{[,:" else None)
                    previous = char
                chunks.append(text[index:end])
                index = end
            text = "".join(chunks)

        whitespace = " \t\r\n"
        value, end = Json.decode(text, len(text) - len(text.lstrip(whitespace)))
        if text[end:].strip(whitespace):
            raise json.JSONDecodeError("Extra data", text, end)
        return value

    @staticmethod
    def readFile(path: str | Path, *, jsonc: bool = False) -> JsonValue:
        if not isinstance(path, (str, Path)):
            raise TypeError("JSON path must be a path")
        if isinstance(path, str) and not path.strip():
            raise ValueError("JSON path must not be empty")
        target = Path(path)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"JSON path must be a regular file: {target}")
        try:
            return Json.loads(target.read_bytes().decode("utf-8"), jsonc=jsonc)
        except FileNotFoundError as error:
            raise FileNotFoundError(f"JSON file not found: {target}") from error
        except ValueError as error:
            raise ValueError(f"Invalid JSON file: {target}") from error

    @staticmethod
    def writeFile(path: str | Path, value: JsonValue) -> None:
        if not isinstance(path, (str, Path)):
            raise TypeError("JSON path must be a path")
        if isinstance(path, str) and not path.strip():
            raise ValueError("JSON path must not be empty")
        target = Path(path)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"JSON path must be a regular file: {target}")
        data = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".agentrig-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
