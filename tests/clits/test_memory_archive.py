"""Targeted SQLite archive behavior for the memrecall example."""

from pathlib import Path

import pytest

from agentrig import Answer
from agentrig.clits.examples.memrecall.archive import MemoryArchive


pytestmark = pytest.mark.integration


def _round(text: str, ident: str) -> list[Answer]:
    return [Answer(text, id=ident)]


def test_archive_search_browse_and_dedupe(tmp_path: Path):
    archive = MemoryArchive(tmp_path / "memory.db")
    groups = [_round("SQLite locking", "turn-1"), _round("other detail", "turn-2")]

    first = archive.archiveRounds("ctx", groups)
    assert archive.archiveRounds("ctx", groups) == first
    assert [record.seq for record in archive.search("locking", 3)] == [first[0]]
    page = archive.browse(limit=1, order="asc")
    assert [item["seq"] for item in page["items"]] == [first[0]]
    assert page["next_cursor"]
    assert [item["seq"] for item in archive.browse(limit=1, order="asc", cursor=page["next_cursor"])["items"]] == [first[1]]


def test_merge_revision_and_delete_are_transactional(tmp_path: Path):
    archive = MemoryArchive(tmp_path / "memory.db")
    ids = archive.archiveRounds("ctx", [_round("one", "1"), _round("two", "2")])

    merged = archive.merge([{"seq": ids[0], "revision": 1}, {"seq": ids[1], "revision": 1}], "combined")
    assert merged.sources == tuple(ids)
    assert archive.active(ids) == {}
    assert archive.getSources(merged.seq)["items"][0]["seq"] == ids[0]
    with pytest.raises(ValueError):
        archive.merge([{"seq": ids[0], "revision": 1}, {"seq": ids[1], "revision": 1}], "stale")

    deleted = archive.delete(merged.seq, 1)
    assert deleted["state"] == "DELETED"
    assert "text" not in archive.browse(state="DELETED")["items"][0]


def test_migrate_jsonl_preserves_sequences_and_rejects_existing_target(tmp_path: Path):
    source = tmp_path / "old.jsonl"
    source.write_text('{"seq": 7, "archived_at": "2026-01-01T00:00:00Z", "context_id": "ctx", "turns": [{"type": "answer", "id": "a", "content": "legacy"}], "text": "legacy"}\n', encoding="utf-8")
    destination = tmp_path / "new.db"
    assert MemoryArchive.migrate(source, destination) == destination
    archive = MemoryArchive(destination)
    assert archive.get(7).seq == 7
    with pytest.raises(ValueError):
        MemoryArchive.migrate(source, destination)


def test_failed_second_source_rolls_back_first_and_its_index(tmp_path):
    archive = MemoryArchive(tmp_path / "rollback.sqlite")
    one, two = archive.archiveRounds("ctx", [_round("first", "a"), _round("second", "b")])
    with pytest.raises(ValueError, match="conflict"):
        archive.merge([{"seq": one, "revision": 1}, {"seq": two, "revision": 2}], "invalid")
    assert archive.get(one).revision == 1
    assert [row.seq for row in archive.search("first", 1)] == [one]
    assert archive.getSources(one, "derived")["items"] == []


def test_identity_is_distinct_from_content_and_deleted_turns_stay_deleted(tmp_path):
    archive = MemoryArchive(tmp_path / "identity.db")
    group = _round("earlier", "stable")
    seq, = archive.archiveRounds("ctx", [group])
    with pytest.raises(ValueError, match="conflict"):
        archive.archiveRounds("ctx", [_round("edited", "stable")])
    archive.delete(seq, 1)
    assert archive.archiveRounds("ctx", [group]) == [seq]
    assert not archive.active([seq])
    assert "text" not in archive.get(seq).toJson()
    assert archive.archiveRounds("other", [group]) != [seq]


def test_cursor_fixes_first_page_ceiling_and_filters(tmp_path):
    archive = MemoryArchive(tmp_path / "pages.db")
    archive.archiveRounds("ctx", [_round("one", "a"), _round("two", "b")])
    token = archive.browse(limit=1, order="asc")["next_cursor"]
    archive.archiveRounds("ctx", [_round("three", "c")])
    assert [i["seq"] for i in archive.browse(order="asc", cursor=token)["items"]] == [2]
    with pytest.raises(ValueError):
        archive.browse(order="asc", since="2020-01-01T00:00:00Z", cursor=token)


def test_rejects_foreign_database_without_mutating_it(tmp_path):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated (value)")
    original = path.read_bytes()
    with pytest.raises(ValueError):
        MemoryArchive(path)
    assert path.read_bytes() == original


def test_migration_keeps_missing_attachment_refs_and_rejects_duplicate_keys(tmp_path):
    import json

    missing = str(tmp_path / "gone.pdf")
    old = tmp_path / "old.jsonl"
    target = tmp_path / "new.sqlite"
    item = {"seq": 42, "context_id": "session", "archived_at": "2025-01-02T03:04:05Z",
            "text": "external attachment", "turns": [
                {"id": "p", "type": "prompt", "content": [{"type": "file", "path": missing}]}
            ]}
    old.write_text(json.dumps(item) + '\n{"seq":1,"seq":2}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        MemoryArchive.migrate(old, target)
    assert not target.exists()
    old.write_text(json.dumps(item), encoding="utf-8")
    MemoryArchive.migrate(old, target)
    archive = MemoryArchive(target)
    assert archive.get(42).toJson()["turns"] == item["turns"]
    assert archive.archiveRounds("new", [[Answer("later")]]) == [43]


@pytest.mark.parametrize("committed", [False, True])
def test_commit_error_distinguishes_rollback_from_lost_ack(tmp_path, monkeypatch, committed):
    import sqlite3

    archive = MemoryArchive(tmp_path / "uncertain.db")
    seq, = archive.archiveRounds("session", [_round("sample", "a")])
    connect = sqlite3.connect

    class LostCommit(sqlite3.Connection):
        def commit(self):
            if committed:
                super().commit()
            raise sqlite3.OperationalError("lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=LostCommit, **kw))
        with pytest.raises(ValueError, match="outcome unknown" if committed else "rolled back"):
            archive.delete(seq, 1)
    assert bool(archive.active([seq])) is not committed


def test_stale_index_row_cannot_hide_an_active_match(tmp_path):
    import sqlite3
    from contextlib import closing

    archive = MemoryArchive(tmp_path / "stale.db")
    one, two = archive.archiveRounds("ctx", [_round("needle", "a"), _round("needle", "b")])
    archive.delete(one, 1)
    with closing(sqlite3.connect(archive.path)) as db, db:
        db.execute("INSERT INTO memory_fts(rowid,terms) VALUES(?,?)", (one, "needle"))
    assert [item.seq for item in archive.search("needle", 1)] == [two]
