"""Helpers for the live OpenCode end-to-end test.

The module only uses the standard library plus pytest. It never imports
application business modules; independence is verified in a clean subprocess.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from agentrig import Answer, BashToolCall, CustomToolCall, Prompt, ToolCall

MINIMUM_OPENCODE = "1.19.4"
ROUND_TIMEOUT = 480
EXCLUDED_TREE_PARTS = frozenset({"__pycache__", ".pytest_cache"})
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def versionNumber(value: str) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(value.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def describeEvents(events, limit: int = 300) -> str:
    described = [
        f"{type(turn).__name__}:{json.dumps(turn.toJson(), ensure_ascii=False)[:limit]}"
        for turn in events
    ]
    return " | ".join(described)


def describeTexts(texts: list[str], limit: int = 500) -> str:
    return " | ".join(text[:limit] for text in texts)


def treeDigest(root: Path) -> dict[str, str]:
    digest: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in EXCLUDED_TREE_PARTS
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            if any(part in EXCLUDED_TREE_PARTS for part in relative.split("/")):
                continue
            if path.is_symlink() or not path.is_file():
                digest[relative] = "non-regular"
                continue
            digest[relative] = sha256(path)
    return digest


def treeChanges(
    before: dict[str, str], after: dict[str, str],
) -> list[str]:
    return sorted(
        name
        for name in set(before) | set(after)
        if before.get(name) != after.get(name)
    )


def snapshotHome(base: Path) -> dict[str, tuple[int, int]] | None:
    if not base.is_dir():
        return None
    snapshot: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(base).as_posix()
            stat = path.lstat()
            snapshot[relative] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def pythonResources() -> tuple[Path, ...]:
    import sysconfig

    executable = Path(sys.executable)
    candidates: list[Path] = [executable, executable.resolve()]
    for name in ("stdlib", "platstdlib"):
        value = sysconfig.get_path(name)
        if not value:
            continue
        path = Path(value)
        if not path.exists():
            continue
        candidates.append(path)
        dynamic = path / "lib-dynload"
        if dynamic.exists():
            candidates.append(dynamic)
    libdir = sysconfig.get_config_var("LIBDIR")
    if libdir:
        directory = Path(libdir)
        if directory.exists():
            candidates.append(directory)
        for name in ("LDLIBRARY", "INSTSONAME", "LIBRARY", "PY3LIBRARY"):
            value = sysconfig.get_config_var(name)
            if not value:
                continue
            library = directory / value
            if library.exists():
                candidates.extend((library, library.resolve()))
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        lexical = path if path.is_absolute() else path.absolute()
        if not lexical.exists() or lexical in seen:
            continue
        seen.add(lexical)
        unique.append(lexical)
    return tuple(unique)


def preflight(requireSandbox: bool = True) -> dict[str, Path]:
    if os.environ.get("AGENTRIG_LIVE") != "1":
        pytest.skip("set AGENTRIG_LIVE=1 to run the live real-model test")

    problems: list[str] = []
    opencode = shutil.which("opencode")
    if opencode is None:
        problems.append("opencode is not on PATH")
    else:
        try:
            version = subprocess.run(
                [opencode, "--version"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            problems.append(
                f"opencode --version failed: {type(error).__name__}"
            )
        else:
            reported = version.stdout.strip() or version.stderr.strip()
            detected = versionNumber(reported)
            minimum = versionNumber(MINIMUM_OPENCODE)
            if (
                version.returncode != 0
                or detected is None or minimum is None
                or detected < minimum
            ):
                problems.append(
                    f"OpenCode {MINIMUM_OPENCODE} or newer required; found "
                    f"{reported or f'exit {version.returncode}'}"
                )

    if requireSandbox and shutil.which("bwrap") is None:
        problems.append("bwrap is not on PATH")

    home = Path.home()
    expected = {
        "plugin": home / ".config/opencode/plugins/cannwork-auth.js",
        "nodeModules": home / ".config/opencode/node_modules",
        "package": home / ".config/opencode/package.json",
        "lock": home / ".config/opencode/package-lock.json",
        "auth": home / ".local/share/opencode/auth.json",
        "session": home / ".local/share/opencode/session.json",
    }
    resources: dict[str, Path] = {}
    for label, path in expected.items():
        if not path.exists():
            problems.append(f"missing {label}: {path}")
            continue
        wantsDirectory = label == "nodeModules"
        if wantsDirectory and not path.is_dir():
            problems.append(f"{label} is not a directory: {path}")
            continue
        if not wantsDirectory and not path.is_file():
            problems.append(f"{label} is not a regular file: {path}")
            continue
        resources[label] = path

    if problems:
        pytest.fail(
            "AGENTRIG_LIVE=1 requires a complete live environment; "
            + "; ".join(problems)
        )
    return resources


def stageCredentials(
    resources: dict[str, Path], root: Path,
) -> tuple[dict[str, Path], Path]:
    """Stage OpenCode credentials under an isolated XDG data home.

    The sandbox projects declared paths at their original locations, so the
    staged files are placed where OpenCode reads ``auth.json`` and
    ``session.json``.  The returned data home is declared read-only to the run.
    """
    dataHome = root / "credentials" / "data"
    directory = dataHome / "opencode"
    directory.mkdir(parents=True, mode=0o700)
    os.chmod(dataHome, 0o700)
    os.chmod(directory, 0o700)
    staged: dict[str, Path] = {}
    for label in ("auth", "session"):
        source = resources[label]
        target = directory / source.name
        target.write_bytes(source.read_bytes())
        os.chmod(target, 0o600)
        staged[label] = target
    return staged, dataHome


def assertCleanImport(repo: Path) -> None:
    code = """
