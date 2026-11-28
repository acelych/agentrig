#!/usr/bin/env python3
"""Install, update, reinstall, uninstall, and inspect AgentRig in a Python 3.11+ environment."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _tui import (  # noqa: E402
    THEME,
    Option,
    is_interactive_tty,
    render_panel,
    select_one,
    status_err,
    status_info,
    status_ok,
    status_warn,
)

PKG_NAME = "agentrig"
MIN_PYTHON = (3, 11)


class SetupError(RuntimeError):
    """Expected operational failure reported cleanly to the user."""


@dataclass(frozen=True)
class TargetPython:
    executable: str
    version: str


@dataclass(frozen=True)
class InstallState:
    installed: bool
    version: str = ""
    mode: str = "none"  # standard | editable | none
    location: str = ""
    git_describe: str = ""
    source_root: str = ""


def _run_py(python_bin: str, code: str, *args: str, cwd: str | Path | None = "/") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [python_bin, "-c", code, *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
    )


def resolve_python(python_arg: str | None) -> TargetPython:
    candidate = python_arg or os.environ.get("PYTHON") or ""
    if not candidate:
        for name in ("python", "python3"):
            found = shutil.which(name)
            if found:
                candidate = found
                break
    if not candidate:
        raise SetupError("no Python interpreter found; activate a virtualenv or pass --python")

    if "/" in candidate:
        path = Path(candidate)
        if not (path.is_file() and os.access(path, os.X_OK)):
            raise SetupError(f"Python interpreter is not executable: {candidate}")
        resolved_candidate = str(path)
    else:
        found = shutil.which(candidate)
        if not found:
            raise SetupError(f"Python interpreter not found: {candidate}")
        resolved_candidate = found

    probe = _run_py(
        resolved_candidate,
        "import json, sys; print(json.dumps({'exe': sys.executable, 'ver': list(sys.version_info[:3])}))",
    )
    if probe.returncode != 0:
        raise SetupError(f"failed to inspect Python interpreter ({resolved_candidate}): {probe.stderr.strip()}")
    data = json.loads(probe.stdout)
    ver_tuple = tuple(data["ver"])
    ver_str = ".".join(str(x) for x in ver_tuple)
    exe = data["exe"]
    if ver_tuple < MIN_PYTHON:
        req = ".".join(str(x) for x in MIN_PYTHON)
        raise SetupError(
            f"Python >= {req} is required, found {ver_str} ({exe}); "
            f"activate a Python {req}+ environment or pass --python"
        )
    return TargetPython(executable=exe, version=ver_str)


def check_externally_managed(python_bin: str) -> None:
    proc = _run_py(
        python_bin,
        "import pathlib, sys, sysconfig; "
        "in_venv = (sys.prefix != sys.base_prefix) or hasattr(sys, 'real_prefix'); "
        "marker = pathlib.Path(sysconfig.get_path('stdlib')) / 'EXTERNALLY-MANAGED'; "
        "raise SystemExit(0 if (not in_venv and marker.exists()) else 1)",
    )
    if proc.returncode == 0:
        raise SetupError(
            f"target Python ({python_bin}) is externally managed (PEP 668); "
            "activate a virtualenv (venv / conda / uv) or pass --python"
        )


def resolve_installer(python_bin: str) -> str:
    if subprocess.run([python_bin, "-m", "pip", "--version"], capture_output=True).returncode == 0:
        return "pip"
    if shutil.which("uv"):
        return "uv"
    raise SetupError(f"neither pip (in {python_bin}) nor uv (on PATH) is available")


def has_setuptools(python_bin: str) -> bool:
    proc = _run_py(
        python_bin,
        "import setuptools; "
        "parts = tuple(int(p) for p in setuptools.__version__.split('.')[:2]); "
        "raise SystemExit(0 if parts >= (68, 0) else 1)",
    )
    return proc.returncode == 0


def git_describe_dir(directory: Path) -> str:
    if not shutil.which("git"):
        return "unknown"
    check = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        return "unknown"
    desc = subprocess.run(
        ["git", "-C", str(directory), "describe", "--tags", "--always", "--dirty"],
        capture_output=True,
        text=True,
    )
    return desc.stdout.strip() if desc.returncode == 0 and desc.stdout.strip() else "unknown"


def repo_version(python_bin: str) -> str:
    proc = _run_py(
        python_bin,
        "from pathlib import Path; import sys, tomllib; "
        "print(tomllib.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['version'])",
        str(REPO_ROOT / "pyproject.toml"),
    )
    if proc.returncode != 0:
        raise SetupError(f"failed to read version from pyproject.toml: {proc.stderr.strip()}")
    return proc.stdout.strip()


def inspect_installation(python_bin: str) -> InstallState:
    probe_code = """
