import json
from pathlib import Path
import subprocess
import sys

import pytest

from docs.work.board import Board


pytestmark = pytest.mark.integration


@pytest.fixture
def journal(tmp_path):
    return tmp_path / "alternate proposals.jsonl"


@pytest.fixture
def run_cli(tmp_path, journal):
    script = Path(__file__).resolve().parents[2] / "docs" / "work" / "work.py"
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()

    def run(*args, cwd=other_cwd, check=True):
        return subprocess.run(
            [sys.executable, str(script), "--file", str(journal), "--json", *args],
            cwd=cwd,
            check=check,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )

    return run


def test_proposal_can_be_returned_revised_approved_and_completed(journal, run_cli):
    board = Board(journal)
    proposal = board.create("Cache policy", "Reduce repeated reads", ["Cache locally"])
    proposal_id, revision = proposal["id"], proposal["rev"]

    with pytest.raises(ValueError):
        board.comment(proposal_id, "   ", revision)
    with pytest.raises(ValueError):
        board.complete(proposal_id, "Verified repeated reads")

    review_comment = "Quantify disk usage"
    returned = board.comment(proposal_id, review_comment, revision)
    assert returned["status"] == "returned"
    with pytest.raises(ValueError):
        board.check(proposal_id)

    stale_revision = returned["rev"]
    revised = board.reply(proposal_id, solutions=["Reuse a shared cache"])
    assert revised["status"] == "pending"
    with pytest.raises(ValueError):
        board.update(proposal_id, reason="Replace the original rationale")

    current_revision = revised["rev"]
    with pytest.raises(ValueError):
        board.approve(proposal_id, 3, current_revision)
    with pytest.raises(ValueError):
        board.approve(proposal_id, True, current_revision)
    with pytest.raises(ValueError):
        board.approve(proposal_id, 1, stale_revision)

    approved = board.approve(proposal_id, 2, current_revision)
    with pytest.raises(ValueError):
        board.update(proposal_id, solutions=["Cache locally", "Use another cache"])
    with pytest.raises(ValueError):
        board.reply(proposal_id, solutions=["Drop caching"])
    with pytest.raises(ValueError):
        board.complete(proposal_id, "   ")

    assert board.check(proposal_id) == {
        "id": proposal_id,
        "rev": approved["rev"],
        "title": "Cache policy",
        "choice": 2,
        "solution": "Reuse a shared cache",
    }

    report = "Reused the shared cache and verified repeated reads"
    run_cli("complete", str(proposal_id), "--report", report)
    with pytest.raises(ValueError):
        board.complete(proposal_id, "Replace the report")
    with pytest.raises(ValueError):
        board.check(proposal_id)

    saved = json.loads(run_cli("show", str(proposal_id)).stdout)
    assert saved["status"] == "completed"
    assert saved["choice"] == 2
    assert saved["reason"] == "Reduce repeated reads"
    assert saved["solutions"] == ["Cache locally", "Reuse a shared cache"]
    assert [entry["comment"] for entry in saved["history"] if entry["action"] == "comment"] == [
        review_comment,
    ]
    assert [entry["report"] for entry in saved["history"] if entry["action"] == "complete"] == [
        report,
    ]


def test_legacy_denial_can_be_reopened_but_final_denial_survives_reload(journal):
    board = Board(journal)
    proposal = board.create("Cache policy", "Reduce repeated reads", ["Cache locally"])
    proposal_id = proposal["id"]
    legacy_comment = "Quantify disk usage"
    legacy_record = {
        "id": proposal_id, "rev": proposal["rev"] + 1, "action": "deny",
        "at": "2026-01-01T00:00:00+00:00", "comment": legacy_comment,
    }
    with journal.open("a", encoding="utf-8") as log:
        log.write(json.dumps(legacy_record) + "\n")
    legacy_log = journal.read_bytes()

    returned = board.get(proposal_id)
    assert returned["status"] == "returned"
    assert returned["history"][-1]["comment"] == legacy_comment
    assert journal.read_bytes() == legacy_log

    revised = board.reply(proposal_id, comment="The cache requires more disk space")
    revision = revised["rev"]
    with pytest.raises(ValueError):
        board.deny(proposal_id, "   ", revision)
    board.deny(proposal_id, "Disk usage exceeds the limit", revision)

    reopened = Board(journal)
    denied = reopened.get(proposal_id)
    assert denied["status"] == "denied"
    with pytest.raises(ValueError):
        reopened.reply(proposal_id, comment="Reopen the discussion")
    with pytest.raises(ValueError):
        reopened.approve(proposal_id, 1, denied["rev"])
    with pytest.raises(ValueError):
        reopened.complete(proposal_id, "Claim implementation")


def test_corrupt_log_rejects_reads_and_writes_without_changing_bytes(journal):
    board = Board(journal)
    board.create("Cache policy", "Reduce repeated reads", ["Cache locally"])
    with journal.open("ab") as log:
        log.write(b'{"action":\n')
    corrupt_log = journal.read_bytes()

    with pytest.raises(ValueError):
        board.all()
    with pytest.raises(ValueError):
        board.create("Retention policy", "Limit disk usage", ["Expire old entries"])

    assert journal.read_bytes() == corrupt_log


def test_cli_crud_and_check_across_working_directories(tmp_path, run_cli):
    creation = run_cli(
        "create", "--title", "Cache policy", "--reason", "Reduce repeated reads",
        "--solution", "Cache locally", cwd=tmp_path,
    )
    created_id = json.loads(creation.stdout)["id"]
    proposal_id = str(created_id)
    run_cli("update", proposal_id, "--reason", "Avoid repeated network requests")
    shown = json.loads(run_cli("show", proposal_id).stdout)
    assert shown["reason"] == "Avoid repeated network requests"
    listed = json.loads(run_cli("list").stdout)
    assert [proposal["id"] for proposal in listed] == [created_id]
    assert run_cli("check", proposal_id, check=False).returncode != 0

    run_cli("delete", proposal_id)
    assert json.loads(run_cli("list").stdout) == []
