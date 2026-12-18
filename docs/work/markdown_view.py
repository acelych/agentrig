"""Terminal layout for Markdown in board posts and compact timeline previews."""

from __future__ import annotations

import importlib.util
from itertools import islice, zip_longest
from pathlib import Path
import re
import sys
import unicodedata


class Markdown:
    _words = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/#-]*|.")
    _prose_words = re.compile(rf"([“‘（【《「『]*(?:{_words.pattern}))[，。！？、；：）】》」』”’]*")
    _inline = re.compile(
        r"`(?P<code>[^`]+)`|\*\*(?P<strong>[^*]+)\*\*|"
        r"(?<!\*)\*(?P<em>[^\s*](?:[^*]*[^\s*])?)\*(?!\*)|"
        r"\[(?P<label>[^\]]+)\]\((?P<url>[^)]+)\)"
    )

    def __init__(self) -> None:
        self.tui = self._loadTui()
        self._theme = self.tui.THEME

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

    def _spans(self, text: str, style: str = ""):
        start = 0
        for match in self._inline.finditer(text):
            yield text[start:match.start()], style
            if match["url"]:
                yield match["label"], "underline"
                yield f' ({match["url"]})', "muted"
            elif match["strong"]:
                yield from self._spans(match["strong"], "bold")
            elif match["em"]:
                yield match["em"], "italic"
            else:
                yield match["code"], "accent"
            start = match.end()
        yield text[start:], style

    def _blocks(self, text: str):
        fence = ""
        sources = text.replace("\r\n", "\n").split("\n")
        index = 0
        while index < len(sources):
            line = self._visibleText(sources[index])
            index += 1
            if fence:
                if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                    fence = ""
                else:
                    yield "code", "", line
            elif line.startswith("    "):
                yield "code", "", line[4:]
            elif opening := re.match(r" {0,3}(`{3,}|~{3,})", line):
                fence = opening[1]
            elif ("|" in line and index < len(sources)
                  and re.fullmatch(r" *\|? *:?-{3,}:? *(?:\| *:?-{3,}:? *)+\|? *", sources[index])):
                header = self._cells(line)
                if len(header) != len(self._cells(sources[index])):
                    yield "text", "", line
                    continue
                table = [header]
                index += 1
                while index < len(sources) and "|" in sources[index]:
                    cells = self._cells(self._visibleText(sources[index]))
                    if len(cells) != len(header):
                        break
                    table.append(cells)
                    index += 1
                yield "table", "", table
            elif heading := re.match(r" *#{1,6} +(.+)", line):
                yield "heading", "", heading[1]
            elif re.fullmatch(r"\*\*[^*]+\*\*", line):
                yield "heading", "", line[2:-2]
            elif re.fullmatch(r" *(?:-{3,}|\*{3,}|_{3,}) *", line):
                yield "rule", "", ""
            elif quote := re.match(r" *> ?(.*)", line):
                yield "quote", "│ ", quote[1]
            elif item := re.match(r"( *)([-+*]|\d+[.)]) +(.+)", line):
                bullet = "•" if item[2] in "-+*" else item[2]
                yield "list", item[1] + bullet + " ", item[3]
            else:
                yield "text", "", line

    @staticmethod
    def _cells(line: str) -> list[str]:
        return [cell.strip().replace(r"\|", "|")
                for cell in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))]

    def _table(self, table: list[list[str]], width: int):
        header = table[0]
        room = width - 3 * (len(header) - 1)
        sizes = [max(1, max(self.tui.display_width(self._plain(cell)) for cell in column))
                 for column in zip(*table)]
        if room < sum(min(12, size) for size in sizes):
            for index, row in enumerate(table[1:] or [header]):
                if index:
                    yield self._theme.dim("─" * width)
                for label, value in zip(header, row):
                    key = self._plain(label) + "：" if label and row is not header else ""
                    yield from self._styled(key + value, width, "")
            return

        # Let short columns give their unused space to longer ones.
        for left, column in enumerate(sorted(range(len(sizes)), key=sizes.__getitem__)):
            sizes[column] = min(sizes[column], room // (len(sizes) - left))
            room -= sizes[column]
        divider = self._theme.muted(" │ ")
        for index, row in enumerate(table):
            cells = [self._styled(value, size, "" if index else "bold") for value, size in zip(row, sizes)]
            for parts in zip_longest(*cells, fillvalue=""):
                yield divider.join(self.tui.pad_right(part, size) for part, size in zip(parts, sizes)).rstrip()
            if index == 0:
                yield self._theme.muted("─┼─".join("─" * size for size in sizes))

    def plan(self, plan: str | dict, width: int, prefix: str) -> list[str]:
        if isinstance(plan, str):
            return self.rows(plan, width, prefix)
        lines = self.rows("**架构变更**", width, prefix)
        for line in plan["architecture_diff"].splitlines():
            paint = self._theme.dim
            if line.startswith("@@"):
                paint = self._theme.accent
            elif line.startswith("+"):
                paint = self._theme.ok
            elif line.startswith("-"):
                paint = self._theme.err
            for row in self.wrap(line, width - 2, keep_spaces=True):
                lines.append(paint("  " + row))
        lines.extend(("", self._theme.bold("  方案正文")))
        lines.extend(self.rows(plan["solution"], width))
        return lines

    def rows(self, text: str, width: int, prefix: str = "  ") -> list[str]:
        rows = []
        indent = " " * self.tui.display_width(prefix)
        if len(indent) > width - 4:
            rows.extend(self.wrap(self.tui.strip_ansi(prefix).rstrip(), width))
            prefix = indent = "  "
        room = width - len(indent)
        for kind, marker, content in self._blocks(text):
            if kind == "table":
                for line in self._table(content, room):
                    rows.append(prefix + line)
                    prefix = indent
                continue
            if kind == "rule":
                rows.append(prefix + self._theme.dim("─" * room))
                prefix = indent
                continue
            if kind == "code":
                marker = "┃ "
            elif kind == "heading":
                marker = "▸ "
            if len(marker) > room - 2:
                content, marker = marker + content, ""
            available = room - len(marker)
            if kind == "code":
                lines = (self._theme.accent(row) for row in self.wrap(content, available, keep_spaces=True))
            else:
                lines = self._styled(content, available, "bold" if kind == "heading" else "")
            for line in lines:
                rows.append(prefix + self._theme.muted(marker) + line)
                prefix = indent
                if kind == "code":
                    marker = "┊ "
                elif kind != "quote":
                    marker = " " * len(marker)
        return rows

    def _styled(self, text: str, width: int, default: str):
        # Wrap visible text first; close each style before a terminal line break.
        spans = list(self._spans(text, default))
        plain = "".join(value for value, _ in spans)
        index = offset = 0
        for number, line in enumerate(self.wrap(plain, width, keep_spaces=True)):
            skip = len(line) - len(line.lstrip()) if number else 0
            parts = []
            while line:
                value, style = spans[index]
                size = min(len(value) - offset, len(line))
                part = line[skip:size]
                if style in ("italic", "underline"):
                    if self._theme.enabled and part:
                        part = f"\x1b[{3 if style == 'italic' else 4}m{part}\x1b[0m"
                elif style:
                    part = getattr(self._theme, style)(part)
                parts.append(part)
                line, skip = line[size:], max(0, skip - size)
                offset += size
                if offset == len(value):
                    index, offset = index + 1, 0
            yield "".join(parts)

    def _plain(self, text: str) -> str:
        return "".join(value for value, _ in self._spans(text))

    def excerpt(self, text: str, width: int, limit: int) -> list[str]:
        def lines():
            for kind, marker, content in self._blocks(text):
                if kind == "table":
                    for row in content:
                        yield from self.wrap(" · ".join(self._plain(cell) for cell in row), width)
                    continue
                if not content.strip():
                    continue
                if kind != "code":
                    content = self._plain(content)
                yield from self.wrap(marker + content, width)

        rows = list(islice(lines(), limit + 1))
        if len(rows) > limit:
            rows[limit - 1] = next(self.wrap(rows[limit - 1], width - 1)).rstrip() + "…"
        return rows[:limit] or ["…"]

    @staticmethod
    def _visibleText(text: str) -> str:
        return "".join(ascii(char)[1:-1] if unicodedata.category(char) in {"Cc", "Cf", "Cs"}
                       else char for char in text.expandtabs(4))

    def wrap(self, text: str, width: int, *, keep_spaces: bool = False):
        words = self._prose_words if keep_spaces else self._words
        for paragraph in text.replace("\r\n", "\n").split("\n"):
            line, used = [], 0
            for match in words.finditer(self._visibleText(paragraph)):
                part = match[0]
                part_width = self.tui.display_width(part) if keep_spaces and len(part) > 1 else len(part)
                if keep_spaces and part_width > width:
                    part_width = self.tui.display_width(match[1])
                if 1 < len(part) and part_width <= width and used + part_width > width:
                    row = "".join(line)
                    yield row if keep_spaces else row.rstrip()
                    line, used = [], 0
                for glyph in part:
                    span = self.tui.display_width(glyph)
                    if used + span > width:
                        yield "".join(line)
                        line, used = [], 0
                    line.append(glyph)
                    used += span
            yield "".join(line)
