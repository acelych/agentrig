"""Shared execution status and JSON text parsing."""

import json
import math
from enum import IntEnum
from typing import TypeAlias


class Status(IntEnum):
    SUCCEEDED = 0
    FAILED = 1
    CANCELLED = 2
    TIMEOUT = 3
    REJECTED = 4
    UNSUPPORTED = 5
    PENDING = 6
    RUNNING = 7


JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)


class Json:
    """Decode a complete JSON value, with optional JSONC syntax."""

    @staticmethod
    def loads(text: str, *, jsonc: bool = False) -> JsonValue:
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

        return json.loads(text, object_pairs_hook=objectPairs,
                          parse_constant=invalidConstant, parse_float=finiteFloat)
