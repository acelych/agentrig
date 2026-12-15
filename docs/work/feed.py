"""Interactive review surface for the design board."""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime
import importlib.util
from itertools import islice
import os
from pathlib import Path
import re
import select
import sys
import unicodedata


class Feed:
    """Own the terminal session and the user's currently displayed board snapshot."""

    _statuses = {
        "pending": ("待审", ""),
        "returned": ("退回", "warn"),
        "approved": ("通过", "blue"),
        "denied": ("拒绝", "err"),
        "completed": ("完成", "ok"),
        "deleted": ("撤下", "muted"),
    }
    _actions = {
        "create": "发起议案",
        "update": "修订原帖",
        "reply": "回复",
        "delete": "撤下议案",
    }
    _outcomes = {"approve": "approved", "comment": "returned", "deny": "denied", "complete": "completed"}
    _review_notes = {"c": ("comment", "退回意见"), "d": ("deny", "拒绝理由")}
    _mouse = re.compile(rb"<([0-9]+);([0-9]+);([0-9]+)([Mm])")
    _words = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/#-]*|.")
    _prose_words = re.compile(rf"({_words.pattern})[，。！？、；：）】》」』]*")
    _inline = re.compile(
        r"(?P<code>`[^`]+`)|(?P<strong>\*\*[^*]+\*\*)|"
        r"(?P<api>\b(?:[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*\([^()]*\)|"
        r"(?:[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+|[A-Z][a-z]+(?:[A-Z][a-z]+)+|[A-Z][A-Z_]{2,})\b))",
        re.ASCII,
    )
    _keys = {b"A": "UP", b"B": "DOWN", b"H": "HOME", b"F": "END",
             b"1~": "HOME", b"4~": "END", b"5~": "PAGE_UP", b"6~": "PAGE_DOWN"}

    def __init__(self, board) -> None:
        self._board = board
        self._tui = self._loadTui()
        self._theme = self._tui.THEME
        self._posts: list[dict] = []
        self._filter: str | None = None
        self._notice = ""
        self._pending_byte = b""

    @staticmethod
    def _loadTui():
        path = Path(__file__).resolve().parents[2] / "scripts" / "_tui.py"
        name = "_agentrig_work_tui"
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                del sys.modules[name]
                raise
        return sys.modules[name]

    def run(self) -> None:
        if not self._tui.is_interactive_tty():
            raise ValueError("审批需要 POSIX 交互式终端，当前输入或输出不是可用的终端。")

        self._refresh()
        fd = sys.stdin.fileno()
        termios = self._tui.termios
        saved = termios.tcgetattr(fd)
        try:
            self._tui.tty.setraw(fd)
            self._write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h")
            self._browse()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                self._write("\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l")
            finally:
                termios.tcsetattr(fd, termios.TCSAFLUSH, saved)

    def _browse(self) -> None:
        index = offset = 0
        anchor = None
        reveal = False
        snapshot, shown_filter = None, None
        layout_width = 0
        while True:
            screen, height = self._size()
            width, margin = self._column(screen)
            content_width = max(15, width)
            events_changed = snapshot is not self._posts or shown_filter != self._filter
            if events_changed:
                snapshot, shown_filter = self._posts, self._filter
                events = self._events()
                keys = [(record["id"], record["rev"]) for _, record, _, _ in events]
                pending_count = sum(post["status"] == "pending" for post in self._posts)
            if events_changed or layout_width != content_width:
                if not events_changed and anchor is None and events:
                    anchor = (keys[index], offset - starts[index])
                layout_width = content_width
                starts, lines = self._layoutEvents(events, layout_width)
            if anchor is not None:
                if anchor[0] in keys:
                    index = keys.index(anchor[0])
                    end = starts[index + 1] if index + 1 < len(starts) else len(lines)
                    offset = starts[index] + min(anchor[1], end - starts[index] - 2)
                else:
                    index = offset = 0
                anchor = None
            selection = None
            if events:
                end = starts[index + 1] if index + 1 < len(starts) else len(lines)
                selection = starts[index], end - 1
            progress = f"{index + 1}/{len(events)}" if events else "0 条"
            footer = self._splitRow("f 筛选   r 刷新", progress, content_width)
            page, offset, top = self._frame(
                width, height, self._header(content_width, pending_count), lines, offset,
                [footer], "f r  " + progress, self._notice, margin=margin,
                focus=selection if reveal else None, selection=selection, timeline=True,
            )
            reveal = False
            key = self._readKey()
            if key in ("EOF", "CTRL_C", "ESC", "q"):
                return
            if not page or (isinstance(key, tuple) and self._size() != (screen, height)):
                continue
            if key in ("DOWN", "j", "n", "UP", "k", "p") and events:
                step = 1 if key in ("DOWN", "j", "n") else -1
                index = max(0, min(index + step, len(events) - 1))
                reveal = True
                self._notice = ""
            elif key in ("HOME", "END") and events:
                index, offset = (0, 0) if key == "HOME" else (len(events) - 1, sys.maxsize)
            elif key in ("WHEEL_UP", "WHEEL_DOWN", "PAGE_UP", "PAGE_DOWN", "SPACE", "b") and events:
                offset = min(self._scroll(key, offset, page), max(0, len(lines) - page))
                first = bisect_right(starts, offset + (not lines[offset])) - 1
                last = bisect_right(starts, offset + page - 1) - 1
                index = max(first, min(index, last))
            elif key == "f":
                filters = (None, *self._statuses)
                self._filter = filters[(filters.index(self._filter) + 1) % len(filters)]
                index = offset = 0
                self._notice = ""
            elif key == "r":
                if events and offset > 0:
                    anchor = (keys[index], offset - starts[index])
                else:
                    index = offset = 0
                self._refresh("已刷新。")
            elif events and (key == "ENTER" or isinstance(key, tuple)):
                if isinstance(key, tuple):
                    x, y = key
                    row = offset + y - top - 1
                    if not (margin < x <= margin + width and top < y <= top + page
                            and row < len(lines) and lines[row]):
                        continue
                    index = bisect_right(starts, row) - 1
                anchor = (keys[index], offset - starts[index])
                post, record, _, _ = events[index]
                if self._detail(post, record["rev"]):
                    return

    def _detail(self, post: dict, revision: int) -> bool:
        offset = layout_width = 0
        laid_out_post = None
        draft = None
        review_key = "c"
        reading_offset = 0
        editor_focus = None
        jumped_to_reply = False
        self._notice = ""
        while True:
            screen, height = self._size()
            width, margin = self._column(screen)
            label, color = self._statuses[post["status"]]
            pending = post["status"] == "pending"
            content_width = max(15, width)
            back = "‹ 返回时间线" if content_width >= 17 else "‹ 返回"
            header = [(back, "bold")]
            if laid_out_post is not post or layout_width != content_width:
                stay_at_end = draft is not None and laid_out_post is post and offset > 0 and offset + page >= len(lines)
                laid_out_post, layout_width = post, content_width
                lines, target_span, latest_span = self._thread(post, revision, layout_width)
                target = target_span[0]
                if stay_at_end:
                    offset = sys.maxsize
            editor = None
            hints = []
            if target:
                hint = "查看回复" if post["history"][revision - 1]["action"] == "reply" else "查看动态"
                hints.append(f"t {hint}")
            if pending:
                hints.extend(("a 通过", "c 退回", "d 拒绝"))
            hints.append("Esc 返回")
            compact = ("t " if target else "") + ("a c d " if pending else "") + "Esc"
            if draft is not None:
                note_label = self._review_notes[review_key][1]
                empty_note = f"请写明{note_label}。"
                action = note_label if content_width >= 18 else note_label[:2]
                heading = self._preview(f"#{post['id']} {action}", content_width - 5)
                header = [(heading, "bold")]
                hints = ["Enter 提交", "Esc 取消"]
                compact = "Enter Esc"
                budget = max(1, min(height // 3, height - 5))
                editor = self._commentRows(draft, content_width, budget, note_label)
            footer = " · ".join(hints)
            if self._tui.display_width(footer) > width:
                footer = compact
            page, offset, _ = self._frame(
                width, height, header, lines, offset,
                [footer], compact,
                self._notice, margin=margin, header_status=(label, color),
                editor=editor, focus={"target": target_span, "latest": latest_span}.get(editor_focus),
            )
            key = self._readKey()
            if key == "EOF":
                return True
            if draft is not None:
                if key in ("ESC", "CTRL_C"):
                    draft, offset, self._notice = None, reading_offset, ""
                    editor_focus = None
                    continue
                if not page or not self._fits(*self._size()) or isinstance(key, tuple):
                    continue
                at_end = offset > 0 and offset + page >= len(lines)
                if key == "ENTER" and draft.strip():
                    submitted = self._submit(post, review_key, draft)
                    refreshed = next((item for item in self._posts if item["id"] == post["id"]), None)
                    if refreshed is None:
                        return False
                    if not submitted and refreshed["status"] == "pending":
                        if refreshed["rev"] > post["rev"]:
                            offset, editor_focus = sys.maxsize, "latest"
                        post = refreshed
                        continue
                    post = refreshed
                    draft, offset, editor_focus = None, reading_offset, None
                    jumped_to_reply = False
                    continue
                else:
                    if key == "ENTER":
                        self._notice = empty_note
                    elif key == "BACKSPACE":
                        draft = draft[:-1]
                    elif key == "SPACE" or (len(key) == 1 and key.isprintable()):
                        draft += " " if key == "SPACE" else key
                    else:
                        moved = self._scroll(key, offset, page)
                        if moved != offset:
                            offset, editor_focus = moved, None
                        continue
                    if key != "ENTER" and self._notice == empty_note:
                        self._notice = ""
                    if at_end:
                        offset = sys.maxsize
                    continue
            elif key == "q":
                return True
            elif key in ("ESC", "CTRL_C"):
                return False
            elif not page or not self._fits(*self._size()):
                continue
            elif isinstance(key, tuple):
                if (self._size() == (screen, height) and key[1] == 1
                        and margin < key[0] <= margin + self._tui.display_width(back)):
                    return False
                continue
            elif key == "r":
                self._refresh("已刷新。")
            elif key in self._review_notes and pending:
                review_key = key
                draft, reading_offset, self._notice = "", offset, ""
                at_end = offset > 0 and offset + page >= len(lines)
                target_visible = target < offset + page and target_span[1] > offset
                if at_end:
                    offset = sys.maxsize
                if target and (jumped_to_reply or (not at_end and target_visible)):
                    editor_focus = "target"
                continue
            elif key == "a" and pending:
                try:
                    answer = self._choose(post)
                except KeyboardInterrupt:
                    answer = None
                if answer is None:
                    self._notice = "已取消审阅操作。"
                    continue
                self._submit(post, key, answer)
            else:
                if key == "t":
                    offset, jumped_to_reply = target, bool(target)
                else:
                    moved = self._scroll(key, offset, page)
                    if moved != offset:
                        offset, jumped_to_reply = moved, False
                continue
            refreshed = next((item for item in self._posts if item["id"] == post["id"]), None)
            if refreshed is None:
                return False
            post = refreshed
            jumped_to_reply = False
            offset = 0

    def _events(self) -> list[tuple[dict, dict, dict, list[str]]]:
        events = []
        for post in self._posts:
            status = post["status"]
            if (self._filter is None and status == "deleted") or (self._filter and self._filter != status):
                continue
            root, plans = post["history"][0], []
            for record in post["history"]:
                events.append((post, record, root, plans))
                if record["action"] in ("create", "update"):
                    root, plans = record, record["solutions"]
                elif record["action"] == "reply":
                    plans = plans + record.get("solutions", [])
        return sorted(events, key=lambda event: self._eventKey(event[1]), reverse=True)

    def _refresh(self, notice: str = "") -> None:
        self._notice = notice
        try:
            self._posts = list(self._board.all())
        except ValueError as error:
            self._posts = []
            self._notice = f"{notice} 读取失败 · {error}".strip()

    @staticmethod
    def _eventKey(record: dict) -> tuple[datetime, int, int]:
        return datetime.fromisoformat(record["at"]), record["id"], record["rev"]

    def _submit(self, post: dict, key: str, answer: int | str) -> bool:
        try:
            if key == "a":
                updated = self._board.approve(post["id"], answer, post["rev"])
                notice = f"已通过 #{updated['id']} 的方案 {updated['choice']}。"
            else:
                action, _ = self._review_notes[key]
                updated = getattr(self._board, action)(post["id"], answer, post["rev"])
                label, _ = self._actionStyle(action)
                notice = f"已{label} #{updated['id']}。"
        except ValueError as error:
            self._refresh(f"提交失败 · {error} · 请重新审阅。")
            return False
        self._refresh(notice)
        return True

    def _header(self, width: int, pending: int) -> list[tuple[str, str]]:
        title = "AgentRig / 设计议事厅" if width >= 36 else "设计议事厅"
        active = self._statuses[self._filter][0] if self._filter else "时间线"
        summary = f"{active}  ·  {pending} 待审"
        if self._tui.display_width(title + "  " + summary) <= width:
            return [(self._splitRow(title, summary, width), "bold")]
        return [(title, "bold"), (self._preview(summary, width), "dim")]

    def _splitRow(self, left: str, right: str, width: int) -> str:
        remaining = width - self._tui.display_width(right) - 1
        if remaining < 2:
            return self._preview(left, width)
        left = self._preview(left, remaining)
        return self._tui.pad_right(left, width - self._tui.display_width(right)) + right

    def _layoutEvents(self, events: list[tuple[dict, dict, dict, list[str]]],
                      width: int) -> tuple[list[int], list[str]]:
        starts, lines = [], []
        replies = {}
        inner = width - 4
        rule = "─" * (width - 2)
        for post, record, root, plans in events:
            number = post["id"]
            if number not in replies:
                replies[number] = sum(item["action"] == "reply" for item in post["history"])
            starts.append(len(lines))
            title, body = self._card(record, root, plans, replies[number], post["status"], inner)
            title = self._preview(title, width - 6)
            fill = "─" * (width - 5 - self._tui.display_width(title))
            muted = self._theme.muted
            lines.append(muted("╭─ ") + self._theme.bold(title) + muted(f" {fill}╮"))
            lines.extend(muted("│ ") + self._tui.pad_right(row, inner) + muted(" │") for row in body)
            lines.extend((muted(f"╰{rule}╯"), ""))
        return starts, lines or [self._theme.dim("当前筛选没有事件。")]

    @staticmethod
    def _author(action: str) -> str:
        return "审阅人" if action in ("approve", "comment", "deny") else "Agent"

    def _actionStyle(self, action: str) -> tuple[str, str]:
        if action in self._outcomes:
            return self._statuses[self._outcomes[action]]
        return self._actions[action], "muted" if action == "delete" else "bold"

    def _paint(self, text: str, style: str) -> str:
        if style == "blue":
            return f"\x1b[34m{text}\x1b[0m" if self._theme.enabled and text else text
        return getattr(self._theme, style)(text) if style else text

    @staticmethod
    def _postTitle(post: dict) -> str:
        return f"#{post['id']} {post['title']}"

    def _card(self, record: dict, root: dict, plans: list[str], replies: int,
              status: str, width: int) -> tuple[str, list[str]]:
        action = record["action"]
        at = datetime.fromisoformat(record["at"]).astimezone()
        author = self._author(action)
        value_width = width - 6
        time = at.strftime("%m-%d %H:%M" if value_width >= 11 else "%H:%M")
        body = []
        fields = []
        if action in ("create", "update"):
            title = self._postTitle(record)
            label = "发布" if action == "create" else "修订"
            if value_width >= self._tui.display_width(author + " " + time):
                meta = self._tui.pad_right(author, value_width - len(time))
                body.append(self._theme.muted(label) + "  " + meta + self._theme.muted(time))
            else:
                fields.extend(((label, author, None, "", ""), ("时间", time, None, "muted", "")))
            label, color = self._statuses[status]
            stats = f"{len(record['solutions'])} 个方案 · {replies} 条回复"
            fields.extend((("缘由", record["reason"], 3, "", ""),
                           ("进展", f"{label} · {stats}", None, color, label)))
        else:
            action_label, color = self._actionStyle(action)
            title = f"{author} {action_label}"
            fields.append(("时间", time, None, "muted", ""))
            if record.get("comment"):
                if action in ("comment", "deny"):
                    field = "意见" if action == "comment" else "理由"
                    fields.append((field, f"{action_label} · {record['comment']}", 3, color, action_label))
                else:
                    fields.append(("回复", record["comment"], 3, "", ""))
            if action == "approve":
                choice = record["choice"]
                marker = f"方案 {choice}"
                fields.append(("通过", f"{marker} · {plans[choice - 1]}", 2, color, marker))
            elif action == "complete":
                fields.append(("报告", f"完成 · {record['report']}", 3, color, "完成"))
            elif record.get("solutions"):
                solutions = record["solutions"]
                extra = f" · 另有 {len(solutions) - 1} 项" if len(solutions) > 1 else ""
                text = f"方案 {len(plans) + 1}{extra} · {solutions[0]}"
                fields.append(("追加", text, 2, "", ""))
            reference = self._postTitle(root)
            fields.extend((("原帖", reference, 1, "", ""), ("", root["reason"], 1, "dim", "")))

        for label, value, limit, style, keyword in fields:
            prefix = self._theme.muted(label) + "  " if label else " " * 6
            rows = self._excerpt(value, value_width, limit)
            if style:
                if keyword:
                    if rows[0].startswith(keyword):
                        rows[0] = self._paint(keyword, style) + rows[0][len(keyword):]
                else:
                    rows = [self._paint(row, style) for row in rows]
            body.extend((prefix if index == 0 else " " * 6) + row for index, row in enumerate(rows))
        return title, body

    def _excerpt(self, text: str, width: int, limit: int | None) -> list[str]:
        wrapped = self._wrap(text, width)
        if limit is None:
            return list(wrapped)
        rows = list(islice(wrapped, limit + 1))
        if len(rows) > limit:
            rows[limit - 1] = next(self._wrap(rows[limit - 1], width - 1)).rstrip() + "…"
        return rows[:limit]

    def _thread(self, post: dict, revision: int, width: int) -> tuple[list[str], tuple[int, int], tuple[int, int]]:
        lines = self._postHeading(post, width)
        lines.extend(self._section("缘由"))
        lines.extend(self._prose(post["reason"], width))
        lines.extend(self._section("方案"))
        for number, solution in enumerate(post["solutions"], 1):
            if number > 1:
                lines.append("")
            mark = self._paint("✓", "blue") if post["choice"] == number else " "
            lines.extend(self._plan(solution, number, width, mark))
        if len(post["history"]) == 1:
            return lines, (0, 1), (0, 1)
        lines.extend(self._section("讨论"))
        has_entry = False
        target = latest = (0, 1)
        previous = {}
        previous_plans: list[str] = []
        for record in post["history"]:
            action = record["action"]
            author = self._author(action)
            action_label, action_color = self._actionStyle(action)
            at = datetime.fromisoformat(record["at"]).astimezone().strftime("%m-%d %H:%M")
            chosen_floor = revision == record["rev"]
            body = []
            plans = record.get("solutions", [])
            if action in ("create", "update"):
                for field, field_label in (("title", "标题"), ("reason", "缘由")):
                    value = record[field]
                    if previous.get(field) != value and value != post[field]:
                        body.append(self._theme.muted(f"  当时{field_label}"))
                        body.extend(self._prose(value, width, "    "))
                previous = record
            if record.get("comment"):
                body.extend(self._prose(record["comment"], width))
            start = len(previous_plans) if action == "reply" else 0
            for index, solution in enumerate(plans, start):
                if index < len(previous_plans) and solution == previous_plans[index]:
                    continue
                heading = "追加方案" if action == "reply" else "当时方案"
                plan_label = self._styledRows([(f"  {heading} {index + 1}", "dim")], width)
                if index < len(post["solutions"]) and solution == post["solutions"][index]:
                    if action == "reply":
                        body.extend(plan_label)
                else:
                    body.extend(plan_label)
                    body.extend(self._prose(solution, width, "    "))
            if action in ("create", "update"):
                previous_plans = plans
            elif action == "reply":
                previous_plans = previous_plans + plans
            if action == "approve":
                body.extend(self._styledRows([(f"  方案 {record['choice']}", action_color)], width))
            elif action == "complete":
                body.extend(self._prose(record["report"], width))
            if action == "create" and not body:
                continue
            if has_entry:
                lines.append("")
            has_entry = True
            entry_start = len(lines)
            prefix = self._theme.accent_bold("❯") if chosen_floor else " "
            heading = f"{prefix} {self._theme.bold(author)} · {self._paint(action_label, action_color)}"
            if self._tui.display_width(heading + " · " + at) <= width:
                lines.append(heading + self._theme.muted(" · " + at))
            elif self._tui.display_width(heading) <= width:
                lines.extend((heading, self._theme.muted("  " + at)))
            else:
                lines.append(f"{prefix} {self._theme.bold(author)}")
                lines.extend(self._styledRows([("  " + action_label, action_color), ("  " + at, "muted")], width))
            entry_end = len(lines)
            if body:
                lines.append("")
                first_body = next((i for i, row in enumerate(body) if row.strip()), 0)
                entry_end = len(lines) + first_body + 1
                lines.extend(body)
            latest = (entry_start, entry_end)
            if chosen_floor and action != "create":
                target = latest
        return lines, target, latest

    def _section(self, title: str) -> tuple[str, str, str]:
        return "", self._theme.muted("─ ") + self._theme.bold(title), ""

    def _postHeading(self, post: dict, width: int) -> list[str]:
        lines = self._styledRows([(self._postTitle(post), "bold")], width)
        lines.append(self._theme.dim("─" * width))
        return lines

    def _plan(self, text: str, number: int, width: int, mark: str = " ") -> list[str]:
        label = self._theme.bold(f"{number:02d}")
        return self._prose(text, width, f"{mark} {label}  ")

    def _choose(self, post: dict) -> int | None:
        solutions = post["solutions"]
        if not solutions:
            return None
        choice, offset, confirming = 1, 0, False
        layout = None
        reveal = True
        while True:
            screen, height = self._size()
            width, margin = self._column(screen)
            content_width = max(15, width)
            heading = "确认通过" if confirming else "选择方案"
            if layout != (content_width, height, choice, confirming):
                layout = content_width, height, choice, confirming
                lines = self._postHeading(post, content_width)
                lines.extend(self._section("所选方案" if confirming else "方案"))
                numbers = (choice,) if confirming else range(1, len(solutions) + 1)
                for number in numbers:
                    if number == choice:
                        start = len(lines)
                    mark = self._theme.accent_bold("›") if number == choice else " "
                    lines.extend(self._plan(solutions[number - 1], number, content_width, mark))
                    if number == choice:
                        stop = len(lines)
                    if not confirming and number < len(solutions):
                        lines.append("")
                reveal = True
            footer = "y 确认通过 · Esc 取消" if confirming else "↑↓ 换方案 · Enter 选定 · Esc 取消"
            compact = "jk y Esc" if confirming else "jk ↑↓ Enter Esc"
            if self._tui.display_width(footer) > width:
                footer = compact
            focus = None
            if reveal and (offset or start >= height - 4 or (choice > 1 and not confirming)):
                focus = (start, stop)
            reveal = False
            position = f"{choice:02d}/{len(solutions):02d}"
            page, offset, _ = self._frame(
                width, height, [(heading, "bold")], lines, offset, [footer], compact,
                margin=margin, focus=focus, header_status=(position, "bold"),
            )
            key = self._readKey()
            if key in ("ESC", "CTRL_C", "EOF", "q") or (confirming and key == "n"):
                return None
            if not page or not self._fits(*self._size()) or isinstance(key, tuple):
                continue
            if confirming and key == "y":
                return choice
            if not confirming:
                if key == "ENTER":
                    confirming, offset = True, 0
                    continue
                if len(key) == 1 and key in "123456789" and int(key) <= len(solutions):
                    choice = int(key)
                    continue
                elif key in ("UP", "DOWN"):
                    choice = max(1, min(choice + (1 if key == "DOWN" else -1), len(solutions)))
                    continue
            offset = self._scroll(key, offset, page)

    def _commentRows(self, text: str, width: int, budget: int, note_label: str) -> list[str]:
        inner = width - 4
        muted = self._theme.muted
        caret = self._theme.bold("▏")
        if text:
            rows = list(self._wrap(text + "▏", inner, keep_spaces=True))
            rows[-1] = rows[-1].removesuffix("▏") + caret
        else:
            placeholder = "例：请补充兼容性依据" if note_label == "退回意见" else "例：方案与现行契约冲突"
            rows = [caret + self._theme.dim(self._preview(placeholder, inner - 1))]
        capacity = budget - 2 if budget >= 3 else budget
        visible = [muted("│ ") + self._tui.pad_right(row, inner) + muted(" │") for row in rows[-capacity:]]
        if budget >= 3:
            rule = "─" * (width - 2)
            visible = [muted(f"╭{rule}╮"), *visible, muted(f"╰{rule}╯")]
        return visible

    def _readKey(self) -> str | tuple[int, int]:
        """Consume a complete key or SGR mouse report from the raw terminal."""
        fd = sys.stdin.fileno()
        byte = self._pending_byte or os.read(fd, 1)
        self._pending_byte = b""
        if byte == b"\x1b":
            if not select.select([fd], [], [], 0.05)[0]:
                return "ESC"
            lead = os.read(fd, 1)
            if lead not in (b"[", b"O"):
                self._pending_byte = lead
                return "ESC"
            sequence = bytearray()
            while len(sequence) < 48 and select.select([fd], [], [], 0.1)[0]:
                part = os.read(fd, 1)
                if not part:
                    return "EOF"
                sequence.extend(part)
                if 0x40 <= part[0] <= 0x7e:
                    break
            if sequence.startswith(b"<"):
                report = self._mouse.fullmatch(sequence)
                if report and report[4] == b"M":
                    button = int(report[1]) & ~28  # Ignore Shift, Alt and Ctrl modifiers.
                    if button == 0:
                        return int(report[2]), int(report[3])
                    if button in (64, 65):
                        return "WHEEL_UP" if button == 64 else "WHEEL_DOWN"
                return ""
            return self._keys.get(bytes(sequence), "")
        if byte in (b"", b"\x04"):
            return "EOF"
        if byte == b"\x03":
            return "CTRL_C"
        if byte in (b"\r", b"\n"):
            return "ENTER"
        if byte in (b"\x7f", b"\x08"):
            return "BACKSPACE"
        if byte == b" ":
            return "SPACE"
        if 0xc2 <= byte[0] <= 0xf4:
            remaining = 1 if byte[0] <= 0xdf else 2 if byte[0] <= 0xef else 3
            for _ in range(remaining):
                if not select.select([fd], [], [], 0.1)[0]:
                    return ""
                part = os.read(fd, 1)
                if not part or not 0x80 <= part[0] <= 0xbf:
                    self._pending_byte = part
                    return ""
                byte += part
        return byte.decode("utf-8", errors="ignore")

    @staticmethod
    def _scroll(key: str, offset: int, page: int) -> int:
        if key in ("UP", "k"):
            return max(0, offset - 1)
        if key in ("DOWN", "j"):
            return offset + 1
        if key == "WHEEL_DOWN":
            return offset + 3
        if key == "WHEEL_UP":
            return max(0, offset - 3)
        if key in ("SPACE", "PAGE_DOWN"):
            return offset + page
        if key in ("b", "PAGE_UP"):
            return max(0, offset - page)
        if key == "HOME":
            return 0
        if key == "END":
            return sys.maxsize
        return offset

    @staticmethod
    def _write(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    @staticmethod
    def _size() -> tuple[int, int]:
        size = os.get_terminal_size(sys.stdout.fileno())
        # Leave the final column unused so printing never triggers terminal autowrap.
        return size.columns - 1, size.lines

    @staticmethod
    def _column(available: int) -> tuple[int, int]:
        width = min(92, available)
        return width, (available - width) // 2

    @staticmethod
    def _fits(width: int, height: int) -> bool:
        return width >= 15 and height >= 6

    @staticmethod
    def _visibleText(text: str) -> str:
        return "".join(ascii(char)[1:-1] if unicodedata.category(char) in {"Cc", "Cf", "Cs"}
                       else char for char in text.expandtabs(4))

    def _prose(self, text: str, width: int, prefix: str = "  ") -> list[str]:
        rows = []
        indent = " " * self._tui.display_width(prefix)
        for paragraph in text.replace("\r\n", "\n").split("\n"):
            plain = self._visibleText(paragraph)
            quote = self._theme.muted("│ ") if plain.lstrip().startswith(">") else ""
            room = width - len(indent) - self._tui.display_width(quote)
            tokens = iter(self._inline.finditer(plain)) if self._theme.enabled else iter(())
            token = next(tokens, None)
            offset = 0
            leading_spaces = len(plain) - len(plain.lstrip(" "))
            for line in self._wrap(plain, room, keep_spaces=True):
                end = offset + len(line)
                # Explicit indentation belongs to the source line. A space at a
                # soft break already has a visual separator in the line break.
                column = end - len(line.lstrip(" ")) if offset and offset >= leading_spaces else offset
                parts = []
                while token and token.start() < end:
                    start = max(column, token.start())
                    stop = min(end, token.end())
                    if stop <= start:
                        token = next(tokens, None)
                        continue
                    parts.append(plain[column:start])
                    marked = plain[start:stop]
                    if token.lastgroup == "strong":
                        parts.append(self._theme.bold(marked))
                    else:
                        parts.append(f"\x1b[4m{marked}\x1b[0m")
                    column = stop
                    if token.end() > end:
                        break
                    token = next(tokens, None)
                parts.append(plain[column:end])
                rows.append(prefix + quote + "".join(parts))
                prefix = indent
                offset = end
        return rows

    def _wrap(self, text: str, width: int, *, keep_spaces: bool = False):
        words = self._prose_words if keep_spaces else self._words
        for paragraph in text.replace("\r\n", "\n").split("\n"):
            line, used = [], 0
            for match in words.finditer(paragraph.expandtabs(4)):
                part = match[0]
                # Display embedded controls visibly without letting content address the terminal.
                safe = part
                if len(part) == 1 and unicodedata.category(part) in {"Cc", "Cf", "Cs"}:
                    safe = ascii(part)[1:-1]
                part_width = self._tui.display_width(part) if keep_spaces and len(part) > 1 else len(part)
                if keep_spaces and part_width > width:
                    part_width = self._tui.display_width(match[1])
                if 1 < len(part) and part_width <= width and used + part_width > width:
                    row = "".join(line)
                    yield row if keep_spaces else row.rstrip()
                    line, used = [], 0
                for glyph in safe:
                    span = self._tui.display_width(glyph)
                    if used + span > width:
                        yield "".join(line)
                        line, used = [], 0
                    line.append(glyph)
                    used += span
            yield "".join(line)

    def _preview(self, text: str, width: int) -> str:
        rows = self._wrap(text, width)
        first = next(rows)
        if next(rows, None) is None:
            return first
        return next(self._wrap(first, width - 1)).rstrip() + "…"

    def _frame(self, width: int, height: int, header: list[tuple[str, str]],
               lines: list[str], offset: int, footer: list[str], compact: str,
               notice: str = "", *, margin: int = 0, focus: tuple[int, int] | None = None,
               selection: tuple[int, int] | None = None, timeline: bool = False,
               header_status: tuple[str, str] | None = None,
               editor: list[str] | None = None) -> tuple[int, int, int]:
        prefix = "\x1b[H\x1b[2J"
        if not self._fits(width, height):
            self._write(prefix + ("Resize / q"[:max(0, width)] if height > 0 else ""))
            return 0, offset, 0

        top = self._styledRows(header, width)
        if header_status:
            label, color = header_status
            top[0] = self._tui.pad_right(top[0], width - self._tui.display_width(label))
            top[0] += self._paint(label, color)
        tail = self._styledRows([(line, "muted") for line in footer], width)
        notes = list(self._wrap(notice, width)) if notice else []
        spacer = timeline or header_status is not None
        if len(top) + len(tail) + len(notes) + 3 + spacer > height:
            tail = [self._theme.muted(self._preview(compact, width))]
        top = top[:height - len(tail) - 3 - spacer]
        if spacer:
            top.append("")
        if len(top) + len(tail) + len(notes) + 3 > height:
            notes = [self._preview(notice, width)] if notice else []
        editor_rows = editor or []
        if editor is not None:
            tail = tail[:1]
            notes = notes[:1]
        show_scroll_hint = not timeline and editor is None
        page = height - len(top) - len(tail) - len(notes) - len(editor_rows) - show_scroll_hint
        if focus:
            start, stop = focus
            if editor is not None:
                start = max(start, stop - page)
            offset = min(start, max(offset, stop - page))
        offset = max(0, min(offset, len(lines) - page))
        end = min(offset + page, len(lines))
        visible = lines[offset:end]
        if selection is not None:
            start, stop = selection
            first_body = max(start + 1, offset)
            if first_body < min(stop - 1, end):
                row = first_body - offset
                edge = self._theme.muted("│ ")
                marker = self._theme.muted("│") + self._theme.accent_bold("›")
                visible[row] = marker + visible[row].removeprefix(edge)
        scroll_hint = [self._theme.dim("↓ 更多内容") if end < len(lines) else ""] if show_scroll_hint else []
        rows = top + visible + [""] * (page - end + offset) + scroll_hint + notes + editor_rows + tail
        inset = " " * margin
        self._write(prefix + "\r\n".join(inset + row if row else "" for row in rows))
        return page, offset, len(top)

    def _styledRows(self, blocks: list[tuple[str, str]], width: int) -> list[str]:
        rows = []
        for text, style in blocks:
            wrapped = self._wrap(text, width)
            if style:
                rows.extend(self._paint(line, style) for line in wrapped)
            else:
                rows.extend(wrapped)
        return rows
