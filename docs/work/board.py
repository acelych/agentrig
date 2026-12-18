"""Proposal journal for the repository's design review tool."""

import json
import os
from io import BytesIO
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from difflib import unified_diff
from fcntl import LOCK_EX, LOCK_SH, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from unicodedata import category


class Board:
    """Read and update one UTF-8 JSONL journal under POSIX file locks."""

    _payload_keys = {
        "create": {"title", "reason", "solutions"},
        "update": {"title", "reason", "solutions"},
        "reply": {"comment", "solutions"},
        "discussion": {"author", "comment"},
        "delete": set(),
        "approve": {"choice"},
        "comment": {"comment"},
        "deny": {"comment", "final"},
        "complete": {"report"},
    }
    _allowed_actions = {
        "pending": {"update", "reply", "discussion", "delete", "approve", "comment", "deny"},
        "returned": {"reply", "discussion", "delete"},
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

    def __init__(self, path: Path, *, expected_rev=None, dry_run=False):
        if not isinstance(path, Path):
            raise ValueError("清单路径必须是 Path")
        self._path = path
        self.expected_rev = expected_rev
        self.dry_run = dry_run
        self.preview = ""

    @contextmanager
    def _locked(self, mode, lock):
        while True:
            with self._path.open(mode) as journal:
                flock(journal.fileno(), lock)
                # A writer may have replaced the file while we waited for its lock.
                if os.path.samestat(os.fstat(journal.fileno()), self._path.stat()):
                    yield journal
                    return

    def all(self) -> list[dict]:
        try:
            with self._locked("rb", LOCK_SH) as journal:
                proposals, _ = self._read(journal)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ValueError(f"无法读取议案清单：{exc}") from exc
        return list(proposals.values())

    def get(self, id: int) -> dict:
        self._positiveInt(id, "议案编号")
        for proposal in self.all():
            if proposal["id"] == id:
                return proposal
        raise ValueError(f"议案 {id} 不存在")

    def create(self, title: str, reason: str, solutions: list[str | dict] | None = None) -> dict:
        self._text(title, "标题")
        self._text(reason, "背景")
        return self._append("create", title=title, reason=reason, solutions=[] if solutions is None else solutions)

    def update(self, id: int, title: str | None = None, reason: str | None = None) -> dict:
        if title is None and reason is None:
            raise ValueError("修订须提供标题或缘由")
        return self._append("update", id, title=title, reason=reason)

    def edit(self, id: int, number: int, solution: str | dict) -> dict:
        self._positiveInt(number, "方案编号")
        return self.solutions(id, "edit", number, solution)

    def add(self, id: int, solution: str | dict) -> dict:
        return self.solutions(id, "add", None, solution)

    def reply(self, id: int, comment: str) -> dict:
        return self._append("reply", id, comment=comment)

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
        plan = proposal["solutions"][choice - 1]
        return {"id": id, "rev": proposal["rev"], "title": proposal["title"],
                "choice": choice, **(plan if isinstance(plan, dict) else {"solution": plan})}

    def complete(self, id: int, report: str) -> dict:
        return self._append("complete", id, report=report)

    def _append(self, action: str, id: int | None = None, *,
                reviewed_rev: int | None = None, **content) -> dict:
        creating = action == "create"
        if not creating:
            self._positiveInt(id, "议案编号")
        if creating:
            self._text(content["title"], "标题")
            self._text(content["reason"], "背景")
            self._solutions(content["solutions"], allow_empty=True)
        if creating and self.dry_run and not self._path.exists():
            return self._commit(b"", [{"id": 1, "rev": 1, "action": action,
                                      "at": datetime.now(UTC).isoformat(), **content}], 1)
        try:
            with self._locked("a+b" if creating else "rb", LOCK_EX) as journal:
                proposals, _ = self._read(journal)
                if creating:
                    id = max(proposals, default=0) + 1
                    rev = 1
                else:
                    proposal = proposals.get(id)
                    if proposal is None:
                        raise ValueError(f"议案 {id} 不存在")
                    self._checkVersion(proposal)
                    rev = len(proposal["history"]) + 1
                    if action in ("approve", "comment", "deny"):
                        self._positiveInt(reviewed_rev, "审阅版本")
                        if reviewed_rev != proposal["rev"]:
                            raise ValueError("审阅版本已过期，请重新读取议案")
                    if action == "update":
                        content = {key: proposal[key] if value is None else value
                                   for key, value in content.items()}
                record = {"id": id, "rev": rev, "action": action,
                          "at": datetime.now(UTC).isoformat(), **content}
                journal.seek(0)
                return self._commit(journal.read(), [record], id)
        except OSError as exc:
            raise ValueError(f"无法写入议案清单：{exc}") from exc

    def _checkVersion(self, post):
        if self.expected_rev is not None and self.expected_rev != post["rev"]:
            raise ValueError(f"议案版本已过期，当前版本为 {post['rev']}")

    def _commit(self, original, records, id, *, replace=False):
        lines = original.splitlines(keepends=True)
        encoded = [json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in records]
        if replace:
            slots = [i for i, line in enumerate(lines) if json.loads(line)["id"] == id]
            for n, index in enumerate(slots):
                lines[index] = encoded[n] if n < len(encoded) else b""
            lines[slots[-1]+1:slots[-1]+1] = encoded[len(slots):]
        else:
            if original and not original.endswith(b"\n"):
                lines.append(b"\n")
            lines.extend(encoded)
        data = b"".join(lines)
        updated, _ = self._read(BytesIO(data))
        if self.dry_run:
            def display(raw):
                rows = [r for r in map(json.loads, raw.splitlines()) if r["id"] == id]
                return json.dumps(rows, ensure_ascii=False, indent=2).splitlines()
            self.preview = "\n".join(unified_diff(display(original), display(data),
                                                   "当前议案", "预览", n=1, lineterm=""))
        elif data != original:
            with NamedTemporaryFile(dir=self._path.parent, delete=False) as target:
                temporary = Path(target.name)
                try:
                    os.fchmod(target.fileno(), self._path.stat().st_mode & 0o777)
                    target.write(data)
                    target.flush()
                    os.fsync(target.fileno())
                    os.replace(temporary, self._path)
                finally:
                    temporary.unlink(missing_ok=True)
        return updated[id]

    def _rewrite(self, id, change):
        self._positiveInt(id, "议案编号")
        with self._locked("rb", LOCK_EX) as journal:
            posts, _ = self._read(journal)
            post = posts.get(id)
            if post is None or post["status"] not in ("pending", "returned"):
                raise ValueError("只能修改待审或退回议案")
            self._checkVersion(post)
            history = post["history"]
            before = deepcopy(history)
            change(post)
            if history == before:
                return post
            for floor, record in enumerate(history, 1):
                record["rev"] = floor
            # Deleting a floor must also invalidate any outstanding review.
            history[0]["edits"] = max(history[0].get("edits", 0), post["rev"] + 1 - len(history))
            if not history[0]["edits"]:
                del history[0]["edits"]
            journal.seek(0)
            return self._commit(journal.read(), history, id, replace=True)

    def solutions(self, id, operation, number=None, plan=None, *, body=None, model=None, clear=False):
        def change(post):
            plans = post["solutions"]
            if operation == "add":
                plans.append(plan)
            else:
                self._positiveInt(number, "方案编号")
                if number > len(plans):
                    raise ValueError("方案编号不存在")
                if operation == "delete":
                    plans.pop(number - 1)
                elif operation == "edit":
                    if plan is None:
                        old = plans[number - 1]
                        text = old["solution"] if isinstance(old, dict) else old
                        if body is not None:
                            text = body
                        if model is not None:
                            updated = self.architectureSolution(text, model)
                        elif isinstance(old, dict) and not clear:
                            updated = dict(old, solution=text)
                        else:
                            updated = text
                    else:
                        updated = plan
                    plans[number - 1] = updated
                else:
                    raise ValueError("未知方案操作")
            post["history"][0]["solutions"] = plans
            for record in post["history"][1:]:
                record.pop("solutions", None)
        return self._rewrite(id, change)

    @staticmethod
    def author(record):
        if record["action"] == "discussion":
            return "用户" if record["author"] == "user" else "Agent"
        return "审阅人" if record["action"] in ("approve", "comment", "deny") else "Agent"

    @staticmethod
    def discussion(post):
        entries = []
        for record in post["history"][1:]:
            action = record["action"]
            entry = {"floor": record["rev"], "at": record["at"]}
            if action != "discussion":
                entry["locked"] = action
            if "comment" in record:
                author = "user" if action in ("comment", "deny") else "agent"
                entry.update(author=record.get("author", author), body=record["comment"])
            entries.append(entry)
        return {"id": post["id"], "rev": post["rev"], "entries": entries}

    def discuss(self, id, operation, floor=None, *, author=None, body=None, at=None, document=None):
        def change(post):
            history = post["history"]
            if operation == "import":
                if isinstance(document, list) and self.expected_rev is not None:
                    incoming = document
                elif (isinstance(document, dict) and document.keys() == {"id", "rev", "entries"}
                      and type(document["id"]) is int and document["id"] == id
                      and type(document["rev"]) is int and document["rev"] == post["rev"]
                      and isinstance(document["entries"], list)):
                    incoming = document["entries"]
                else:
                    raise ValueError("请使用当前议案导出的版本；直接导入数组须提供 --rev")
                locked = [entry for entry in self.discussion(post)["entries"] if "locked" in entry]
                if [e for e in incoming if isinstance(e, dict) and "locked" in e] != locked:
                    raise ValueError("不得增删、修改或调换只读记录")
                result = []
                for entry in incoming:
                    if not isinstance(entry, dict):
                        raise ValueError("讨论条目必须是对象")
                    if "locked" in entry:
                        self._positiveInt(entry["floor"], "楼层")
                        result.append(history[entry["floor"] - 1])
                    elif {"author", "body"} <= entry.keys() <= {"floor", "author", "body", "at"}:
                        result.append({"id": id, "rev": len(result) + 2, "action": "discussion",
                                       "author": entry["author"], "comment": entry["body"],
                                       "at": entry.get("at", datetime.now(UTC).isoformat())})
                    else:
                        raise ValueError("发言只允许 author、body、at 和 floor")
                history[1:] = result
                return
            if operation != "add":
                self._positiveInt(floor, "楼层")
                if not 2 <= floor <= len(history):
                    raise ValueError("讨论楼层不存在")
            if operation in ("add", "insert"):
                index = len(history) if operation == "add" else floor - 1
                history.insert(index, {"id": id, "action": "discussion", "author": author, "comment": body,
                                       "at": datetime.now(UTC).isoformat() if at is None else at})
            elif history[floor - 1]["action"] != "discussion":
                raise ValueError("该楼层为只读记录")
            elif operation == "delete":
                del history[floor - 1]
            elif operation == "edit":
                for key, value in (("author", author), ("comment", body), ("at", at)):
                    if value is not None:
                        history[floor - 1][key] = value
            else:
                raise ValueError("未知讨论操作")
        return self._rewrite(id, change)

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
        keys = {"id", "rev", "action", "at"} | self._payload_keys[action]
        if action == "create" and "edits" in record:
            self._positiveInt(record["edits"], "编辑次数")
            keys.add("edits")
        if action in ("update", "reply") and "solutions" not in record:
            keys.remove("solutions")
        if record.keys() != keys:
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
            if proposal is None or rev != len(proposal["history"]) + 1:
                raise ValueError("议案未创建或版本不连续")
            status = proposal["status"]
            if action not in self._allowed_actions.get(status, ()):
                raise ValueError(f"议案当前状态为{self._status_labels[status]}（{status}），不能执行 {action}")

        if action in ("create", "update"):
            if any(item["action"] == "comment" for item in proposal["history"]):
                raise ValueError("议案已经审阅，请通过回复补充")
            self._text(record["title"], "标题")
            self._text(record["reason"], "背景")
            proposal.update(title=record["title"], reason=record["reason"])
            if "solutions" in record:
                self._solutions(record["solutions"], allow_empty=True)
                proposal["solutions"] = record["solutions"].copy()
        elif action == "discussion":
            if record["author"] not in ("user", "agent"):
                raise ValueError("发言人必须为 user 或 agent")
            self._text(record["comment"], "发言")
        elif action == "reply":
            # Older approvals used indices that included proposals appended in replies.
            legacy = record.get("solutions", [])
            self._solutions(legacy, allow_empty=True)
            self._text(record["comment"], "评论", allow_empty=bool(legacy))
            proposal["solutions"].extend(legacy)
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

        proposal["history"].append(record)
        proposal["rev"] = rev + proposal["history"][0].get("edits", 0)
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

    @staticmethod
    def architectureSolution(text: str, model: str, previous: dict | None = None) -> dict | str:
        path = Path(__file__).resolve().parents[1] / "mmds" / "agent-class-model.mmd"
        original = path.read_text(encoding="utf-8").splitlines()
        proposed = model.splitlines()
        if not proposed or proposed[0].strip() != "classDiagram":
            raise ValueError("请提交以 classDiagram 开头的完整拟议类图")
        delta = "\n".join(unified_diff(original, proposed, "a/docs/mmds/agent-class-model.mmd",
                                       "b/docs/mmds/agent-class-model.mmd", n=2, lineterm=""))
        if not delta:
            if previous is not None and "architecture_diff" in previous:
                return {"solution": text, "architecture_diff": previous["architecture_diff"]}
            raise ValueError("新增架构方案必须产生架构差异；无架构变更请声明 --no-architecture")
        return {"solution": text, "architecture_diff": delta}

    def _solutions(self, values: list[str | dict], *, allow_empty: bool = False) -> None:
        if not isinstance(values, list) or (not values and not allow_empty):
            raise ValueError("方案必须是列表，且须至少有一个方案")
        for value in values:
            if isinstance(value, dict):
                if value.keys() != {"solution", "architecture_diff"}:
                    raise ValueError("架构方案须包含正文和 architecture_diff")
                diff = value["architecture_diff"]
                self._text(diff, "架构差异")
                lines = diff.splitlines()
                if (lines[:2] != ["--- a/docs/mmds/agent-class-model.mmd", "+++ b/docs/mmds/agent-class-model.mmd"]
                        or len(lines) < 4 or not lines[2].startswith("@@ ")
                        or not any(line.startswith(("+", "-")) for line in lines[3:])):
                    raise ValueError("架构差异须为类图的统一差异格式")
                value = value["solution"]
            self._text(value, "方案")
