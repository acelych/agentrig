"""Shared execution status and JSON value, text and file operations."""

import json
import math
import os
import tempfile
from collections.abc import Mapping
from enum import IntEnum
from pathlib import Path
from typing import TypeAlias


class Status(IntEnum):
    SUCCEEDED = 0
    PENDING = 6
    RUNNING = 7
    UPDATED = 8
    FAILED = 100
    CANCELLED = 200
    TIMEOUT = 300
    UNSUPPORTED = 400
    REJECTED = 500

    def base(self) -> "Status":
        if self < 100:
            return self
        return Status._value2member_map_.get(self // 100 * 100, self)


JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)


class Json:
    """Handle strict JSON values, text and files."""

    @staticmethod
    def validate(value: object) -> None:
        """Check an in-memory value without modifying or copying it."""
        active = set()
        stack = []
        exhausted = object()

        def mappingValues(mapping):
            for key, item in mapping.items():
                if not isinstance(key, str):
                    raise ValueError("JSON object keys must be strings")
                yield item

        def visit(item):
            kind = type(item)
            if item is None or kind in (str, bool, int):
                return
            if kind is float:
                if not math.isfinite(item):
                    raise ValueError("Non-finite JSON number")
                return
            if id(item) in active:
                raise ValueError("Circular reference in JSON value")
            if isinstance(item, Mapping):
                children = mappingValues(item)
            elif isinstance(item, list):
                children = iter(item)
            else:
                raise ValueError("value must be JSON")
            # Track only ancestors so that shared, acyclic subtrees are allowed.
            active.add(id(item))
            stack.append((item, children))

        visit(value)
        while stack:
            source, children = stack[-1]
            item = next(children, exhausted)
            if item is exhausted:
                active.remove(id(source))
                stack.pop()
            else:
                visit(item)

    @staticmethod
    def copy(value: object) -> JsonValue:
        """Check and copy an in-memory value, normalizing mappings to dicts."""
        Json.validate(value)
        pending = []

        def newValue(item):
            if isinstance(item, Mapping):
                target = {}
            elif isinstance(item, list):
                target = []
            else:
                return item
            pending.append((item, target))
            return target

        root = newValue(value)
        while pending:
            source, target = pending.pop()
            if isinstance(target, dict):
                target.update((key, newValue(item)) for key, item in source.items())
            else:
                target.extend(newValue(item) for item in source)
        return root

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