import importlib.metadata as meta
import importlib.util as util
import json
from pathlib import Path
import subprocess

try:
    dist = meta.distribution("agentrig")
except meta.PackageNotFoundError:
    print(json.dumps({"installed": False}))
    raise SystemExit(0)

mode = "standard"
direct_info = None
direct = dist.read_text("direct_url.json")
if direct:
    try:
        direct_info = json.loads(direct)
        if direct_info.get("dir_info", {}).get("editable"):
            mode = "editable"
    except Exception:
        direct_info = None
if mode == "standard" and dist.files:
    if any(str(path).endswith(".pth") for path in dist.files):
        mode = "editable"

spec = util.find_spec("agentrig")
location = str(Path(spec.origin).resolve()) if spec and spec.origin else ""
source_root = str(Path(location).parent.parent) if (mode == "editable" and location) else ""

describe = ""
if mode == "editable" and source_root:
    try:
        proc = subprocess.run(
            ["git", "-C", source_root, "describe", "--tags", "--always", "--dirty"],
            capture_output=True, text=True, check=True,
        )
        describe = proc.stdout.strip()
    except Exception:
        describe = ""

if not describe:
    recorded = dist.read_text("git_describe.txt")
    if recorded:
        describe = recorded.strip()

if not describe and isinstance(direct_info, dict):
    commit = direct_info.get("vcs_info", {}).get("commit_id")
    if isinstance(commit, str) and commit:
        describe = commit[:7]

print(json.dumps({
    "installed": True,
    "version": dist.version,
    "mode": mode,
    "location": location,
    "git_describe": describe or "unknown",
    "source_root": source_root,
}))
"""
    proc = _run_py(python_bin, probe_code)
    if proc.returncode != 0:
        raise SetupError(f"failed to inspect installed package: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    if not data.get("installed"):
        return InstallState(installed=False)
    return InstallState(
        installed=True,
        version=data["version"],
        mode=data["mode"],
        location=data["location"],
        git_describe=data["git_describe"],
        source_root=data["source_root"],
    )


def compare_versions(state: InstallState, target_ver: str, target_desc: str) -> tuple[str, str]:
    """Return (kind, message) where kind is 'none' | 'ok' | 'warn'."""
    if not state.installed:
        return "none", f"not installed (target {target_ver} @ {target_desc})"

    if state.git_describe == "unknown" or target_desc == "unknown":
        if state.version == target_ver:
            return (
                "warn",
                f"same package version ({target_ver}), git revision unavailable "
                f"(installed {state.git_describe}, target {target_desc})",
            )
        return (
            "warn",
            f"different package version (installed {state.version} @ {state.git_describe} "
            f"-> target {target_ver} @ {target_desc})",
        )

    if state.version == target_ver and state.git_describe == target_desc:
        if state.mode == "editable" and state.source_root and Path(state.source_root) != REPO_ROOT:
            return (
                "warn",
                f"same revision ({target_ver} @ {target_desc}), "
                f"but editable points to another checkout ({state.source_root})",
            )
        return "ok", f"up-to-date ({target_ver} @ {target_desc})"

    return (
        "warn",
        f"differs (installed {state.version} @ {state.git_describe} "
        f"-> target {target_ver} @ {target_desc})",
    )


def format_compare(kind: str, text: str) -> str:
    if kind == "ok":
        return THEME.ok(text)
    if kind == "warn":
        return THEME.warn(text)
    return THEME.muted(text)


def record_git_describe_metadata(python_bin: str, describe: str) -> None:
    if not describe or describe == "unknown":
        return
    code = """
