"""SQLite and IPC coverage for the standalone MemoryRecall example."""

from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from agentrig import AgentContext, AgentResult, Answer, Prompt, Status
from agentrig.clits.examples import MemoryRecallTool
from agentrig.clits.examples.memrecall.archive import MemoryArchive
from agentrig.clits.examples.memrecall.record import MemoryKind, MemoryState


pytestmark = pytest.mark.integration


def rounds():
    return [
        [Prompt("investigate sandbox", id="prompt-1"), Answer("bwrap permission denied", id="answer-1")],
        [Prompt("check database", id="prompt-2"), Answer("sqlite migration complete", id="answer-2")],
        [Prompt("write release note", id="prompt-3"), Answer("release note published", id="answer-3")],
    ]


def archive_with_rounds(path: Path) -> tuple[MemoryArchive, list[int]]:
    archive = MemoryArchive(path)
    seqs = archive.archiveRounds("context-1", rounds())
    assert seqs == [1, 2, 3]
    return archive, seqs


def test_archive_rounds_persist_records_and_restart(tmp_path):
    path = tmp_path / "memories.sqlite"
    archive, seqs = archive_with_rounds(path)

    record = archive.get(seqs[0])
    assert record.seq == 1
    assert record.kind is MemoryKind.ORIGINAL
    assert record.state is MemoryState.ACTIVE
    assert record.context_id == "context-1"
    assert record.revision == 1
    assert record.text
    assert tuple(turn["id"] for turn in record.turns) == ("prompt-1", "answer-1")
    assert set(record.toJson()) == {
        "seq", "kind", "state", "created_at", "context_id", "text", "turns", "sources", "revision",
    }
    assert record.preview()["seq"] == record.seq

    with pytest.raises((AttributeError, TypeError)):
        record.seq = 99

    restarted = MemoryArchive(path)
    assert restarted.path == path
    assert restarted.get(1).toJson() == record.toJson()
    assert [item.seq for item in restarted.search("sandbox permission", 5)] == [1]
    assert set(restarted.active([1, 2, 999])) == {1, 2}


def test_archive_duplicate_rounds_are_idempotent(tmp_path):
    archive = MemoryArchive(tmp_path / "idempotent.sqlite")
    groups = rounds()[:2]
    first = archive.archiveRounds("context-1", groups)
    second = archive.archiveRounds("context-1", groups)

    assert first == [1, 2]
    assert second == first
    assert archive.browse(order="asc", limit=20)["items"]
    assert len(archive.browse(order="asc", limit=20)["items"]) == 2


def test_search_browse_and_index_visibility(tmp_path):
    archive, seqs = archive_with_rounds(tmp_path / "search.sqlite")

    assert [item.seq for item in archive.search("sqlite migration", 3)] == [2]
    assert [item.seq for item in archive.search("release", 3, kind=MemoryKind.ORIGINAL)] == [3]
    assert archive.search("missing-token", 3) == []

    first = archive.browse(order="asc", limit=2)
    second = archive.browse(order="asc", limit=2, cursor=first["next_cursor"])
    assert [item["seq"] for item in first["items"]] == [1, 2]
    assert [item["seq"] for item in second["items"]] == [3]
    assert archive.browse(context_id="context-1", state=MemoryState.ACTIVE, limit=20)["items"]


def test_merge_sources_revision_and_delete_are_transactional(tmp_path):
    archive, seqs = archive_with_rounds(tmp_path / "governance.sqlite")
    sources = [{"seq": seqs[0], "revision": archive.get(seqs[0]).revision},
               {"seq": seqs[1], "revision": archive.get(seqs[1]).revision}]

    merged = archive.merge(sources, "sandbox permissions and sqlite migration are related")
    assert merged.kind is MemoryKind.MERGED
    assert merged.state is MemoryState.ACTIVE
    assert merged.sources == (1, 2)
    assert archive.get(1).state is MemoryState.SUPERSEDED
    assert archive.get(2).state is MemoryState.SUPERSEDED
    assert archive.search("sandbox permissions", 5)[0].seq == merged.seq

    direct = archive.getSources(merged.seq)
    assert [item["seq"] for item in direct["items"]] == [1, 2]
    reverse = archive.getSources(1, direction="derived")
    assert [item["seq"] for item in reverse["items"]] == [merged.seq]

    with pytest.raises(ValueError):
        archive.merge(sources, "stale source must be rejected")

    deleted = archive.delete(merged.seq, merged.revision)
    assert deleted["seq"] == merged.seq
    assert deleted["state"] == MemoryState.DELETED.value
    assert archive.search("sandbox permissions", 5) == []
    with pytest.raises(ValueError):
        archive.delete(merged.seq, merged.revision)


