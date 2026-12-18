import json
from pathlib import Path
import subprocess
import sys

import pytest

from docs.work.board import Board
from docs.work.feed import Feed


pytestmark = pytest.mark.integration


@pytest.fixture
def journal(tmp_path):
    return tmp_path / "alternate proposals.jsonl"


@pytest.fixture
def run_cli(tmp_path, journal):
    script = Path(__file__).resolve().parents[2] / "docs" / "work" / "work.py"
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()

    def run(*args, cwd=other_cwd, check=True, stdin=None):
        return subprocess.run(
            [sys.executable, str(script), "--file", str(journal), "--json", *args],
            cwd=cwd,
            check=check,
            capture_output=True,
            input=stdin,
            text=True,
            encoding="utf-8",
            timeout=10,
        )

    return run


def test_grouped_solution_edits_preserve_the_other_field(run_cli, journal):
    create = ("proposal", "create", "--title", "Title", "--reason", "Reason")
    assert json.loads(run_cli(*create, "--dry-run").stdout)["dry_run"]
    assert not journal.exists()
    run_cli(*create)
    run_cli("proposal", "edit", "1", "--title", "Changed")
    run_cli("solution", "add", "1", "--body", "First", "--no-architecture")
    edit = ("solution", "edit", "1", "1")
    base = Path(__file__).resolve().parents[2] / "docs/mmds/agent-class-model.mmd"
    model = base.read_text(encoding="utf-8").replace("direction TB", "direction LR")
    run_cli(*edit, "--architecture-mmd", "-", stdin=model)
    show = ("solution", "show", "1", "1")
    diff = json.loads(run_cli(*show, "--architecture").stdout)
    assert json.loads(run_cli(*show, "--body").stdout) == "First"
    run_cli(*edit, "--architecture-mmd", str(base), "--body", "Same architecture")
    assert json.loads(run_cli(*show, "--architecture").stdout) == diff
    assert json.loads(run_cli(*show, "--body").stdout) == "Same architecture"
    run_cli(*edit, "--body-file", "-", stdin="Revised\n\nText")
    assert json.loads(run_cli(*show, "--architecture").stdout) == diff
    assert json.loads(run_cli(*show, "--body").stdout) == "Revised\n\nText"
    run_cli("solution", "delete", "1", "1")
    assert json.loads(run_cli("solution", "list", "1").stdout)["entries"] == []
    run_cli("proposal", "delete", "1")
    assert json.loads(run_cli("proposal", "list").stdout) == []