import base64, csv, hashlib, importlib.metadata as meta, io
from pathlib import Path
import sys

describe = sys.argv[1].strip()
dist = meta.distribution("agentrig")
dist_dir = Path(dist._path)
if not dist_dir.is_dir():
    raise SystemExit(0)

rel_name = f"{dist_dir.name}/git_describe.txt"
data = (describe + "\\n").encode("utf-8")
(dist_dir / "git_describe.txt").write_bytes(data)

record_file = dist_dir / "RECORD"
if record_file.is_file():
    rows = list(csv.reader(record_file.read_text(encoding="utf-8").splitlines()))
    rows = [row for row in rows if not row or row[0] != rel_name]
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    rows.append([rel_name, f"sha256={digest}", str(len(data))])
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\\n").writerows(rows)
    record_file.write_text(buf.getvalue(), encoding="utf-8")
"""
    proc = _run_py(python_bin, code, describe)
    if proc.returncode != 0:
        status_warn(f"could not record git_describe metadata: {proc.stderr.strip()}")


def build_local_wheel(python_bin: str, out_dir: Path, editable: bool, git_desc: str) -> Path:
    code = """
import base64, csv, hashlib, io
from pathlib import Path
import sys, tomllib, zipfile

repo = Path(sys.argv[1]).resolve()
out_dir = Path(sys.argv[2]).resolve()
editable = sys.argv[3] == "1"
git_desc = sys.argv[4].strip()

project = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["project"]
name = project["name"]
version = project["version"]
summary = project.get("description", "")
requires_python = project.get("requires-python", "")

dist_info = f"{name}-{version}.dist-info"
wheel_path = out_dir / f"{name}-{version}-py3-none-any.whl"

metadata_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
if summary:
    metadata_lines.append(f"Summary: {summary}")
if requires_python:
    metadata_lines.append(f"Requires-Python: {requires_python}")
metadata_bytes = ("\\n".join(metadata_lines) + "\\n").encode("utf-8")

wheel_bytes = (
    "Wheel-Version: 1.0\\n"
    "Generator: agentrig-setup\\n"
    "Root-Is-Purelib: true\\n"
    "Tag: py3-none-any\\n"
).encode("utf-8")

records = []

def write_entry(zf, arcname, data):
    zf.writestr(arcname, data)
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    records.append((arcname, f"sha256={digest}", str(len(data))))

