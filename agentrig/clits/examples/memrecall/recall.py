"""An instance-local ordered selection, with no copies of durable records."""

from __future__ import annotations


class RecallQueue:
    def __init__(self):
        self._seqs: dict[int, None] = {}

    def list(self) -> list[int]:
        return list(self._seqs)

    def evict(self, seqs) -> list[int]:
        removed = []
        for seq in seqs:
            if seq in self._seqs:
                del self._seqs[seq]
                removed.append(seq)
        return removed

    def clear(self) -> int:
        count = len(self._seqs)
        self._seqs.clear()
        return count

    def reconcile(self, costs: dict[int, int], budget: int) -> list[int]:
        removed = self.evict([seq for seq in self._seqs if seq not in costs])
        total = sum(costs[seq] for seq in self._seqs)
        for seq in self.list():
            if total <= budget:
                break
            total -= costs[seq]
            del self._seqs[seq]
            removed.append(seq)
        return removed

    def load(self, seqs: list[int], costs: dict[int, int], budget: int) -> dict:
        missing = [seq for seq in seqs if seq not in costs]
        if missing:
            raise ValueError(f"unknown or inactive memories: {missing}")
        unable = [seq for seq in seqs if costs[seq] > budget]
        if unable:
            removed = self.reconcile(costs, budget)
            return {"loaded": [], "evicted": removed, "unable": unable, "recalled": self.list()}
        for seq in seqs:
            self._seqs.pop(seq, None)
            self._seqs[seq] = None
        removed = self.reconcile(costs, budget)
        return {"loaded": [seq for seq in seqs if seq in self._seqs],
                "evicted": removed, "unable": [], "recalled": self.list()}
