"""Shared pure-stdlib terminal UI primitives for AgentRig helper scripts."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import unicodedata

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - non-POSIX fallback
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class Option:
    value: object
    label: str
    hint: str = ""
    shortcut: str = ""
    disabled: bool = False


class Theme:
    """Restrained ANSI color palette honoring TTY and NO_COLOR."""

    def __init__(self, stream=None) -> None:
        self._stream = stream or sys.stdout
        self.enabled = (
            os.environ.get("NO_COLOR") is None
            and os.environ.get("TERM", "") != "dumb"
            and hasattr(self._stream, "isatty")
            and self._stream.isatty()
        )

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def accent(self, text: str) -> str:
        return self._wrap("36", text)

    def accent_bold(self, text: str) -> str:
        return self._wrap("1;36", text)

    def ok(self, text: str) -> str:
        return self._wrap("32", text)

    def warn(self, text: str) -> str:
        return self._wrap("33", text)

    def err(self, text: str) -> str:
        return self._wrap("31", text)

    def muted(self, text: str) -> str:
        return self._wrap("90", text)


THEME = Theme()


def is_interactive_tty() -> bool:
    return (
        termios is not None
        and tty is not None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.environ.get("TERM", "") != "dumb"
    )


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    width = 0
    for ch in strip_ansi(text):
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_right(text: str, width: int) -> str:
    gap = width - display_width(text)
    return text + (" " * gap if gap > 0 else "")


def truncate_plain(text: str, max_width: int) -> str:
    if max_width <= 1 or display_width(text) <= max_width:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w + 1 > max_width:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def mask_secret(value: str) -> str:
    if not value:
        return "(empty)"
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}****{value[-4:]}"


def term_width() -> int:
    try:
        cols = shutil.get_terminal_size((88, 24)).columns
    except OSError:
        cols = 88
    return max(56, min(cols, 112))


def status_ok(message: str, theme: Theme = THEME) -> None:
    print(f"{theme.ok('✓')} {message}")


def status_warn(message: str, theme: Theme = THEME) -> None:
    print(f"{theme.warn('!')} {message}")


def status_err(message: str, theme: Theme = THEME, stream=None) -> None:
    target = stream or sys.stderr
    t = Theme(target)
    print(f"{t.err('✗')} {message}", file=target)


def status_info(message: str, theme: Theme = THEME) -> None:
    print(f"{theme.accent('›')} {message}")


def render_panel(
    title: str,
    rows: Sequence[tuple[str, str]],
    *,
    theme: Theme = THEME,
    max_width: int | None = None,
) -> None:
    """Render a clean rounded Unicode key-value card."""
    limit = max_width or term_width()
    key_width = max((display_width(k) for k, _ in rows), default=0)

    rendered_rows: list[str] = []
    inner_width = display_width(title) + 4
    for key, raw_val in rows:
        prefix = f"{theme.muted(pad_right(key, key_width))}  "
        avail = max(12, limit - 4 - key_width - 2)
        val = raw_val
        if display_width(val) > avail and "\x1b[" not in val:
            val = truncate_plain(val, avail)
        line = prefix + val
        rendered_rows.append(line)
        inner_width = max(inner_width, display_width(line))

    inner_width = min(max(inner_width, 44), limit - 4)
    title_block = f" {theme.accent_bold(title)} "
    top_fill = max(1, inner_width - display_width(title_block) + 1)
    top = theme.muted("╭─") + title_block + theme.muted("─" * top_fill + "╮")
    bottom = theme.muted("╰" + "─" * (inner_width + 2) + "╯")

    print()
    print(top)
    for line in rendered_rows:
        padded = pad_right(line, inner_width)
        print(f"{theme.muted('│')} {padded} {theme.muted('│')}")
    print(bottom)


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    theme: Theme = THEME,
) -> None:
    if not rows:
        print(theme.muted("  (none)"))
        return
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))
    head = "  ".join(theme.bold(pad_right(h, widths[i])) for i, h in enumerate(headers))
    sep = theme.muted("  ".join("─" * w for w in widths))
    print(f"  {head}")
    print(f"  {sep}")
    for row in rows:
        line = "  ".join(pad_right(cell, widths[i]) for i, cell in enumerate(row))
        print(f"  {line}")


def _read_key() -> str:
    """Read a single logical keypress from a TTY in raw mode."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1)
        if not ch:
            return "EOF"
        if ch == b"\x03":
            return "CTRL_C"
        if ch == b"\x04":
            return "EOF"
        if ch in (b"\r", b"\n"):
            return "ENTER"
        if ch == b" ":
            return "SPACE"
        if ch == b"\x1b":
            # Distinguish bare Esc from escape sequences (arrow keys, Home/End).
            ready, _, _ = select.select([fd], [], [], 0.04)
            if not ready:
                return "ESC"
            seq = os.read(fd, 1)
            if seq in (b"[", b"O"):
                ready2, _, _ = select.select([fd], [], [], 0.04)
                if not ready2:
                    return "ESC"
                code = os.read(fd, 1)
                mapping = {
                    b"A": "UP",
                    b"B": "DOWN",
                    b"H": "HOME",
                    b"F": "END",
                }
                if code in mapping:
                    return mapping[code]
                # Consume tilde suffix for sequences like \x1b[1~
                if code in (b"1", b"4", b"5", b"6"):
                    select.select([fd], [], [], 0.02)
                    os.read(fd, 1)
                    if code == b"1":
                        return "HOME"
                    if code == b"4":
                        return "END"
            return "ESC"
        try:
            return ch.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def select_one(
    title: str,
    options: Sequence[Option],
    *,
    subtitle: str = "",
    allow_cancel: bool = True,
    default: int = 0,
    theme: Theme = THEME,
) -> object | None:
    """Arrow-key single select in a TTY, numbered prompt fallback in pipes."""
    if not options:
        return None
    if not is_interactive_tty():
        return _select_one_fallback(title, options, subtitle=subtitle, allow_cancel=allow_cancel, theme=theme)

    idx = max(0, min(default, len(options) - 1))
    while options[idx].disabled and any(not o.disabled for o in options):
        idx = (idx + 1) % len(options)

    shortcut_map = {
        opt.shortcut.lower(): i
        for i, opt in enumerate(options)
        if opt.shortcut and not opt.disabled
    }

    lines_drawn = 0

    def draw() -> int:
        buf: list[str] = []
        header = theme.bold(title)
        if subtitle:
            header += "  " + theme.muted(subtitle)
        buf.append(header)

        label_w = max(display_width(o.label) for o in options)
        for i, opt in enumerate(options):
            key_tag = f"[{opt.shortcut}] " if opt.shortcut else f"{i + 1}) "
            if i == idx:
                pointer = theme.accent_bold("❯")
                lbl = theme.accent_bold(pad_right(opt.label, label_w))
                hint = theme.dim(f"  {opt.hint}") if opt.hint else ""
                buf.append(f"  {pointer} {theme.accent(key_tag)}{lbl}{hint}")
            elif opt.disabled:
                lbl = theme.muted(pad_right(opt.label, label_w))
                hint = theme.muted(f"  {opt.hint}") if opt.hint else ""
                buf.append(f"    {theme.muted(key_tag)}{lbl}{hint}")
            else:
                lbl = pad_right(opt.label, label_w)
                hint = theme.muted(f"  {opt.hint}") if opt.hint else ""
                buf.append(f"    {theme.muted(key_tag)}{lbl}{hint}")

        footer = "↑/↓ move · enter select"
        if allow_cancel:
            footer += " · esc back"
        buf.append(theme.muted(f"  {footer}"))

        sys.stdout.write("\n".join(buf) + "\n")
        sys.stdout.flush()
        return len(buf)

    def clear(n: int) -> None:
        if n > 0:
            sys.stdout.write(f"\x1b[{n}A\x1b[J")
            sys.stdout.flush()

    print()
    # Hide cursor during navigation
    sys.stdout.write("\x1b[?25l")
    sys.stdout.flush()
    try:
        lines_drawn = draw()
        while True:
            key = _read_key()
            if key in ("CTRL_C", "EOF"):
                clear(lines_drawn)
                return None
            if key == "ESC" and allow_cancel:
                clear(lines_drawn)
                return None
            if key in ("UP", "k"):
                for _ in range(len(options)):
                    idx = (idx - 1) % len(options)
                    if not options[idx].disabled:
                        break
            elif key in ("DOWN", "j"):
                for _ in range(len(options)):
                    idx = (idx + 1) % len(options)
                    if not options[idx].disabled:
                        break
            elif key == "HOME":
                idx = next((i for i, o in enumerate(options) if not o.disabled), 0)
            elif key == "END":
                idx = next((i for i in range(len(options) - 1, -1, -1) if not options[i].disabled), 0)
            elif key == "ENTER":
                if not options[idx].disabled:
                    clear(lines_drawn)
                    return options[idx].value
            elif key.lower() in shortcut_map:
                chosen = options[shortcut_map[key.lower()]]
                clear(lines_drawn)
                return chosen.value
            elif key.isdigit() and key != "0":
                pos = int(key) - 1
                if 0 <= pos < len(options) and not options[pos].disabled:
                    clear(lines_drawn)
                    return options[pos].value
            elif key.lower() == "q" and allow_cancel:
                clear(lines_drawn)
                return None
            else:
                continue
            clear(lines_drawn)
            lines_drawn = draw()
    finally:
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()