with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    if editable:
        write_entry(zf, f"{name}.pth", (str(repo) + "\\n").encode("utf-8"))
    else:
        pkg_root = repo / name
        for path in sorted(pkg_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(repo)
            if "__pycache__" in rel.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.suffix == ".py" or (rel.parts[:2] == (name, "prompts") and path.suffix == ".md"):
                write_entry(zf, rel.as_posix(), path.read_bytes())

    write_entry(zf, f"{dist_info}/METADATA", metadata_bytes)
    write_entry(zf, f"{dist_info}/WHEEL", wheel_bytes)
    if git_desc and git_desc != "unknown":
        write_entry(zf, f"{dist_info}/git_describe.txt", (git_desc + "\\n").encode("utf-8"))

    record_path = f"{dist_info}/RECORD"
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\\n")
    writer.writerows(records)
    writer.writerow((record_path, "", ""))
    zf.writestr(record_path, buf.getvalue().encode("utf-8"))

print(wheel_path)
"""
    proc = _run_py(python_bin, code, str(REPO_ROOT), str(out_dir), "1" if editable else "0", git_desc)
    if proc.returncode != 0:
        raise SetupError(f"failed to build local wheel: {proc.stderr.strip()}")
    return Path(proc.stdout.strip())


def verify_installation(python_bin: str) -> None:
    code = """
from importlib.resources import files
from pathlib import Path
import agentrig
import agentrig.harness.native.runtime as native_runtime

assert hasattr(agentrig, "Agent"), "missing Agent export"
prompt_file = files("agentrig").joinpath("prompts", "native-run-command.md")
assert prompt_file.is_file(), "missing prompts/native-run-command.md"
transport = Path(native_runtime.__file__).with_name("transport.py")
assert transport.is_file(), "missing native/transport.py"
print(Path(agentrig.__file__).resolve())
"""
    proc = _run_py(python_bin, code)
    if proc.returncode != 0:
        raise SetupError(f"post-install verification failed: {proc.stderr.strip()}")
    status_ok(f"verified: {proc.stdout.strip()}")


def run_pip_install(
    python: TargetPython,
    installer: str,
    *,
    force_reinstall: bool,
    editable: bool,
    with_test: bool,
) -> None:
    target_ver = repo_version(python.executable)
    target_desc = git_describe_dir(REPO_ROOT)
    mode_label = "editable" if editable else "standard"

    cmd = [python.executable, "-m", "pip", "install"] if installer == "pip" else ["uv", "pip", "install", "--python", python.executable]
    if force_reinstall:
        cmd.append("--force-reinstall")

    setuptools_ok = has_setuptools(python.executable)
    if not with_test and not setuptools_ok:
        with tempfile.TemporaryDirectory(prefix="agentrig-wheel-") as tmp:
            wheel = build_local_wheel(python.executable, Path(tmp), editable, target_desc)
            cmd.extend(["--no-deps", "--no-index", str(wheel)])
            status_info(
                f"installing {PKG_NAME} {target_ver} ({target_desc}) via {installer} "
                f"[offline, {mode_label}] -> {python.executable}"
            )
            res = subprocess.run(cmd)
            if res.returncode != 0:
                raise SetupError(f"{installer} install failed with exit code {res.returncode}")
        verify_installation(python.executable)
        return

    target = f"{REPO_ROOT}[test]" if with_test else str(REPO_ROOT)
    if not with_test:
        cmd.append("--no-deps")
    if setuptools_ok:
        cmd.append("--no-build-isolation")
    if editable:
        cmd.extend(["-e", target])
    else:
        cmd.append(target)

    status_info(
        f"installing {PKG_NAME} {target_ver} ({target_desc}) via {installer} "
        f"[{mode_label}] -> {python.executable}"
    )
    res = subprocess.run(cmd)
    if res.returncode != 0:
        raise SetupError(f"{installer} install failed with exit code {res.returncode}")
    record_git_describe_metadata(python.executable, target_desc)
    verify_installation(python.executable)


def run_pip_uninstall(python_bin: str, installer: str) -> None:
    cmd = (
        [python_bin, "-m", "pip", "uninstall", "-y", PKG_NAME]
        if installer == "pip"
        else ["uv", "pip", "uninstall", "--python", python_bin, PKG_NAME]
    )
    res = subprocess.run(cmd)
    if res.returncode != 0:
        raise SetupError(f"{installer} uninstall failed with exit code {res.returncode}")


def render_status_card(python: TargetPython, *, with_test: bool | None = None) -> tuple[InstallState, str, str]:
    state = inspect_installation(python.executable)
    target_ver = repo_version(python.executable)
    target_desc = git_describe_dir(REPO_ROOT)
    kind, cmp_text = compare_versions(state, target_ver, target_desc)

    rows: list[tuple[str, str]] = [
        ("Python", f"{python.executable} ({python.version})"),
        ("Repo", str(REPO_ROOT)),
        ("Target", f"{target_ver} ({target_desc})"),
    ]
    if state.installed:
        rows.append(("Installed", f"{state.version} ({state.git_describe}) [{state.mode}]"))
        rows.append(("Location", state.location or "unknown"))
    else:
        rows.append(("Installed", THEME.muted("not installed")))
    rows.append(("Compare", format_compare(kind, cmp_text)))
    if with_test is not None:
        rows.append(("Options", f"with-test={'on' if with_test else 'off'}"))

    render_panel("AgentRig Setup", rows)
    return state, target_ver, target_desc


def cmd_status(python: TargetPython) -> None:
    state = inspect_installation(python.executable)
    target_ver = repo_version(python.executable)
    target_desc = git_describe_dir(REPO_ROOT)
    kind, cmp_text = compare_versions(state, target_ver, target_desc)

    if is_interactive_tty():
        render_status_card(python)
        return

    print(f"Python:    {python.executable} ({python.version})")
    print(f"Repo:      {REPO_ROOT}")
    print(f"Target:    {target_ver} ({target_desc})")
    if state.installed:
        print(f"Installed: {state.version} ({state.git_describe}) [{state.mode}]")
        print(f"Location:  {state.location or 'unknown'}")
    else:
        print("Installed: not installed")
    print(f"Compare:   {cmp_text}")


def cmd_install(python: TargetPython, *, editable: bool, with_test: bool) -> None:
    check_externally_managed(python.executable)
    installer = resolve_installer(python.executable)
    state = inspect_installation(python.executable)
    target_ver = repo_version(python.executable)
    target_desc = git_describe_dir(REPO_ROOT)
    if state.installed:
        _, cmp_text = compare_versions(state, target_ver, target_desc)
        raise SetupError(
            f"{PKG_NAME} is already installed ({state.version} @ {state.git_describe}, {state.mode}; {cmp_text}). "
            "Use 'reinstall' or 'update'"
        )
    run_pip_install(python, installer, force_reinstall=False, editable=editable, with_test=with_test)


def cmd_reinstall(python: TargetPython, *, editable: bool, with_test: bool) -> None:
    check_externally_managed(python.executable)
    installer = resolve_installer(python.executable)
    state = inspect_installation(python.executable)
    target_ver = repo_version(python.executable)
    target_desc = git_describe_dir(REPO_ROOT)
    _, cmp_text = compare_versions(state, target_ver, target_desc)
    status_info(f"compare: {cmp_text}")
    run_pip_install(python, installer, force_reinstall=True, editable=editable, with_test=with_test)


def cmd_update(python: TargetPython, *, editable: bool, with_test: bool) -> None:
    check_externally_managed(python.executable)
    installer = resolve_installer(python.executable)
    if not shutil.which("git"):
        raise SetupError("'update' requires git")
    check = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--is-inside-work-tree"], capture_output=True)
    if check.returncode != 0:
        raise SetupError(f"not a git repository: {REPO_ROOT}")
    dirty = subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"], capture_output=True, text=True)
    if dirty.stdout.strip():
        raise SetupError("working tree has uncommitted changes; commit/stash first or run 'reinstall'")

    state = inspect_installation(python.executable)
    old_desc = git_describe_dir(REPO_ROOT)

    use_editable = editable or (state.installed and state.mode == "editable")
    desired_mode = "editable" if use_editable else "standard"

    status_info("pulling latest commits (git pull --ff-only)...")
    pull = subprocess.run(["git", "-C", str(REPO_ROOT), "pull", "--ff-only"])
    if pull.returncode != 0:
        raise SetupError(f"git pull --ff-only failed with exit code {pull.returncode}")

    new_ver = repo_version(python.executable)
    new_desc = git_describe_dir(REPO_ROOT)
    if old_desc != new_desc:
        status_info(f"repo updated: {old_desc} -> {new_desc}")
    else:
        status_info(f"repo unchanged: {new_desc}")

    if not state.installed:
        status_info(f"{PKG_NAME} is not installed yet; installing {new_ver} ({new_desc})")
        run_pip_install(python, installer, force_reinstall=False, editable=use_editable, with_test=with_test)
        return

    same_checkout = not (desired_mode == "editable" and state.source_root and Path(state.source_root) != REPO_ROOT)
    if (
        not with_test
        and state.mode == desired_mode
        and same_checkout
        and state.version == new_ver
        and state.git_describe != "unknown"
        and new_desc != "unknown"
        and state.git_describe == new_desc
    ):
        status_ok(f"already up-to-date ({new_ver} @ {new_desc}, {state.mode}); skipping reinstall")
        return

    status_info(
        f"updating installed package: {state.version} ({state.git_describe}, {state.mode}) "
        f"-> {new_ver} ({new_desc}, {desired_mode})"
    )
    run_pip_install(python, installer, force_reinstall=True, editable=use_editable, with_test=with_test)


def cmd_uninstall(python: TargetPython) -> None:
    check_externally_managed(python.executable)
    installer = resolve_installer(python.executable)
    state = inspect_installation(python.executable)
    if not state.installed:
        status_info(f"{PKG_NAME} is not installed in {python.executable}; nothing to do")
        return

    status_info(f"uninstalling {PKG_NAME} {state.version} ({state.git_describe}, {state.mode})...")
    run_pip_uninstall(python.executable, installer)

    after = inspect_installation(python.executable)
    if after.installed:
        raise SetupError(f"{PKG_NAME} is still detected after uninstall; check for duplicate installations")
    status_ok("uninstalled (user data in ~/.agents/agentrig/ was not removed)")


def cmd_interactive(python: TargetPython, *, with_test: bool) -> None:
    while True:
        render_status_card(python, with_test=with_test)
        options = [
            Option("install", "install", "Install (standard)", shortcut="1"),
            Option("install-e", "install -e", "Install (editable)", shortcut="2"),
            Option("update", "update", "Pull latest commits and refresh if needed", shortcut="3"),
            Option("reinstall", "reinstall", "Force reinstall (standard)", shortcut="4"),
            Option("reinstall-e", "reinstall -e", "Force reinstall (editable)", shortcut="5"),
            Option("uninstall", "uninstall", "Uninstall (preserves ~/.agents/agentrig/)", shortcut="6"),
            Option("refresh", "refresh", "Refresh status", shortcut="7"),
            Option("toggle-test", f"toggle --with-test [{'on' if with_test else 'off'}]", "Include pytest>=8 extras", shortcut="t"),
            Option("quit", "quit", "Exit setup", shortcut="q"),
        ]
        choice = select_one("Select an action", options, allow_cancel=True)
        if choice is None or choice == "quit":
            break
        if choice == "refresh":
            continue
        if choice == "toggle-test":
            with_test = not with_test
            continue

        try:
            if choice == "install":
                cmd_install(python, editable=False, with_test=with_test)
            elif choice == "install-e":
                cmd_install(python, editable=True, with_test=with_test)
            elif choice == "update":
                cmd_update(python, editable=False, with_test=with_test)
            elif choice == "reinstall":
                cmd_reinstall(python, editable=False, with_test=with_test)
            elif choice == "reinstall-e":
                cmd_reinstall(python, editable=True, with_test=with_test)
            elif choice == "uninstall":
                cmd_uninstall(python)
        except SetupError as error:
            status_err(str(error))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/setup.py",
        description="Install, update, reinstall, uninstall, and inspect AgentRig in the active Python environment.",
        epilog="Running with no command in a terminal opens the interactive menu.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=("install", "update", "reinstall", "uninstall", "status"),
        help="Action to run non-interactively",
    )
    parser.add_argument("-i", "--interactive", action="store_true", help="Open the interactive menu")
    parser.add_argument("-e", "--editable", action="store_true", help="Install or reinstall in editable mode")
    parser.add_argument("--with-test", action="store_true", help="Also install optional test dependencies (pytest>=8)")
    parser.add_argument("--python", dest="python_arg", default=None, help="Target Python interpreter (overrides PYTHON)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command and args.interactive:
        status_err(f"--interactive cannot be combined with command '{args.command}'")
        return 1
    if args.command in ("uninstall", "status") and (args.editable or args.with_test):
        status_err(f"'{args.command}' does not accept --editable or --with-test")
        return 1

    action = args.command
    if not action:
        if args.interactive or is_interactive_tty():
            action = "interactive"
        else:
            parser.print_help()
            return 1

    try:
        python = resolve_python(args.python_arg)
        if action == "interactive":
            cmd_interactive(python, with_test=args.with_test)
        elif action == "status":
            cmd_status(python)
        elif action == "install":
            cmd_install(python, editable=args.editable, with_test=args.with_test)
        elif action == "reinstall":
            cmd_reinstall(python, editable=args.editable, with_test=args.with_test)
        elif action == "update":
            cmd_update(python, editable=args.editable, with_test=args.with_test)
        elif action == "uninstall":
            cmd_uninstall(python)
    except SetupError as error:
        status_err(str(error))
        return 1
    except KeyboardInterrupt:
        print()
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
