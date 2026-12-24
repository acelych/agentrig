"""Index behavior through the owning archive, and immutable snapshots."""

import pytest

from agentrig import Answer
from agentrig.clits.examples.memrecall.archive import MemoryArchive
from agentrig.clits.examples.memrecall.record import MemoryKind, MemoryRecord, MemoryState


@pytest.mark.integration
def test_token_boundaries_and_active_set(tmp_path):
    archive = MemoryArchive(tmp_path / "index.db")
    archive.archiveRounds("session", [[Answer(text)] for text in
                                     ("build_one", "build_two", "记忆治理", "!!")])
    assert [r.seq for r in archive.search("BUILD_ONE", 10)] == [1]
    assert not archive.search("build", 10)
    assert not archive.search('!!"', 10)
    assert archive.search("治理", 1)[0].seq == 3
    merged = archive.merge([{"seq": 1, "revision": 1}, {"seq": 2, "revision": 1}], "构建")
    assert not archive.search("build_one", 10)
    assert archive.search("构建", 1, "MERGED") == [merged]
    assert not archive.search("构建", 1, "ORIGINAL")
    archive.delete(3, 1)
    assert not archive.search("治理", 10)


@pytest.mark.unit
class TestMemoryRecord:
    def test_record_is_immutable_and_exports_editable_json(self):
        record = MemoryRecord(
            1,
            MemoryKind.ORIGINAL,
            MemoryState.ACTIVE,
            "2026-12-25T00:00:00Z",
            "context",
            "answer",
            [{"type": "answer", "content": ["answer"]}],
            [],
            1,
        )
        exported = record.toJson()
        exported["turns"][0]["content"].append("changed")
        assert record.turns[0]["content"] == ("answer",)
        assert record.preview()["seq"] == 1
        assert MemoryRecord.textValue(exported["turns"]).startswith("[answer]")
