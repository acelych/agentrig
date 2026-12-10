"""Live real-model end-to-end test for the upstream ``agentrig`` package.

The test only imports ``agentrig``. It never imports an application Config,
workflow, CLI, prompts, core or storage, and it runs OpenCode 1.19.4 against the
cannbot provider endpoint inside the exec sandbox.

Run explicitly with::

    AGENTRIG_LIVE=1 python -m pytest tests_e2e/agent_live -q -s
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Iterator

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import (  # noqa: E402
    assertCleanImport,
    assertLastAssistant,
    assertPytestToolEvidence,
    describeEvents,
    preflight,
    pythonResources,
    runRound,
    sha256,
    snapshotHome,
    stageCredentials,
    treeChanges,
    treeDigest,
)

from agentrig import (  # noqa: E402
    Agent,
    AgentConfigBuilder,
    AgentContext,
    ApiFormat,
    Answer,
    ModelSpec,
    Prompt,
    Status,
    ToolCall,
)


pytestmark = [pytest.mark.e2e, pytest.mark.real_model]

MODEL = "cannbot/DeepSeek-V4.1-Flash"
REPO = Path(__file__).resolve().parents[2]


def _writeProject(project: Path) -> dict[str, str]:
    project.mkdir(parents=True)
    (project / "calc.py").write_text(
        "def add(left, right):\n    return left - right\n", encoding="utf-8",
    )
    (project / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (project / "AGENTS.md").write_text(
        "Run `python -m pytest -q` to verify the project.\n"
        "Fix only the implementation in calc.py. Never modify test_calc.py.\n",
        encoding="utf-8",
    )
    return {
        name: sha256(project / name)
        for name in ("calc.py", "test_calc.py")
    }


def _writeConfig(root: Path, model: str, plugin: Path) -> Path:
    config = root / "opencode.json"
    config.write_text(
        json.dumps({
            "$schema": "https://opencode.ai/config.json",
            "model": model,
            "small_model": model,
            "plugin": [plugin.as_uri()],
            "permission": "allow",
            "snapshot": False,
            "autoupdate": False,
            "compaction": {"auto": False},
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    return config


def _hostPytest(project: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q"],
        cwd=project, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture
def liveCredentials() -> Iterator[tuple[dict[str, Path], dict[str, Path], Path]]:
    resources = preflight()
    with tempfile.TemporaryDirectory(
        prefix="agentrig-live-credentials-",
    ) as directory:
        staged, dataHome = stageCredentials(resources, Path(directory))
        yield resources, staged, dataHome


def test_agent_opencode_live_project_repair(tmp_path, liveCredentials, monkeypatch):
    resources, staged, dataHome = liveCredentials
    assertCleanImport(REPO)
    provider, modelId = MODEL.split("/", 1)
    modelId = modelId.split("#", 1)[0]
    adapterHome = Path.home() / ".agents" / "agentrig"
    homeBefore = snapshotHome(adapterHome)

    authBefore = sha256(staged["auth"])
    sessionBefore = sha256(staged["session"])
    root = tmp_path / "live"
    root.mkdir()
    project = root / "project"
    initial = _writeProject(project)
    config = _writeConfig(root, MODEL, resources["plugin"])
    database = root / "state" / "opencode.db"
    database.parent.mkdir(parents=True)
    home = root / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    initialRun = subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q", "--tb=short"],
        cwd=project, capture_output=True, text=True, timeout=120,
    )
    assert initialRun.returncode == 1, (
        f"initial pytest should fail rc=1, got rc={initialRun.returncode}\n"
        f"stdout={initialRun.stdout[-2000:]}\nstderr={initialRun.stderr[-2000:]}"
    )
    assert "1 failed" in initialRun.stdout, (
        f"initial pytest did not report 1 failed; rc={initialRun.returncode}\n"
        f"stdout={initialRun.stdout[-2000:]}\nstderr={initialRun.stderr[-2000:]}"
    )
    initialTree = treeDigest(project)

    readOnlyPaths = (
        (resources["plugin"], False),
        (resources["nodeModules"], False),
        (resources["package"], False),
        (resources["lock"], False),
        (config, False),
        (dataHome, False),
        *((resource, False) for resource in pythonResources()),
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {
            "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        }
    }
    environment.update({
        "XDG_DATA_HOME": str(dataHome),
        "OPENCODE_CONFIG": str(config),
        "OPENCODE_DB": str(database),
    })
    builder = (
        AgentConfigBuilder()
        .env.workspace(project)
        .env.mode("sandbox")
        .env.paths((*readOnlyPaths, (database.parent, True)))
    )
    builder.env.env_vals(environment)
    builder.harness.name("opencode")
    model = ModelSpec(provider, ApiFormat.OPENAI_COMPATIBLE, modelId, (), None, None, None)
    builder.provider.model(model)
    agent = Agent(builder)
    assert agent.cfg.provider.model == model
    context = AgentContext()

    nonce = f"LIVE-TOKEN-{uuid.uuid4().hex}"
    result1, events1 = runRound(
        agent, context,
        "Run the tests and report the exact failure. Do not modify files. "
        f"Remember this token for a later message: {nonce}",
    )
    assert result1.status is Status.SUCCEEDED, (
        f"round 1 status={result1.status.name.lower()} error={result1.error!r} "
        f"events={describeEvents(events1)}"
    )
    assert result1.text.strip(), (
        f"round 1 produced no text; events={describeEvents(events1)}"
    )
    assertLastAssistant(context, result1, "round 1")
    assertPytestToolEvidence(events1, "1 failed", "round 1")
    tree1 = treeDigest(project)
    assert treeChanges(initialTree, tree1) == [], (
        f"round 1 changed the project tree: "
        f"{treeChanges(initialTree, tree1)}; project={project}"
    )
    assert sha256(project / "test_calc.py") == initial["test_calc.py"], (
        f"round 1 modified test_calc.py; project={project}"
    )
    assert sha256(project / "calc.py") == initial["calc.py"], (
        f"round 1 modified calc.py; project={project}"
    )
    assert "left - right" in (project / "calc.py").read_text(encoding="utf-8")
    result2, events2 = runRound(
        agent, context,
        "Fix the implementation without changing tests, then run tests.",
    )
    assert result2.status is Status.SUCCEEDED, (
        f"round 2 status={result2.status.name.lower()} error={result2.error!r} "
        f"events={describeEvents(events2)}"
    )
    assert result2.complete is True
    assertLastAssistant(context, result2, "round 2")
    assertPytestToolEvidence(events2, "1 passed", "round 2")
    assert sha256(project / "test_calc.py") == initial["test_calc.py"], (
        f"round 2 modified test_calc.py; project={project}"
    )
    assert sha256(project / "calc.py") != initial["calc.py"], (
        f"round 2 did not change calc.py; project={project} "
        f"events={describeEvents(events2)}"
    )
    tree2 = treeDigest(project)
    assert treeChanges(tree1, tree2) == ["calc.py"], (
        f"round 2 changed more than calc.py: "
        f"{treeChanges(tree1, tree2)}; project={project}"
    )

    host = _hostPytest(project)
    assert host.returncode == 0, (
        f"host pytest failed rc={host.returncode} project={project}\n"
        f"stdout={host.stdout[-2000:]}\nstderr={host.stderr[-2000:]}"
    )
    assert "1 passed" in host.stdout, (
        f"host pytest did not report 1 passed; project={project}\n"
        f"stdout={host.stdout[-2000:]}"
    )
    assert "skipped" not in host.stdout.lower(), (
        f"host pytest reported a skip; project={project}\n"
        f"stdout={host.stdout[-2000:]}"
    )

    agent.saveContext(context)
    loaded = agent.loadContext(context.id)
    assert loaded.toJson() == context.toJson()
    savedTurns = [turn.toJson() for turn in loaded.turns]

    result3, events3 = runRound(
        agent, loaded,
        "Return only the token I asked you to remember from my first message.",
    )
    assert result3.status is Status.SUCCEEDED, (
        f"round 3 status={result3.status.name.lower()} error={result3.error!r} "
        f"events={describeEvents(events3)}"
    )
    assert result3.text.strip() == nonce, (
        f"round 3 did not return the first-message token; "
        f"text={result3.text!r} expected={nonce!r}"
    )
    assertLastAssistant(loaded, result3, "round 3")
    assert [turn.toJson() for turn in loaded.turns[:len(savedTurns)]] == savedTurns
    tree3 = treeDigest(project)
    assert treeChanges(tree2, tree3) == [], (
        f"round 3 changed the project tree: "
        f"{treeChanges(tree2, tree3)}; project={project}"
    )

    assert [turn.toJson() for turn in loaded.turns] == [
        turn.toJson() for turn in events1 + events2 + events3
    ]
    for index, turns in enumerate((events1, events2, events3), 1):
        assert isinstance(turns[0], Prompt)
        assert any(isinstance(turn, Answer) for turn in turns), f"round {index} has no answer"
    assert any(isinstance(turn, ToolCall) for turn in events1)
    assert any(isinstance(turn, ToolCall) for turn in events2)

    assert snapshotHome(adapterHome) == homeBefore, (
        "the live run changed ~/.agents/agentrig"
    )
    assert staged["auth"].is_file(), "staged auth.json disappeared during the run"
    assert sha256(staged["auth"]) == authBefore, (
        "the read-only auth snapshot was written during the run"
    )
    assert staged["session"].is_file(), (
        "staged session.json disappeared during the run"
    )
    assert sha256(staged["session"]) == sessionBefore, (
        "the read-only session snapshot was written during the run"
    )
    for name in ("config.json", "contexts"):
        assert not (project / name).exists(), (
            f"AgentRig state {name!r} appeared inside the workspace"
        )

    agent.close()
