"""Mutable record shared by all participants in one Agent run."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from .status import Status

if TYPE_CHECKING:
    from ..clits import CliToolResult


class AgentResult:
    def __init__(self):
        self.status: Status = Status.PENDING
        self.text = ""
        self.error = None
        self.artifacts = {}
        self.cli_tools: dict[str, CliToolResult] = {}
        self.context_id = ""
        self.added_turn_ids = ()
        self.started = False

    @property
    def complete(self):
        return self.status is Status.SUCCEEDED

    @property
    def turns(self):
        return len(self.added_turn_ids)

    def markRunning(self):
        self.status = Status.RUNNING
        self.error = None
        self.started = True
        return self

    def appendText(self, text):
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        self.text += text
        return self

    def addArtifact(self, name, path):
        if not isinstance(name, str) or not name:
            raise ValueError("artifact name must be a nonempty string")
        if not isinstance(path, (str, Path)):
            raise TypeError("artifact path must be str or Path")
        self.artifacts[name] = Path(path)
        return self

    def setCliTools(self, results: Mapping[str, CliToolResult]) -> AgentResult:
        from ..clits import CliToolResult

        if not isinstance(results, Mapping):
            raise TypeError("CLI tool results must be a mapping")
        snapshot = dict(results)
        for name, result in snapshot.items():
            if not isinstance(name, str):
                raise TypeError("CLI tool result keys must be strings")
            if not isinstance(result, CliToolResult):
                raise TypeError("CLI tool result values must be CliToolResult instances")
            if not name or name != result.name:
                raise ValueError("CLI tool result keys must be nonempty and match the result name")
        self.cli_tools = snapshot
        return self

    def markSucceeded(self):
        self.status = Status.SUCCEEDED
        self.error = None
        return self

    def markFailed(self, error):
        if not isinstance(error, str) or not error:
            raise ValueError("failure requires error")
        self.status, self.error = Status.FAILED, error
        return self

    def markCancelled(self):
        self.status = Status.CANCELLED
        self.error = None
        return self

    def markRejected(self, error):
        if not isinstance(error, str) or not error:
            raise ValueError("rejection requires an error")
        self.status, self.error = Status.REJECTED, error
        return self

    def markUnsupported(self, error):
        if not isinstance(error, str) or not error:
            raise ValueError("unsupported requires an error")
        self.status, self.error = Status.UNSUPPORTED, error
        return self

    def setContextTurns(self, context_id, turn_ids):
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("context_id must be a nonempty string")
        if not isinstance(turn_ids, (tuple, list)) or any(not isinstance(value, str) or not value for value in turn_ids) or len(set(turn_ids)) != len(turn_ids):
            raise ValueError("turn_ids must contain unique nonempty strings")
        self.context_id, self.added_turn_ids = context_id, tuple(turn_ids)
        return self
