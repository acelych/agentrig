"""Mutable record shared by all participants in one Agent run."""

from __future__ import annotations

from collections.abc import Iterator
from threading import Condition
from typing import TYPE_CHECKING

from .misc import JsonValue, Status

if TYPE_CHECKING:
    from ..clits import CliToolResult
    from .context import AgentContext, TurnContext


class AgentResult:
    def __init__(self):
        self.status = Status.PENDING
        self.turns: list[TurnContext] = []
        self.subagent_ctxs: dict[str, AgentContext] = {}
        self.clits: dict[str, CliToolResult] = {}
        self.events: list[tuple[Status, str | None]] = []
        self._condition = Condition()
        self._finished = False
        self._clits_names: set[str] = set()

    def _publish(self, status: Status, session_id: str | None = None) -> None:
        with self._condition:
            if session_id is None:
                if status is Status.RUNNING:
                    self.status = status
                elif status not in (Status.PENDING, Status.UPDATED):
                    self.status = status
                    self._finished = True
            self.events.append((status, session_id))
            self._condition.notify_all()

    def getTurnsIter(self, session_id: str | None = None) -> Iterator[TurnContext]:
        index = event_index = 0
        while True:
            with self._condition:
                while True:
                    turns = self.turns
                    if session_id is not None:
                        context = self.subagent_ctxs.get(session_id)
                        turns = context.turns if context is not None else ()
                    if index < len(turns):
                        turn = turns[index]
                        index += 1
                        break
                    if self._finished:
                        return
                    if session_id is not None:
                        while event_index < len(self.events):
                            status, source = self.events[event_index]
                            event_index += 1
                            if source == session_id and status not in (Status.PENDING, Status.RUNNING, Status.UPDATED):
                                return
                    self._condition.wait()
            yield turn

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

    def getEventIter(self) -> Iterator[tuple[Status, str | None]]:
        index = 0
        while True:
            with self._condition:
                self._condition.wait_for(lambda: index < len(self.events))
                event = self.events[index]
                index += 1
            yield event