def _select_one_fallback(
    title: str,
    options: Sequence[Option],
    *,
    subtitle: str,
    allow_cancel: bool,
    theme: Theme,
) -> object | None:
    print()
    header = title if not subtitle else f"{title}  ({subtitle})"
    print(header)
    label_w = max(display_width(o.label) for o in options)
    shortcut_map = {
        opt.shortcut.lower(): opt
        for opt in options
        if opt.shortcut and not opt.disabled
    }
    value_map = {
        str(opt.value).lower(): opt
        for opt in options
        if not opt.disabled
    }
    for i, opt in enumerate(options, 1):
        tag = f"{opt.shortcut})" if opt.shortcut else f"{i})"
        hint = f"  {opt.hint}" if opt.hint else ""
        print(f"  {tag:<4} {pad_right(opt.label, label_w)}{hint}")
    if allow_cancel and "q" not in shortcut_map:
        print("  q)   back / cancel")

    while True:
        sys.stdout.write("> ")
        sys.stdout.flush()
        raw = sys.stdin.readline()
        if not raw:
            return None
        choice = raw.strip()
        if not choice:
            continue
        low = choice.lower()
        if allow_cancel and low in ("q", "quit", "exit", "0", "back"):
            if low in shortcut_map:
                return shortcut_map[low].value
            return None
        if low in shortcut_map:
            return shortcut_map[low].value
        if choice.isdigit():
            pos = int(choice) - 1
            if 0 <= pos < len(options) and not options[pos].disabled:
                return options[pos].value
        if low in value_map:
            return value_map[low].value
        status_warn(f"invalid selection: {choice}", theme=theme)


