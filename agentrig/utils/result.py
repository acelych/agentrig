"""Mutable record shared by all participants in one Agent run."""

from pathlib import Path
from enum import Enum


class AgentResultStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNSUPPORTED = "unsupported"


class AgentResult:
    def __init__(self):
        self.status = AgentResultStatus.PENDING
        self.text = ""
        self.error = None
        self.artifacts = {}
        self.context_id = ""
        self.added_turn_ids = ()
        self._started = False

    @property
    def complete(self):
        return self.status is AgentResultStatus.SUCCEEDED

    @property
    def turns(self):
        return len(self.added_turn_ids)

    def markRunning(self):
        self.status = AgentResultStatus.RUNNING
        self.error = None
        self._started = True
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

    def markSucceeded(self):
        self.status = AgentResultStatus.SUCCEEDED
        self.error = None
        return self

    def markFailed(self, error):
        if not isinstance(error, str) or not error:
            raise ValueError("failure requires error")
        self.status, self.error = AgentResultStatus.FAILED, error
        return self

    def markCancelled(self):
        self.status = AgentResultStatus.CANCELLED
        self.error = None
        return self

    def markUnsupported(self, error):
        if not isinstance(error, str) or not error:
            raise ValueError("unsupported requires an error")
        self.status, self.error = AgentResultStatus.UNSUPPORTED, error
        return self

    def setContextTurns(self, context_id, turn_ids):
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("context_id must be a nonempty string")
        if not isinstance(turn_ids, (tuple, list)) or any(not isinstance(value, str) or not value for value in turn_ids) or len(set(turn_ids)) != len(turn_ids):
            raise ValueError("turn_ids must contain unique nonempty strings")
        self.context_id, self.added_turn_ids = context_id, tuple(turn_ids)
        return self