def test_atomic_replacement_failure_keeps_original(journal, monkeypatch):
    board = Board(journal)
    board.create("Title", "Reason", ["Plan"])
    before = journal.read_bytes()
    def fail(*args):
        raise OSError("replace failed")
    monkeypatch.setattr("docs.work.board.os.replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        board.edit(1, 1, "Revised plan")
    assert journal.read_bytes() == before
    assert list(journal.parent.iterdir()) == [journal]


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
    edited = board.edit(proposal_id, 1, "Reuse a shared cache")
    assert edited["status"] == "returned"
    assert len(edited["history"]) == len(returned["history"])
    revised = board.reply(proposal_id, "Updated disk usage")
    assert revised["status"] == "pending"
    with pytest.raises(ValueError):
        board.update(proposal_id, reason="Replace the original rationale")

    current_revision = revised["rev"]
    with pytest.raises(ValueError):
        board.approve(proposal_id, 2, current_revision)
    with pytest.raises(ValueError):
        board.approve(proposal_id, True, current_revision)
    with pytest.raises(ValueError):
        board.approve(proposal_id, 1, stale_revision)

    approved = board.approve(proposal_id, 1, current_revision)
    with pytest.raises(ValueError):
        board.add(proposal_id, "Use another cache")
    with pytest.raises(ValueError):
        board.edit(proposal_id, 1, "Drop caching")
    with pytest.raises(ValueError):
        board.complete(proposal_id, "   ")

    assert board.check(proposal_id) == {
        "id": proposal_id,
        "rev": approved["rev"],
        "title": "Cache policy",
        "choice": 1,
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
    assert saved["choice"] == 1
    assert saved["reason"] == "Reduce repeated reads"
    assert saved["solutions"] == ["Reuse a shared cache"]
    assert "Cache locally" not in journal.read_text()
    assert [entry["comment"] for entry in saved["history"] if entry["action"] == "comment"] == [
        review_comment,
    ]
    assert [entry["report"] for entry in saved["history"] if entry["action"] == "complete"] == [
        report,
    ]


def test_approved_proposal_can_be_returned_without_erasing_approval(journal, run_cli):
    base = Path(__file__).resolve().parents[2] / "docs/mmds/agent-class-model.mmd"
    model = journal.with_suffix(".mmd")
    source = base.read_text(encoding="utf-8")
    model.write_text(source.replace("direction TB", "direction LR"), encoding="utf-8")

    created = json.loads(run_cli(
        "create", "--title", "Review", "--reason", "Scope", "--solution", "Original",
        "--architecture-mmd", str(model),
    ).stdout)
    board = Board(journal)
    approved = board.approve(created["id"], 1, created["rev"])

    stale = run_cli(
        "return", str(created["id"]), "--comment", "Needs a safer design", "--rev", str(approved["rev"] - 1),
        check=False,
    )
    assert stale.returncode != 0
    assert board.get(created["id"])["status"] == "approved"

    returned = json.loads(run_cli(
        "return", str(created["id"]), "--comment", "Needs a safer design", "--rev", str(approved["rev"]),
    ).stdout)
    assert returned["status"] == "returned"
    assert [entry["action"] for entry in returned["history"]] == ["create", "approve", "return"]

    model.write_text(source.replace("direction TB", "direction RL"), encoding="utf-8")
    revised = json.loads(run_cli(
        "edit", str(created["id"]), "1", "--solution", "Safer design", "--architecture-mmd", str(model),
    ).stdout)
    assert revised["status"] == "returned"
    assert revised["history"][1]["action"] == "approve"
    assert "direction RL" in revised["solutions"][0]["architecture_diff"]

    resubmitted = json.loads(run_cli(
        "reply", str(created["id"]), "--comment", "Updated the design",
    ).stdout)
    assert resubmitted["status"] == "pending"
    assert [entry["action"] for entry in resubmitted["history"]] == [
        "create", "approve", "return", "reply",
    ]


def test_cli_edit_and_add_do_not_create_discussion_entries(journal, run_cli):
    board = Board(journal)
    post = board.create("Review", "Scope", ["draft"])
    number = str(post["id"])
    run_cli("reply", number, "--comment", "Clarification")
    prior = board.get(post["id"])
    run_cli("edit", number, "1", "--solution", "first", "--no-architecture")
    with pytest.raises(ValueError, match="过期"):
        board.approve(post["id"], 1, prior["rev"])
    run_cli("add", number, "--solution", "second", "--no-architecture")
    run_cli("edit", number, "2", "--solution", "final", "--no-architecture")
    reopened = Board(journal)
    latest = reopened.get(post["id"])
    assert latest["solutions"] == ["first", "final"]
    assert latest["history"][1:] == prior["history"][1:]
    assert "solutions" not in latest["history"][1]
    raw = journal.read_bytes()
    assert b"draft" not in raw and b"second" not in raw
    assert run_cli("reply", number, "--solution", "extra", check=False).returncode != 0
    assert run_cli("edit", number, "3", "--solution", "extra", "--no-architecture", check=False).returncode != 0
    assert journal.read_bytes() == raw
    reopened.approve(post["id"], 2, latest["rev"])
    assert board.check(post["id"])["solution"] == "final"


def test_architecture_diff_is_reviewed_and_approved_with_its_plan(journal, run_cli, monkeypatch):
    base = Path(__file__).resolve().parents[2] / "docs/mmds/agent-class-model.mmd"
    model = journal.with_suffix(".mmd")
    source = base.read_text(encoding="utf-8")
    args = ("create", "--title", "Review", "--reason", "Scope", "--solution", "Body")
    assert run_cli(*args, check=False).returncode != 0
    assert run_cli(*args, "--architecture-mmd", str(base), check=False).returncode != 0
    assert not journal.exists()
    model.write_text(source.replace("direction TB", "direction LR"), encoding="utf-8")
    run_cli(*args, "--architecture-mmd", str(model))
    board = Board(journal)
    initial = board.get(1)
    model.write_text(source.replace("direction TB", "direction RL"), encoding="utf-8")
    run_cli("edit", "1", "1", "--solution", "Body", "--architecture-mmd", str(model))
    with pytest.raises(ValueError, match="过期"):
        board.approve(1, 1, initial["rev"])
    post = board.add(1, "Other")
    ui = Feed(board)
    monkeypatch.setattr(ui._theme, "enabled", True)
    rows = ui._thread(post, 1, 40)[0]
    assert any("\x1b[31m" in row and "-    direction TB" in row for row in rows)
    assert any("\x1b[32m" in row and "+    direction RL" in row for row in rows)
    assert all(ui._tui.display_width(row) <= 40 for row in rows)
    monkeypatch.setattr(ui._theme, "enabled", False)
    plain = "\n".join(ui._plan(post["solutions"][0], 1, 80))
    assert "\x1b" not in plain and plain.index("+    direction RL") < plain.index("Body")
    board.approve(1, 1, post["rev"])
    selected = json.loads(run_cli("check", "1").stdout)
    assert selected["solution"] == "Body"
    assert selected["architecture_diff"] == post["solutions"][0]["architecture_diff"]
    assert "direction LR" not in selected["architecture_diff"]


def test_discussion_can_precede_a_solution(journal, run_cli):
    board = Board(journal)
    post = json.loads(run_cli("create", "--title", "Review", "--reason", "Scope").stdout)
    with pytest.raises(ValueError):
        board.approve(1, 1, post["rev"])
    board.comment(1, "Refine scope", post["rev"])
    board.add(1, "final")
    board.reply(1, "Ready")
    saved = board.get(1)
    assert saved["solutions"] == ["final"]
    assert [r["rev"] for r in saved["history"] if r.get("solutions")] == [1]
    assert [r["comment"] for r in saved["history"][1:]] == ["Refine scope", "Ready"]


def test_opening_detail_and_approval_refresh_the_displayed_solutions(journal, monkeypatch):
    board = Board(journal)
    board.create("Review", "Scope", ["first", "second", "third", "fourth"])
    ui = Feed(board)
    ui._refresh()
    screens = []
    monkeypatch.setattr(ui, "_size", lambda: (100, 32))

    def frame(width, height, header, lines, offset, *args, **kwargs):
        screens.append(("\n".join(lines), kwargs.get("header_status")))
        return 24, 0, 0

    def actions():
        root = json.loads(journal.read_text())
        root["solutions"] = ["consolidated"]
        journal.write_text(json.dumps(root) + "\n")
        yield "ENTER"
        board.edit(1, 1, "corrected")
        yield "a"
        yield "a"
        yield "ESC"
        yield "q"

    monkeypatch.setattr(ui, "_frame", frame)
    monkeypatch.setattr(ui, "_readKey", actions().__next__)
    ui._browse()
    assert "consolidated" in screens[1][0] and "fourth" not in screens[1][0]
    assert "corrected" in screens[2][0] and "consolidated" not in screens[2][0]
    assert screens[3][1][0] == "01/01" and "corrected" in screens[3][0]
    assert board.get(1)["status"] == "pending"


def test_legacy_approval_keeps_original_choice(journal):
    board = Board(journal)
    post = board.create("Review", "Scope", ["original"])
    with journal.open("a", encoding="utf-8") as log:
        for rev, event in enumerate((
            dict(action="reply", comment="", solutions=["later"]),
            dict(action="approve", choice=2),
        ), 2):
            print(json.dumps(dict(event, id=post["id"], rev=rev, at="2026-01-01T00:00:00+00:00")), file=log)
    assert board.check(post["id"])["solution"] == "later"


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
        "--solution", "Cache locally", "--no-architecture", cwd=tmp_path,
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
