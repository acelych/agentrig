"""Records shared by all participants in one Agent run."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Condition
from typing import TYPE_CHECKING

from .context import TurnContext
from .misc import JsonValue, Status

if TYPE_CHECKING:
    from ..clits import CliToolResult
    from .context import AgentContext


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """A session status or the delivery of one original turn."""

    status: Status
    turn: TurnContext | None = None
    session_id: str | None = None
    timestamp: datetime = field(init=False, compare=False, default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not isinstance(self.status, Status):
            raise TypeError("event status must be a Status member")
        if self.status is Status.FAILED_CLEANUP:
            raise ValueError("FAILED_CLEANUP is only valid for CliToolResult")
        if self.status is Status.UPDATED:
            if not isinstance(self.turn, TurnContext):
                raise TypeError("UPDATED requires a TurnContext")
        elif self.turn is not None:
            raise ValueError("only UPDATED can carry a turn")
        if self.session_id is not None and (not isinstance(self.session_id, str) or not self.session_id):
            raise ValueError("session_id must be a nonempty string or None")
        if self.session_id is not None and self.status is not self.status.base():
            raise ValueError("child session events cannot carry a specialized terminal status")


class AgentResult:
    def __init__(self):
        self.status = Status.PENDING
        self.token_usage: int | None = None
        self.subagent_ctxs: dict[str, AgentContext] = {}
        self.clits: dict[str, CliToolResult] = {}
        self.events: list[AgentEvent] = []
        self._condition = Condition()
        self._finished = False
        self._clits_names: set[str] = set()

    def _publish(self, status: Status, turn: TurnContext | None = None, session_id: str | None = None) -> None:
        with self._condition:
            event = AgentEvent(status, turn, session_id)
            if session_id is None:
                if status is Status.RUNNING:
                    self.status = status
                elif status not in (Status.PENDING, Status.UPDATED):
                    self.status = status
                    self._finished = True
            self.events.append(event)
            self._condition.notify_all()

    def join(self) -> AgentResult:
        """Wait for this round to finish and return the same record."""
        with self._condition:
            self._condition.wait_for(lambda: self._finished)
        return self

    def getTurns(self, session_id: str | None = None) -> list[TurnContext]:
        """Return the turns delivered so far for the selected session."""
        with self._condition:
            return [event.turn for event in self.events
                    if event.session_id == session_id and event.turn is not None]

    def getClitsIter(self, clits_name: str) -> Iterator[JsonValue]:
        with self._condition:
            if clits_name not in self._clits_names and clits_name not in self.clits:
                raise KeyError(clits_name)

        def iterate() -> Iterator[JsonValue]:
            with self._condition:
                self._condition.wait_for(lambda: clits_name in self.clits or self._finished)
                tool = self.clits.get(clits_name)
            if tool is None:
                return

            index = 0
            while True:
                with tool._condition:
                    while index >= len(tool.answers):
                        if tool.status not in (Status.PENDING, Status.RUNNING):
                            return
                        tool._condition.wait()
                    answer = tool.answers[index]
                    index += 1
                yield answer

        return iterate()

    def getEventIter(self) -> Iterator[AgentEvent]:
        index = 0
        while True:
            with self._condition:
                self._condition.wait_for(lambda: index < len(self.events) or self._finished)
                if index == len(self.events):
                    return
                event = self.events[index]
                index += 1
            yield event