def test_migrate_jsonl_to_sqlite_and_protect_bad_input(tmp_path):
    source = tmp_path / "legacy.jsonl"
    turns = [Prompt("legacy prompt", id="legacy-p"), Answer("legacy answer", id="legacy-a")]
    source.write_text(json.dumps({
        "seq": 7,
        "archived_at": "2026-12-22T01:30:00Z",
        "context_id": "legacy-context",
        "turns": [turn.toJson() for turn in turns],
        "text": "legacy answer",
    }) + "\n", encoding="utf-8")
    destination = tmp_path / "migrated.sqlite"

    assert MemoryArchive.migrate(source, destination) == destination
    migrated = MemoryArchive(destination)
    record = migrated.get(7)
    assert record.kind is MemoryKind.ORIGINAL
    assert record.context_id == "legacy-context"
    assert record.text == "legacy answer"
    assert migrated.search("legacy", 1)[0].seq == 7

    bad = tmp_path / "bad.jsonl"
    bad.write_text("{broken json}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        MemoryArchive.migrate(bad, tmp_path / "bad.sqlite")


def _endpoint(tmp_path, socket_dir):
    resources = files("agentrig.clits")
    env = {
        **os.environ,
        "AGENTRIG_TOOL_PYTHON": sys.executable,
        "AGENTRIG_TOOL_CLIENT": str(resources / "client.py"),
        "AGENTRIG_TOOL_SOCKET_DIR": str(socket_dir),
    }

    def invoke(*args):
        return subprocess.run(
            [str(resources / "AGENTRIG_TOOL"), *args],
            text=True,
            capture_output=True,
            cwd=tmp_path,
            env=env,
            timeout=10,
        )

    return invoke


def test_governance_is_rejected_over_ipc_when_disabled(cli_cfg, tmp_path, short_socket_dir):
    path = tmp_path / "ipc.sqlite"
    archive, seqs = archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path, allow_governance=False)
    socket_path = short_socket_dir / "memrecall.sock"
    tool.start(socket_path)
    try:
        payload = {"action": "merge", "sources": [
            {"seq": seqs[0], "revision": archive.get(seqs[0]).revision},
            {"seq": seqs[1], "revision": archive.get(seqs[1]).revision},
        ], "text": "governance must be enabled"}
        response = _endpoint(tmp_path, short_socket_dir)("memrecall", json.dumps(payload))
        assert response.returncode != 0
    finally:
        tool.stop()


def test_governance_ipc_commit_survives_tool_restart(cli_cfg, tmp_path, short_socket_dir):
    path = tmp_path / "restart.sqlite"
    archive, seqs = archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path, allow_governance=True)
    socket_path = short_socket_dir / "memrecall.sock"
    tool.start(socket_path)
    try:
        payload = {"action": "merge", "sources": [
            {"seq": seqs[0], "revision": archive.get(seqs[0]).revision},
            {"seq": seqs[1], "revision": archive.get(seqs[1]).revision},
        ], "text": "governance survives restart"}
        response = _endpoint(tmp_path, short_socket_dir)("memrecall", json.dumps(payload))
        assert response.returncode == 0, response.stderr
    finally:
        tool.stop()

    fresh_tool = MemoryRecallTool(cli_cfg, path, allow_governance=True)
    assert fresh_tool.listRecalled() == []
    restarted = MemoryArchive(path)
    matches = restarted.search("survives restart", 3)
    assert len(matches) == 1
    assert matches[0].kind is MemoryKind.MERGED


