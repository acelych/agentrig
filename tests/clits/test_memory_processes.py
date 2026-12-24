"""Independent clients share facts, not recall state or a Python lock."""

from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

import pytest

from agentrig import Answer, Prompt
from agentrig.clits.examples.memrecall.archive import MemoryArchive


pytestmark = pytest.mark.integration


def archive_batch(path, worker):
    archive = MemoryArchive(path)
    groups = [[Prompt(f"request {worker}/{i}"), Answer("complete")] for i in range(5)]
    return archive.archiveRounds(f"worker-{worker}", groups)


def compete_for_sources(path, worker):
    archive = MemoryArchive(path)
    sources = [{"seq": seq, "revision": 1} for seq in (1, 2)]
    try:
        return archive.merge(sources, f"summary by worker {worker}").seq
    except ValueError:
        return None


def test_independent_writers_share_sequence_and_only_one_can_merge(tmp_path):
    path = tmp_path / "shared.sqlite"
    observer = MemoryArchive(path)
    with ProcessPoolExecutor(max_workers=3, mp_context=get_context("spawn")) as pool:
        batches = list(pool.map(archive_batch, [path] * 3, range(3)))
        ids = [seq for batch in batches for seq in batch]
        assert len(ids) == len(set(ids)) == 15
        results = list(pool.map(compete_for_sources, [path] * 3, range(3)))
    winner, = [seq for seq in results if seq is not None]
    assert observer.get(winner).sources == (1, 2)
    assert set(observer.active([1, 2, winner])) == {winner}
    assert [r.seq for r in observer.search("summary", 10)] == [winner]
