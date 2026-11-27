"""@package sct_milp.model_types
@brief Data classes shared by all modules (SPEC §2).
"""

from __future__ import annotations

from dataclasses import dataclass, field


def best_incumbent(incumbents: list[list[float]], tol: float = 1e-4) -> list[float]:
    """The first of the incumbents [runtime s, Work, objective] with the best (smallest) objective: the moment the final
    solution was found. The solver reports the same solution again later, also at the end of the run."""
    best = min(i[2] for i in incumbents)
    return next(i for i in incumbents if i[2] <= best + tol)


@dataclass(frozen=True)
class Edge:
    """A transition (src, event, dst) of one automaton."""
    src: str
    event: str
    dst: str

    def __str__(self) -> str:
        return f"<{self.src}, {self.event}, {self.dst}>"


@dataclass
class Automaton:
    """A deterministic finite automaton A^m = (Q^m, Sigma^m, E^m, q0^m, Q_M^m)."""
    name: str
    kind: str                  # "PLANT" | "SPEC" | "SUPERVISOR"
    states: frozenset[str]
    initial: str
    marked: frozenset[str]
    edges: tuple[Edge, ...]
    alphabet: frozenset[str]   # events on edges + blocked events (SPEC §3)
    # Edges that come from an XML <Edge> with several labels -> all the events of that XML edge.
    # Supremica exports one guard per XML edge, so guard rows on these edges are ambiguous.
    multi_label: dict[Edge, frozenset[str]] = field(default_factory=dict)


@dataclass
class Task:
    """A task j with events start_j / done_j and duration D_j."""
    id: str
    start: str
    done: str
    duration: float
    plant: str
    repetitive: bool
    R: int
    simple_form: bool


@dataclass(frozen=True)
class Literal:
    """(m, q, +): automaton m is in state q.  (m, q, -): automaton m is not in state q."""
    automaton: str
    state: str
    positive: bool


@dataclass(frozen=True)
class ForbiddenConjunction:
    """One disjunct Lambda_c of the negated guard of edge e_c of automaton m_c.

    An empty ``literals`` tuple means guard FALSE: the edge is always forbidden (16).
    """
    automaton: str
    edge: Edge
    literals: tuple[Literal, ...]


@dataclass
class System:
    """The collection M of automata plus the derived task data and parameters L, H."""
    automata: dict[str, Automaton]
    tasks: dict[str, Task]
    events: frozenset[str]
    L: int
    H: float


@dataclass
class Solution:
    """Solver output. ``steps`` holds only the occupied steps, in step order."""
    status: str
    makespan: float | None
    steps: list[tuple[int, str, float]]
    stats: dict = field(default_factory=dict)