def test_read_only_queries_and_instance_local_attention(cli_cfg, tmp_path):
    path = tmp_path / "shared.db"
    archive_with_rounds(path)
    a = MemoryRecallTool(cli_cfg, path)
    b = MemoryRecallTool(cli_cfg, path)
    a.recall([1, 2])
    for command in (dict(action="browse"), dict(action="search", query="sqlite"), dict(action="get", seq=3)):
        assert a.hookReply(command)
        assert a.listRecalled() == [1, 2]
    a.hookReply(dict(action="get", seq=1, load=True))
    assert a.listRecalled() == [2, 1]
    assert b.listRecalled() == []
    assert a.evict([2]) == [2]
    assert a.evict([2]) == []
    assert a.clearRecall() == 1
    assert b.hookReply(dict(action="search", query="sqlite", load=True))["loaded"] == [2]
    assert a.listRecalled() == []


def test_multi_level_merge_invalidation_and_tombstones(cli_cfg, tmp_path):
    path = tmp_path / "graph.db"
    archive, _ = archive_with_rounds(path)
    actor = MemoryRecallTool(cli_cfg, path, allow_governance=True)
    reader = MemoryRecallTool(cli_cfg, path)
    actor.recall([1, 2, 3])
    reader.recall([1, 3])

    def combine(left, right):
        sources = [{"seq": seq, "revision": 1} for seq in (left, right)]
        return actor.hookReply(dict(action="merge", sources=sources, text="summary", load=True))["record"]["seq"]

    first = combine(1, 2)
    assert actor.listRecalled() == [3, first]
    assert reader.listRecalled() == [3]
    second = combine(first, 3)
    assert actor.listRecalled() == [second]
    assert reader.listRecalled() == []
    assert archive.get(second).sources == (first, 3)
    assert archive.get(first).sources == (1, 2)
    actor.hookReply(dict(action="delete", seq=1, revision=2))
    tombstone = reader.hookReply(dict(action="sources", seq=first))["items"][0]
    assert tombstone["state"] == "DELETED" and "text" not in tombstone
    assert archive.archiveRounds("context-1", rounds()) == [1, 2, 3]
    assert set(archive.active([1, 2, 3, first, second])) == {second}
    actor.hookReply(dict(action="delete", seq=second, revision=1))
    assert not actor.listRecalled() and not archive.browse()["items"]


def test_projection_rebuilt_between_overflow_attempts(cli_cfg, tmp_path):
    path = tmp_path / "resume.db"
    archive, _ = archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path)
    tool.recall([1])
    ctx = AgentContext(turns=[Prompt("old"), Answer("old"), Prompt("pending")])
    ctx.persist.instructions.append("caller")
    calls = []

    def invoke():
        calls.append(list(ctx.persist.instructions))
        if len(calls) == 1:
            archive.delete(1, 1)
            return Status.FAILED_CONTEXT_OVERFLOW
        return Status.SUCCEEDED

    assert tool.hookOutRun(ctx, AgentResult(), invoke) == Status.SUCCEEDED
    assert "sandbox" in calls[0][-1]
    assert calls[1] == ctx.persist.instructions == ["caller"]


def test_archive_failure_preserves_all_turns_and_removes_projection(cli_cfg, tmp_path, monkeypatch):
    path = tmp_path / "failed.db"
    archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path)
    tool.recall([2])
    turns = [Prompt("prior"), Answer("prior"), Prompt("pending")]
    ctx = AgentContext(turns=turns)

    def fail(*args):
        raise ValueError("simulated write failure")

    monkeypatch.setattr(MemoryArchive, "archiveRounds", fail)
    with pytest.raises(ValueError, match="simulated"):
        tool.hookOutRun(ctx, AgentResult(), lambda: Status.FAILED_CONTEXT_OVERFLOW)
    assert ctx.turns == turns
    assert not ctx.persist.instructions


