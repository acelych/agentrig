"""Append-only proposal journal for the repository's design review tool."""

import json
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_SH, flock
from pathlib import Path
from typing import BinaryIO
from unicodedata import category


class Board:
    """Read and update one UTF-8 JSONL journal under POSIX file locks."""

    _payload_keys = {
        "create": {"title", "reason", "solutions"},
        "update": {"title", "reason", "solutions"},
        "reply": {"comment", "solutions"},
        "delete": set(),
        "approve": {"choice"},
        "comment": {"comment"},
        "deny": {"comment", "final"},
        "complete": {"report"},
    }
    _allowed_actions = {
        "pending": {"update", "reply", "delete", "approve", "comment", "deny"},
        "returned": {"reply", "delete"},
        "approved": {"complete"},
    }
    _status_labels = {
        "pending": "待审",
        "returned": "退回",
        "approved": "通过",
        "denied": "拒绝",
        "completed": "已完成",
        "deleted": "撤下",
    }

    def __init__(self, path: Path):
        if not isinstance(path, Path):
            raise ValueError("清单路径必须是 Path")
        self._path = path

    def all(self) -> list[dict]:
        try:
            journal = self._path.open("rb")
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法打开议案清单：{exc}") from exc
        try:
            with journal:
                flock(journal.fileno(), LOCK_SH)
                proposals, _ = self._read(journal)
        except OSError as exc:
            raise ValueError(f"无法读取议案清单：{exc}") from exc
        return list(proposals.values())

    def get(self, id: int) -> dict:
        self._positiveInt(id, "议案编号")
        for proposal in self.all():
            if proposal["id"] == id:
                return proposal
        raise ValueError(f"议案 {id} 不存在")

    def create(self, title: str, reason: str, solutions: list[str]) -> dict:
        self._text(title, "标题")
        self._text(reason, "背景")
        self._solutions(solutions)
        return self._append("create", title=title, reason=reason, solutions=solutions)

    def update(self, id: int, title: str | None = None, reason: str | None = None,
               solutions: list[str] | None = None) -> dict:
        content = {"title": title, "reason": reason, "solutions": solutions}
        if all(value is None for value in content.values()):
            raise ValueError("修订须提供标题、背景或方案")
        return self._append("update", id, **content)

    def reply(self, id: int, comment: str = "", solutions: list[str] | None = None) -> dict:
        return self._append("reply", id, comment=comment,
                            solutions=[] if solutions is None else solutions)

    def delete(self, id: int) -> dict:
        return self._append("delete", id)

    def approve(self, id: int, choice: int, rev: int) -> dict:
        return self._append("approve", id, reviewed_rev=rev, choice=choice)

    def comment(self, id: int, comment: str, rev: int) -> dict:
        return self._append("comment", id, reviewed_rev=rev, comment=comment)

    def deny(self, id: int, comment: str, rev: int) -> dict:
        return self._append("deny", id, reviewed_rev=rev, comment=comment, final=True)

    def check(self, id: int) -> dict:
        proposal = self.get(id)
        status = proposal["status"]
        if status != "approved":
            raise ValueError(f"议案 {id} 当前状态为{self._status_labels[status]}（{status}），不能实施")
        choice = proposal["choice"]
        return {"id": id, "rev": proposal["rev"], "title": proposal["title"],
                "choice": choice, "solution": proposal["solutions"][choice - 1]}

    def complete(self, id: int, report: str) -> dict:
        return self._append("complete", id, report=report)

    def _append(self, action: str, id: int | None = None, *,
                reviewed_rev: int | None = None, **content) -> dict:
        creating = action == "create"
        if not creating:
            self._positiveInt(id, "议案编号")
        try:
            journal = self._path.open("a+b" if creating else "r+b")
        except FileNotFoundError as exc:
            message = "议案清单所在目录不存在" if creating else f"议案 {id} 不存在"
            raise ValueError(message) from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法打开议案清单：{exc}") from exc
        try:
            with journal:
                flock(journal.fileno(), LOCK_EX)
                proposals, needs_newline = self._read(journal)
                if creating:
                    id = max(proposals, default=0) + 1
                    rev = 1
                else:
                    proposal = proposals.get(id)
                    if proposal is None:
                        raise ValueError(f"议案 {id} 不存在")
                    rev = proposal["rev"] + 1
                    if action in ("approve", "comment", "deny"):
                        self._positiveInt(reviewed_rev, "审阅版本")
                        if reviewed_rev != proposal["rev"]:
                            raise ValueError("审阅版本已过期，请重新读取议案")
                    if action == "update":
                        content = {key: proposal[key] if value is None else value
                                   for key, value in content.items()}
                record = {"id": id, "rev": rev, "action": action,
                          "at": datetime.now(UTC).isoformat(), **content}
                proposal = self._apply(proposals, record)
                line = json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n"
                journal.seek(0, 2)
                journal.write((b"\n" if needs_newline else b"") + line)
                journal.flush()
                return proposal
        except OSError as exc:
            raise ValueError(f"无法写入议案清单：{exc}") from exc

    def _read(self, journal: BinaryIO) -> tuple[dict[int, dict], bool]:
        proposals = {}
        needs_newline = False
        journal.seek(0)
        for number, line in enumerate(journal, 1):
            try:
                record = json.loads(line.decode("utf-8"), object_pairs_hook=self._uniqueKeys)
                if isinstance(record, dict) and record.get("action") == "deny" and "final" not in record:
                    record["action"] = "comment"
                self._apply(proposals, record)
            except json.JSONDecodeError as exc:
                raise ValueError(f"清单第 {number} 行：无效的 JSON") from exc
            except UnicodeDecodeError as exc:
                raise ValueError(f"清单第 {number} 行：无效的 UTF-8") from exc
            except RecursionError as exc:
                raise ValueError(f"清单第 {number} 行：JSON 嵌套过深") from exc
            except ValueError as exc:
                raise ValueError(f"清单第 {number} 行：{exc}") from exc
            needs_newline = not line.endswith(b"\n")
        return proposals, needs_newline

    def _apply(self, proposals: dict[int, dict], record: dict) -> dict:
        action = record.get("action") if isinstance(record, dict) else None
        if not isinstance(action, str) or action not in self._payload_keys:
            raise ValueError("记录的操作类型无效")
        if record.keys() != {"id", "rev", "action", "at"} | self._payload_keys[action]:
            raise ValueError(f"{action} 记录的字段不完整或含有未知字段")
        id, rev = record["id"], record["rev"]
        self._positiveInt(id, "议案编号")
        self._positiveInt(rev, "版本")
        self._utcTimestamp(record["at"])

        if action == "create":
            if id in proposals or rev != 1:
                raise ValueError("创建记录重复使用议案编号或版本不是 1")
            proposal = {"id": id, "status": "pending", "choice": None,
                        "report": None, "history": []}
        else:
            proposal = proposals.get(id)
            if proposal is None or rev != proposal["rev"] + 1:
                raise ValueError("议案未创建或版本不连续")
            status = proposal["status"]
            if action not in self._allowed_actions.get(status, ()):
                raise ValueError(f"议案当前状态为{self._status_labels[status]}（{status}），不能执行 {action}")

        if action in ("create", "update"):
            if any(item["action"] == "comment" for item in proposal["history"]):
                raise ValueError("议案已经审阅，请通过回复补充")
            self._text(record["title"], "标题")
            self._text(record["reason"], "背景")
            self._solutions(record["solutions"])
            proposal.update(title=record["title"], reason=record["reason"],
                            solutions=record["solutions"].copy())
        elif action == "reply":
            comment, solutions = record["comment"], record["solutions"]
            self._text(comment, "评论", allow_empty=True)
            self._solutions(solutions, allow_empty=True)
            if not comment and not solutions:
                raise ValueError("回复须提供评论或新增方案")
            proposal["solutions"].extend(solutions)
            proposal["status"] = "pending"
        elif action == "approve":
            choice = record["choice"]
            self._positiveInt(choice, "方案编号")
            if choice > len(proposal["solutions"]):
                raise ValueError("选择的方案不存在")
            proposal.update(status="approved", choice=choice)
        elif action in ("comment", "deny"):
            if action == "deny" and record["final"] is not True:
                raise ValueError("拒绝记录的 final 必须为 true")
            self._text(record["comment"], "审阅评论")
            proposal["status"] = "returned" if action == "comment" else "denied"
        elif action == "complete":
            self._text(record["report"], "完成报告")
            proposal.update(status="completed", report=record["report"])
        elif action == "delete":
            proposal["status"] = "deleted"

        proposal["rev"] = rev
        proposal["history"].append(record)
        proposals[id] = proposal
        return proposal

    @staticmethod
    def _uniqueKeys(pairs: list[tuple]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("JSON 对象含有重复字段")
        return result

    @staticmethod
    def _utcTimestamp(value: str) -> None:
        try:
            if isinstance(value, str) and ("T" in value or " " in value):
                timestamp = datetime.fromisoformat(value)
                if timestamp.utcoffset() == UTC.utcoffset(None):
                    return
        except ValueError:
            pass
        raise ValueError("记录时间必须是 UTC ISO 时间")

    @staticmethod
    def _positiveInt(value: int, label: str) -> None:
        if type(value) is not int or value < 1:
            raise ValueError(f"{label}必须是正整数")

    @staticmethod
    def _text(value: str, label: str, *, allow_empty: bool = False) -> None:
        if not isinstance(value, str) or (not value.strip() and not (allow_empty and value == "")):
            raise ValueError(f"{label}必须是非空文本")
        if any(char not in "\t\n" and category(char) in {"Cc", "Cf", "Cs"} for char in value):
            raise ValueError(f"{label}含有控制字符或无效字符")

    def _solutions(self, values: list[str], *, allow_empty: bool = False) -> None:
        if not isinstance(values, list) or (not values and not allow_empty):
            raise ValueError("方案必须是文本列表，且须至少有一个方案")
        for value in values:
            self._text(value, "方案")
