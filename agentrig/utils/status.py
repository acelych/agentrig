"""Shared execution status vocabulary."""

from enum import IntEnum


class Status(IntEnum):
    SUCCEEDED = 0
    FAILED = 1
    CANCELLED = 2
    TIMEOUT = 3
    REJECTED = 4
    UNSUPPORTED = 5
    PENDING = 6
    RUNNING = 7