def select_many(
    title: str,
    options: Sequence[Option],
    *,
    preselected: set[object] | None = None,
    subtitle: str = "",
    theme: Theme = THEME,
) -> list[object] | None:
    """Multi-select checkbox list; returns selected values or None on cancel."""
    if not options:
        return []
    selected: set[int] = {
        i for i, opt in enumerate(options)
        if preselected and opt.value in preselected
    }

    if not is_interactive_tty():
        return _select_many_fallback(title, options, selected=selected, subtitle=subtitle, theme=theme)

    idx = 0
    window_size = 14
    lines_drawn = 0

    def draw() -> int:
        buf: list[str] = []
        header = theme.bold(title)
        if subtitle:
            header += "  " + theme.muted(subtitle)
        header += "  " + theme.accent(f"[{len(selected)}/{len(options)} selected]")
        buf.append(header)

        start = 0
        if len(options) > window_size:
            start = max(0, min(idx - window_size // 2, len(options) - window_size))
        end = min(len(options), start + window_size)

        if start > 0:
            buf.append(theme.muted(f"  ↑ {start} more above"))
        for i in range(start, end):
            opt = options[i]
            box = theme.ok("◉") if i in selected else theme.muted("◯")
            hint = theme.muted(f"  {opt.hint}") if opt.hint else ""
            if i == idx:
                buf.append(f"  {theme.accent_bold('❯')} {box} {theme.accent_bold(opt.label)}{hint}")
            else:
                buf.append(f"    {box} {opt.label}{hint}")
        if end < len(options):
            buf.append(theme.muted(f"  ↓ {len(options) - end} more below"))

        buf.append(theme.muted("  ↑/↓ move · space toggle · a all/none · enter confirm · esc cancel"))
        sys.stdout.write("\n".join(buf) + "\n")
        sys.stdout.flush()
        return len(buf)

    def clear(n: int) -> None:
        if n > 0:
            sys.stdout.write(f"\x1b[{n}A\x1b[J")
            sys.stdout.flush()

    print()
    sys.stdout.write("\x1b[?25l")
    sys.stdout.flush()
    try:
        lines_drawn = draw()
        while True:
            key = _read_key()
            if key in ("CTRL_C", "EOF", "ESC"):
                clear(lines_drawn)
                return None
            if key in ("UP", "k"):
                idx = (idx - 1) % len(options)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(options)
            elif key == "SPACE":
                if idx in selected:
                    selected.remove(idx)
                else:
                    selected.add(idx)
            elif key.lower() == "a":
                if len(selected) == len(options):
                    selected.clear()
                else:
                    selected = set(range(len(options)))
            elif key == "ENTER":
                clear(lines_drawn)
                return [options[i].value for i in sorted(selected)]
            else:
                continue
            clear(lines_drawn)
            lines_drawn = draw()
    finally:
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()


def _select_many_fallback(
    title: str,
    options: Sequence[Option],
    *,
    selected: set[int],
    subtitle: str,
    theme: Theme,
) -> list[object] | None:
    print()
    print(title if not subtitle else f"{title}  ({subtitle})")
    for i, opt in enumerate(options, 1):
        mark = "*" if (i - 1) in selected else " "
        hint = f"  {opt.hint}" if opt.hint else ""
        print(f"  [{mark}] {i:>2}) {opt.label}{hint}")
    print("Enter comma-separated numbers (e.g. 1,3), 'all', 'none', blank to keep current, or 'q' to cancel:")
    sys.stdout.write("> ")
    sys.stdout.flush()
    raw = sys.stdin.readline()
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return [options[i].value for i in sorted(selected)]
    low = text.lower()
    if low in ("q", "cancel"):
        return None
    if low == "all":
        return [o.value for o in options]
    if low == "none":
        return []
    chosen: list[object] = []
    seen: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part.isdigit():
            status_warn(f"ignored invalid index: {part}", theme=theme)
            continue
        pos = int(part) - 1
        if 0 <= pos < len(options) and pos not in seen:
            seen.add(pos)
            chosen.append(options[pos].value)
    return chosen


def prompt_text(
    label: str,
    *,
    default: str = "",
    required: bool = False,
    validator: Callable[[str], None] | None = None,
    hint: str = "",
    theme: Theme = THEME,
) -> str | None:
    """Styled single-line input. Returns None on EOF/Ctrl-C."""
    if hint:
        print(theme.muted(f"  {hint}"))
    suffix = f" [{default}]" if default else ""
    prompt = f"{theme.accent('?')} {theme.bold(label)}{theme.muted(suffix)}: "
    while True:
        try:
            if sys.stdin.isatty():
                raw = input(prompt)
            else:
                sys.stdout.write(prompt)
                sys.stdout.flush()
                line = sys.stdin.readline()
                if not line:
                    return None
                raw = line.rstrip("\r\n")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        value = raw.strip() if raw.strip() else default
        if required and not value:
            status_warn("value is required", theme=theme)
            continue
        if validator is not None and value:
            try:
                validator(value)
            except Exception as error:
                status_warn(str(error), theme=theme)
                continue
        return value


def prompt_secret(
    label: str,
    *,
    keep_existing: bool = False,
    hint: str = "",
    theme: Theme = THEME,
) -> str | None:
    """Masked secret input; returns '' if keep_existing=True and user hits Enter, None on cancel."""
    if hint:
        print(theme.muted(f"  {hint}"))
    suffix = " [press Enter to keep existing]" if keep_existing else ""
    prompt = f"{theme.accent('?')} {theme.bold(label)}{theme.muted(suffix)}: "
    while True:
        try:
            if sys.stdin.isatty():
                value = getpass.getpass(prompt)
            else:
                sys.stdout.write(prompt)
                sys.stdout.flush()
                line = sys.stdin.readline()
                if not line:
                    return None
                value = line.rstrip("\r\n")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not value:
            if keep_existing:
                return ""
            status_warn("value is required", theme=theme)
            continue
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            status_warn("secret must be nonempty and contain no control characters", theme=theme)
            continue
        return value


def prompt_confirm(label: str, *, default: bool = False, theme: Theme = THEME) -> bool:
    hint = "Y/n" if default else "y/N"
    prompt = f"{theme.accent('?')} {theme.bold(label)} {theme.muted(f'[{hint}]')}: "
    try:
        if sys.stdin.isatty():
            raw = input(prompt).strip().lower()
        else:
            sys.stdout.write(prompt)
            sys.stdout.flush()
            line = sys.stdin.readline()
            if not line:
                return default
            raw = line.strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not raw:
        return default
    return raw in ("y", "yes")


def edit_json_object(
    label: str,
    current: dict | None,
    *,
    theme: Theme = THEME,
) -> tuple[bool, dict | None]:
    """Edit a JSON object inline or via $EDITOR. Returns (changed, value)."""
    # setup.py also imports this module before agentrig is available.
    from agentrig import Json

    rendered = json.dumps(current or {}, ensure_ascii=False, indent=2)
    print()
    print(theme.bold(f"Current {label}:"))
    for line in rendered.splitlines():
        print(f"  {theme.muted(line)}")

    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    choices = [
        Option("inline", "Enter JSON inline", "single-line JSON object, e.g. {\"allowedTools\": [\"run_command\"]}"),
    ]
    if editor and is_interactive_tty():
        choices.append(Option("editor", f"Open in editor ({Path(editor).name})", "multi-line editing"))
    choices.append(Option("clear", "Clear (set to null)", "remove default_options"))

    mode = select_one(f"Edit {label}", choices, allow_cancel=True, theme=theme)
    if mode is None:
        return False, current
    if mode == "clear":
        return True, None
    if mode == "editor" and editor:
        with tempfile.NamedTemporaryFile("w+", suffix=".json", encoding="utf-8", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(rendered + "\n")
        try:
            subprocess.run([editor, str(tmp_path)], check=False)
            raw = tmp_path.read_text(encoding="utf-8").strip()
        finally:
            tmp_path.unlink(missing_ok=True)
        if not raw:
            return False, current
        try:
            parsed = Json.loads(raw)
        except ValueError as error:
            status_err(f"invalid JSON: {error}", theme=theme)
            return False, current
        if parsed is not None and not isinstance(parsed, dict):
            status_err("value must be a JSON object or null", theme=theme)
            return False, current
        return True, parsed

    raw = prompt_text(
        label,
        default=json.dumps(current or {}, ensure_ascii=False),
        hint="Enter a JSON object (e.g. {}) or 'null'",
        theme=theme,
    )
    if raw is None:
        return False, current
    if raw.lower() == "null":
        return True, None
    try:
        parsed = Json.loads(raw)
    except ValueError as error:
        status_err(f"invalid JSON: {error}", theme=theme)
        return False, current
    if not isinstance(parsed, dict):
        status_err("value must be a JSON object", theme=theme)
        return False, current
    return True, parsed


def pause(theme: Theme = THEME) -> None:
    if not is_interactive_tty():
        return
    try:
        input(theme.muted("\nPress Enter to continue..."))
    except (EOFError, KeyboardInterrupt):
        print()