def test_protocol_rejects_ungrounded_or_ambiguous_operations(cli_cfg, tmp_path):
    path = tmp_path / "guard.db"
    archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path, allow_governance=True)
    for request in [
        dict(action="remember", text="invented"), dict(action="reweight", seq=1),
        dict(action="merge", sources=[dict(seq=1, revision=1)], text="unverified"),
        dict(action="delete", seq=1, revision=1, load=True),
        dict(action="browse", query="unrelated"), dict(query="legacy", load=False),
        dict(action="recall", seqs=[1, 1]), dict(action="recall", seqs=[2, 9999]),
    ]:
        with pytest.raises(ValueError):
            tool.hookReply(request)
    assert not tool.listRecalled()


def test_fifo_budget_refresh_and_atomic_oversize_rejection(cli_cfg, tmp_path):
    path = tmp_path / "fifo.sqlite"
    archive = MemoryArchive(path)
    archive.archiveRounds("budget", [[Answer("x" * size)] for size in (350, 350, 350, 1500)])
    tool = MemoryRecallTool(cli_cfg, path, recall_ratio=0.00028)
    assert tool.recall([1, 2])["recalled"] == [1, 2]
    assert tool.recall([1])["recalled"] == [2, 1]
    assert tool.recall([3])["evicted"] == [2]
    assert tool.recall([2, 4])["unable"] == [4]
    assert tool.listRecalled() == [1, 3]
    archive.delete(1, 1)
    assert tool.recall([4])["recalled"] == [3]


def test_get_slices_and_discovery_respect_authority(cli_cfg, tmp_path):
    path = tmp_path / "details.sqlite"
    archive, _ = archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path)
    discovery = tool.hookQuery()
    assert all(item["result"] for item in discovery["actions"].values())
    assert discovery["defaults"]["load"] is False
    assert "merge" not in discovery["actions"]
    assert "sources" not in tool.schema()["properties"]
    result = tool.hookReply(dict(action="get", seq=1, field="turns", offset=0, length=12))
    assert len(result["turns"]) == result["next_offset"] == 12
    assert not result["complete"] and "turns" not in result["record"]
    archive.delete(1, 1)
    assert tool.hookReply(dict(action="get", seq=1))["record"]["state"] == "DELETED"
    with pytest.raises(ValueError):
        tool.hookReply(dict(action="get", seq=1, load=True))


def test_old_paths_and_symlinks_rejected_without_side_effects(cli_cfg, tmp_path):
    old = tmp_path / "old.jsonl"
    with pytest.raises(ValueError, match="migrate"):
        MemoryRecallTool(cli_cfg, old)
    assert not old.exists()
    link = tmp_path / "link.db"
    link.symlink_to(tmp_path / "absent.sqlite")
    with pytest.raises(ValueError):
        MemoryRecallTool(cli_cfg, link)
    directory = tmp_path / "memories"
    assert MemoryRecallTool(cli_cfg, directory).path != MemoryRecallTool(cli_cfg, directory).path


def test_configuration_rejects_invalid_budget_before_allocating_database(cli_cfg, tmp_path):
    path = tmp_path / "ratio.db"
    for bad in ({"working_ratio": True}, {"working_ratio": 0.6, "recall_ratio": 0.5},
                {"recall_ratio": float("nan")}, {"allow_governance": 1}):
        with pytest.raises(ValueError):
            MemoryRecallTool(cli_cfg, path, **bad)
        assert not path.exists()
    tool = MemoryRecallTool(cli_cfg, path, working_ratio=0.4, recall_ratio=0.6)
    assert (tool.working_ratio, tool.recall_ratio) == (0.4, 0.6)


def test_legacy_retrieval_and_caller_instruction_survive_exception(cli_cfg, tmp_path):
    path = tmp_path / "instructions.db"
    archive_with_rounds(path)
    tool = MemoryRecallTool(cli_cfg, path)
    reply = tool.hookReply({"query": "数据库 sqlite"})
    assert reply["count"] == 1 and tool.listRecalled() == [2]
    context = AgentContext()
    captured = []

    def interrupt():
        captured.extend(context.persist.instructions)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tool.hookOutRun(context, AgentResult(), interrupt)
    assert context.persist.instructions == []
    original = captured[0]
    context.persist.instructions.append(original)
    with pytest.raises(KeyboardInterrupt):
        tool.hookOutRun(context, AgentResult(), interrupt)
    assert context.persist.instructions == [original]
    assert context.persist.instructions[0] is original
