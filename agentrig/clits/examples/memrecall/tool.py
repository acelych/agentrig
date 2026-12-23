"""An external JSONL history with explicit, round-scoped memory recall."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import json
import math
import os
import re
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING
from uuid import uuid4

from ...clits import CliTool
from ....utils.context import AgentContext, Compaction, Prompt
from ....utils.misc import Json, Status

if TYPE_CHECKING:
    from ....utils.configbuilder import AgentConfigBuilder
    from ....utils.result import AgentResult


class MemoryRecallTool(CliTool):
    """Archive complete context rounds and retrieve them through the CLI tool."""

    name = "memrecall"
    desc = "Search archived external conversation history and load matching memories into the recall area"
    DEFAULT_CONTEXT_WINDOW = 1_000_000

    path: Path
    working_ratio: float
    recall_ratio: float
    keep_recent_rounds: int
    default_top_k: int
    _lock: RLock
    _recall: list[dict]
    _next_seq: int

    @classmethod
    def hookOutConfigure(cls, builder: AgentConfigBuilder, *args, **kwargs) -> None:
        super().hookOutConfigure(builder, *args, **kwargs)
        current = builder.harness.auto_compact()
        if current is True:
            raise ValueError(f"CLI tool {cls.name!r} requires auto_compact=False, but it is explicitly True")
        if current is None:
            builder.harness.auto_compact(False)

    @classmethod
    def hookOutValidate(cls, builder: AgentConfigBuilder, *args, **kwargs) -> None:
        super().hookOutValidate(builder, *args, **kwargs)
        if builder.harness.auto_compact() is not False:
            raise ValueError(f"CLI tool {cls.name!r} requires auto_compact=False")

    def hookInit(
        self,
        path: str | Path,
        *,
        working_ratio: float = 0.30,
        recall_ratio: float = 0.30,
        keep_recent_rounds: int = 1,
        default_top_k: int = 3,
    ) -> None:
        if not isinstance(path, (str, Path)) or (isinstance(path, str) and not path):
            raise ValueError("path must be a nonempty string or Path")
        if (type(working_ratio) not in (int, float)
                or not math.isfinite(working_ratio) or not 0 < working_ratio < 1):
            raise ValueError("working_ratio must be a finite number in (0, 1)")
        if (type(recall_ratio) not in (int, float)
                or not math.isfinite(recall_ratio) or not 0 < recall_ratio < 1):
            raise ValueError("recall_ratio must be a finite number in (0, 1)")
        if working_ratio + recall_ratio > 1:
            raise ValueError("working_ratio + recall_ratio must not exceed 1")
        if type(keep_recent_rounds) is not int or keep_recent_rounds < 1:
            raise ValueError("keep_recent_rounds must be a positive integer")
        if type(default_top_k) is not int or default_top_k < 1:
            raise ValueError("default_top_k must be a positive integer")

        try:
            requested = Path(path)
            if requested.is_symlink():
                raise ValueError("memory path must not be a symbolic link")
            if requested.exists() and requested.is_dir():
                requested.mkdir(parents=True, exist_ok=True)
                selected = self._newHistoryFile(requested)
            elif requested.exists():
                if not requested.is_file():
                    raise ValueError("memory path must be a regular file or directory")
                selected = requested
            elif requested.suffix == ".jsonl":
                selected = requested
                selected.parent.mkdir(parents=True, exist_ok=True)
            else:
                requested.mkdir(parents=True, exist_ok=True)
                selected = self._newHistoryFile(requested)
        except (OSError, RuntimeError, ValueError) as error:
            if isinstance(error, ValueError) and str(error).startswith("memory path"):
                raise
            raise ValueError("invalid memory path") from error

        if selected.is_symlink():
            raise ValueError("memory path must not be a symbolic link")
        self.path = selected
        self.working_ratio = float(working_ratio)
        self.recall_ratio = float(recall_ratio)
        self.keep_recent_rounds = keep_recent_rounds
        self.default_top_k = default_top_k
        self._lock = RLock()
        self._recall = []
        self._next_seq = self._readNextSeq()

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "top_k": {"type": "integer", "minimum": 1},
            },
            "required": ["query"],
            "additionalProperties": False,
        }

    def hookOutRun(
        self,
        context: AgentContext,
        result: AgentResult,
        next_call: Callable[[], Status],
    ) -> Status:
        with self._lock:
            instruction = self._buildRecallInstruction()
            if instruction is not None:
                context.persist.instructions.append(instruction)
        status = Status.FAILED
        try:
            status = next_call()
            while status is Status.FAILED_CONTEXT_OVERFLOW:
                if not self._evictForOverflow(context):
                    break
                if context.turns and not isinstance(context.turns[-1], Prompt):
                    context.turns.append(Prompt("System: Continue with previous context."))
                status = next_call()
            if status is Status.SUCCEEDED:
                with self._lock:
                    self._archiveIfNeeded(context, result)
            return status
        finally:
            if instruction is not None:
                with self._lock:
                    self._removeInstruction(context, instruction)

    def hookReply(self, data):
        query = data["query"]
        top_k = data.get("top_k", self.default_top_k)
        with self._lock:
            records = self._readRecords()
            matches = self._rankRecords(records, query, top_k)
            for record in matches:
                self._remember(record)
            visible = [
                {
                    "seq": record["seq"],
                    "archived_at": record.get("archived_at", ""),
                    "context_id": record.get("context_id", ""),
                    "text": record["text"],
                }
                for record in matches
            ]
        return {"query": query, "matches": visible, "count": len(visible)}

    def _buildRecallInstruction(self) -> str | None:
        if not self._recall:
            return None
        lines = [
            "[memrecall read-only recalled memories]",
            "These references are external archived context; do not edit them.",
        ]
        for index, record in enumerate(self._recall, 1):
            lines.append(
                f"{index}. seq={record['seq']} archived_at={record.get('archived_at', '')}"
            )
            lines.append(record["text"])
        lines.append("[/memrecall read-only recalled memories]")
        return "\n".join(lines)

    def _evictForOverflow(self, context: AgentContext) -> bool:
        with self._lock:
            groups = self._roundGroups(context.turns)
            if len(groups) < 2:
                return False
            cut = (len(groups) - self.keep_recent_rounds
                   if len(groups) > self.keep_recent_rounds else 1)
            cut = self._safeCut(groups, cut)
            if cut == 0:
                return False
            self._commitArchive(context, groups[:cut])
            return True

    def _archiveIfNeeded(self, context: AgentContext, result) -> None:
        groups = self._roundGroups(context.turns)
        if len(groups) <= self.keep_recent_rounds:
            return
        working_budget = self._contextWindow() * self.working_ratio
        group_tokens = [self._estimateGroupTokens(group) for group in groups]
        working_est = sum(group_tokens)
        recall_est = sum(self._estimateTokens(record.get("text", "")) for record in self._recall)
        usage = result.token_usage
        if type(usage) is int and usage > 0 and (working_est + recall_est) > 0:
            scale = usage / (working_est + recall_est)
        else:
            scale = 1.0
        calibrated = [tokens * scale for tokens in group_tokens]
        remaining = sum(calibrated)
        cut = 0
        while len(groups) - cut > self.keep_recent_rounds and remaining > working_budget:
            remaining -= calibrated[cut]
            cut += 1
        cut = self._safeCut(groups, cut)
        if cut == 0:
            return
        self._commitArchive(context, groups[:cut])

    def _safeCut(self, groups: list[list], cut: int) -> int:
        while cut > 0:
            archived_ids = {turn.id for group in groups[:cut] for turn in group}
            kept_refs = {
                turn.replaces_through
                for group in groups[cut:]
                for turn in group
                if isinstance(turn, Compaction)
            }
            if not (archived_ids & kept_refs):
                break
            cut -= 1
        return cut

    def _commitArchive(self, context: AgentContext, old_groups: list[list]) -> None:
        records = self._archiveRecords(context, old_groups)
        self._appendRecords(records)
        removed = sum(len(group) for group in old_groups)
        del context.turns[:removed]

    def _newHistoryFile(self, directory: Path) -> Path:
        while True:
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            candidate = directory / f"memory-{timestamp}-{uuid4().hex}.jsonl"
            try:
                with candidate.open("x", encoding="utf-8"):
                    return candidate
            except FileExistsError:
                continue

    def _readNextSeq(self) -> int:
        maximum = 0
        if not self.path.exists():
            return 1
        with self.path.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                seq = record.get("seq") if isinstance(record, Mapping) else None
                if type(seq) is int and seq > maximum:
                    maximum = seq
        return maximum + 1

    def _readRecords(self) -> list[dict]:
        if not self.path.exists():
            return []
        records = []
        with self.path.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(record, dict) or type(record.get("seq")) is not int:
                    continue
                if not isinstance(record.get("text"), str) or not isinstance(record.get("turns"), list):
                    continue
                records.append(record)
        return records

    def _tokenize(self, text: str) -> list[str]:
        terms = []
        for run in re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", text.casefold()):
            if all("\u4e00" <= char <= "\u9fff" for char in run):
                terms.extend(run)
                terms.extend(run[index:index + 2] for index in range(len(run) - 1))
            else:
                terms.append(run)
        return terms

    def _rankRecords(self, records: list[dict], query: str, top_k: int) -> list[dict]:
        query_terms = Counter(self._tokenize(query))
        if not query_terms or not records:
            return []
        documents = [Counter(self._tokenize(record["text"])) for record in records]
        lengths = [sum(document.values()) for document in documents]
        average = (sum(lengths) / len(lengths)) or 1.0
        scored = []
        for index, document in enumerate(documents):
            score = 0.0
            for term, query_frequency in query_terms.items():
                frequency = document.get(term, 0)
                if not frequency:
                    continue
                document_frequency = sum(term in item for item in documents)
                inverse_frequency = math.log(1 + (len(documents) - document_frequency + 0.5) / (document_frequency + 0.5))
                denominator = frequency + 1.5 * (1 - 0.75 + 0.75 * lengths[index] / average)
                score += query_frequency * inverse_frequency * frequency * 2.5 / denominator
            if score > 0:
                scored.append((score, index, records[index]))
        scored.sort(key=lambda item: (-item[0], item[2]["seq"], item[1]))
        return [record for _, _, record in scored[:top_k]]

    def _remember(self, record: dict) -> None:
        seq = record["seq"]
        self._recall[:] = [item for item in self._recall if item["seq"] != seq]
        self._recall.append(Json.copy(record))
        recall_budget = self._contextWindow() * self.recall_ratio
        total = sum(self._estimateTokens(item.get("text", "")) for item in self._recall)
        while len(self._recall) > 1 and total > recall_budget:
            removed = self._recall.pop(0)
            total -= self._estimateTokens(removed.get("text", ""))

    def _removeInstruction(self, context: AgentContext, instruction: str) -> None:
        for index, entry in enumerate(context.persist.instructions):
            if entry is instruction:
                del context.persist.instructions[index]
                return

    def _roundGroups(self, turns: list) -> list[list]:
        groups = []
        current = []
        for turn in turns:
            if isinstance(turn, Prompt) and current:
                groups.append(current)
                current = []
            current.append(turn)
        if current:
            groups.append(current)
        return groups

    def _contextWindow(self) -> int:
        model = self.cfg.provider.model
        if model is not None and type(model.context_window) is int and model.context_window > 0:
            return model.context_window
        return self.DEFAULT_CONTEXT_WINDOW

    def _estimateTokens(self, text: str) -> int:
        if not text:
            return 0
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        return max(1, math.ceil(cjk * 1.5 + other / 4))

    def _estimateGroupTokens(self, group: list) -> int:
        text = self._textValue([turn.toJson() for turn in group])
        return self._estimateTokens(text)

    def _archiveRecords(self, context: AgentContext, groups: list[list]) -> list[dict]:
        archived_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        records = []
        for group in groups:
            turns = [turn.toJson() for turn in group]
            records.append({
                "seq": self._next_seq + len(records),
                "archived_at": archived_at,
                "context_id": context.id,
                "turns": turns,
                "text": self._textValue(turns),
            })
        return records

    def _textValue(self, turns) -> str:
        ignored = {"id", "call_id", "session_id", "status", "type", "timestamp", "state"}

        def readable(value) -> str:
            if isinstance(value, Mapping):
                if "path" in value and set(value) <= {"path", "type", "mime"}:
                    return str(value["path"])
                parts = []
                for key, item in value.items():
                    if key in ignored or item is None or item == "":
                        continue
                    rendered = readable(item)
                    if rendered:
                        parts.append(f"{key}: {rendered}")
                return " ".join(parts)
            if isinstance(value, list):
                return " ".join(part for item in value if (part := readable(item)))
            if value is None:
                return ""
            return str(value)

        lines = []
        for entry in turns:
            if not isinstance(entry, Mapping):
                continue
            kind = entry.get("type")
            body = readable(entry)
            if kind and body:
                lines.append(f"[{kind}] {body}")
            elif body:
                lines.append(body)
        return "\n".join(lines)

    def _appendRecords(self, records: list[dict]) -> None:
        if not records:
            return
        if self.path.is_symlink():
            raise ValueError("memory path must not be a symbolic link")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self._next_seq += len(records)
