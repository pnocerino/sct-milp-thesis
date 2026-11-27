"""@package campaign.graph
@brief Precedence graph of an instance JSON: reachability, critical path, heads and tails.

@details Only single-execution tasks are part of the graph (cyclic tasks have no static precedences, as in the
``.wmod`` generator). ``head[j]`` is the earliest start of j (longest path from a source, durations of the
predecessors), ``tail[j]`` the longest path from the start of j to the end, D_j included; so
``head[j] + tail[j] <= CP``, with equality on the critical path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property

from . import paths  # noqa: F401  (import path of the constraint framework)
from constraints import normalise_task_type  # noqa: E402


def task_key(task: str) -> tuple:
    return (0, int(task), task) if task.isdigit() else (1, 0, task)


@dataclass
class PrecedenceGraph:
    durations: dict[str, float]                 # single tasks only
    successors: dict[str, set[str]]
    predecessors: dict[str, set[str]] = field(default_factory=dict)

    @classmethod
    def from_json_data(cls, data: dict) -> "PrecedenceGraph":
        types = {str(t): normalise_task_type(str(t), v) for t, v in data.get("task_type", {}).items()}
        single = [str(t) for t in data["tau"] if types.get(str(t), "single") == "single"]
        durations = {t: float(data["tau"][t]) for t in single}
        succ: dict[str, set[str]] = {t: set() for t in single}
        pred: dict[str, set[str]] = {t: set() for t in single}
        for j, preds in data["predecessors"].items():
            j = str(j)
            for i in map(str, preds):
                if i in succ and j in succ:
                    succ[i].add(j)
                    pred[j].add(i)
        return cls(durations=durations, successors=succ, predecessors=pred)

    @property
    def tasks(self) -> list[str]:
        return sorted(self.durations, key=task_key)

    @cached_property
    def _descendants(self) -> dict[str, frozenset[str]]:
        out: dict[str, frozenset[str]] = {}
        for t in reversed(self.topological_order):
            acc: set[str] = set()
            for s in self.successors[t]:
                acc.add(s)
                acc |= out[s]
            out[t] = frozenset(acc)
        return out

    def reachable(self, i: str, j: str) -> bool:
        """Non-empty path i -> ... -> j."""
        return j in self._descendants[i]

    def independent(self, i: str, j: str) -> bool:
        return i != j and not self.reachable(i, j) and not self.reachable(j, i)

    @cached_property
    def topological_order(self) -> list[str]:
        indeg = {t: len(self.predecessors[t]) for t in self.durations}
        ready = sorted((t for t, d in indeg.items() if d == 0), key=task_key)
        order: list[str] = []
        while ready:
            t = ready.pop(0)
            order.append(t)
            for s in sorted(self.successors[t], key=task_key):
                indeg[s] -= 1
                if indeg[s] == 0:
                    ready.append(s)
        if len(order) != len(self.durations):
            raise ValueError("the precedence graph has a cycle")
        return order

    @cached_property
    def head(self) -> dict[str, float]:
        h: dict[str, float] = {}
        for t in self.topological_order:
            h[t] = max((h[p] + self.durations[p] for p in self.predecessors[t]), default=0.0)
        return h

    @cached_property
    def tail(self) -> dict[str, float]:
        q: dict[str, float] = {}
        for t in reversed(self.topological_order):
            q[t] = self.durations[t] + max((q[s] for s in self.successors[t]), default=0.0)
        return q

    @cached_property
    def critical_path(self) -> float:
        return max((self.head[t] + self.tail[t] for t in self.durations), default=0.0)

    def slack(self, t: str) -> float:
        return self.critical_path - self.head[t] - self.tail[t]

    def bound_after(self, first: str, second: str, gap: float = 0.0) -> float:
        """Longest path when ``second`` cannot start before ``first`` is done (plus ``gap``)."""
        return self.head[first] + self.durations[first] + gap + self.tail[second]

    def bound_start_after(self, first: str, second: str) -> float:
        """Longest path when ``second`` cannot start before ``first`` has started."""
        return max(self.head[first], self.head[second]) + self.tail[second]