import sys
sys.path.insert(0, __REPO__)
import agentrig
extra = sorted(
    name for name in sys.modules
    if name == "kplibr" or name.startswith("kplibr.")
    or name == "libview" or name.startswith("libview.")
)
if extra:
    print("\\n".join(extra))
    raise SystemExit(1)
""".replace("__REPO__", json.dumps(str(repo)))
    process = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=str(repo), capture_output=True, text=True, timeout=120,
    )
    assert process.returncode == 0, (
        "clean subprocess imported business modules; "
        f"rc={process.returncode} stdout={process.stdout[-1000:]!r} "
        f"stderr={process.stderr[-2000:]!r}"
    )


def runRound(agent, context, message: str):
    cancellation = threading.Event()

    def cancel():
        cancellation.set()
        agent.cancel()

    before = len(context.turns)
    watchdog = threading.Timer(ROUND_TIMEOUT, cancel)
    watchdog.daemon = True
    watchdog.start()
    try:
        result = agent.run(context, message)
    finally:
        watchdog.cancel()
        watchdog.join()
    events = context.turns[before:]
    assert result.context_id == context.id
    assert result.added_turn_ids == tuple(turn.id for turn in events)
    assert events and isinstance(events[0], Prompt) and events[0].content == message
    if cancellation.is_set():
        raise AssertionError(
            f"live round exceeded the {ROUND_TIMEOUT}s test watchdog; "
            f"status={result.status.name.lower()} error={result.error!r} "
            f"events={describeEvents(events)}"
        )
    return result, events


def assertPytestToolEvidence(
    events, expected: str, label: str,
) -> None:
    tools = [turn for turn in events if isinstance(turn, ToolCall)]
    assert tools, f"{label}: no tool turns; events={describeEvents(events)}"
    pytestTools = []
    for turn in tools:
        if isinstance(turn, BashToolCall):
            command, output = turn.command, turn.stdout + "\n" + turn.stderr
        elif isinstance(turn, CustomToolCall):
            command = json.dumps(turn.request, ensure_ascii=False)
            output = json.dumps(turn.response, ensure_ascii=False)
        else:
            continue
        if "pytest" in command.lower():
            pytestTools.append(output)
    assert pytestTools, (
        f"{label}: no tool command mentioned pytest; "
        f"tools={describeEvents(tools)}"
    )
    assert any(expected.lower() in text.lower() for text in pytestTools), (
        f"{label}: no pytest tool output contained {expected!r}; "
        f"pytest tools={describeTexts(pytestTools)}"
    )


def assertLastAssistant(context, result, label: str) -> None:
    assistants = [
        turn for turn in context.turns
        if turn.id in result.added_turn_ids and isinstance(turn, Answer)
    ]
    assert assistants, (
        f"{label}: no answer turn; turns={describeEvents(context.turns)}"
    )
    value = "".join(turn.content for turn in assistants)
    assert value == result.text, (
        f"{label}: answer turns do not match result text; "
        f"turns={value[:500]!r} result={result.text[:500]!r}"
    )
