"""Shared execution status and JSON value types."""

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
