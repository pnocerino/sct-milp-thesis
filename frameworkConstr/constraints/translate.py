"""@package constraints.translate
@brief Translation of rules and resources into SPEC automata (spec §5).

@details The automaton structure has the fields of ``sct_milp.model_types.Automaton`` (name, kind, states,
initial, marked, edges, alphabet); ``states`` is a tuple, in generation order, to lay out the nodes.
Every edge carries one event, every state is marked, only reachable states are kept, no minimisation.

Rules (§5.1). For every task X in the condition the automaton tracks:
- only ``started(X)``: N (not started, initial) / Y, event ``start_X``;
- only ``done(X)``: N (not done, initial) / Y, event ``done_X``;
- otherwise (``executing(X)`` or several atoms on X): I / E / C (single task) or A / E (cyclic), events
  ``start_X`` and ``done_X``.
Every tracked event is enabled in every state (status change or self-loop). A guarded event is kept only in
the states where the condition holds: as a self-loop, or as the tracking edge when it is a tracked event.
A list of guarded events gives one automaton with all of them; it is the same as one automaton per event,
because the copies would track the same statuses.
State names: the status code when one task is tracked (e.g. N, Y), ``T<X><code>`` joined by ``_`` otherwise,
``S0`` when no task is tracked.

Resources (§5.2, §5.3). Without recalibration: Free, H_<i>. With recalibration, a chain unrolled for
``n`` cycles: F_<k>, H_<i>_<k>, D_<k>, C_<k> for k = 0..n-1, and F_<n>.
"""

from __future__ import annotations

from dataclasses import dataclass

from .instance import InstanceInfo
from .language import EVENT_RE, And, Atom, Condition, Const, Not, Or, Resource, Rule, atoms


@dataclass(frozen=True)
class Edge:
    src: str
    event: str
    dst: str

    def __str__(self) -> str:
        return f"<{self.src}, {self.event}, {self.dst}>"


@dataclass
class Automaton:
    name: str
    kind: str
    states: tuple[str, ...]
    initial: str
    marked: frozenset[str]
    edges: tuple[Edge, ...]
    alphabet: frozenset[str]


def task_of(event: str) -> tuple[str, str]:
    kind, task = EVENT_RE.match(event).groups()
    return kind, task


# --------------------------------------------------------------------------- rules (§5.1)

@dataclass(frozen=True)
class _Tracker:
    """Status tracked for one task."""
    task: str
    mode: str                      # "started" | "done" | "full"
    cyclic: bool

    @property
    def initial(self) -> str:
        return "A" if self.mode == "full" and self.cyclic else ("I" if self.mode == "full" else "N")

    @property
    def events(self) -> tuple[str, ...]:
        if self.mode == "started":
            return (f"start_{self.task}",)
        if self.mode == "done":
            return (f"done_{self.task}",)
        return (f"start_{self.task}", f"done_{self.task}")

    def step(self, status: str, event: str) -> str:
        """Status after ``event`` (unchanged where the event does not apply: self-loop)."""
        kind, _ = task_of(event)
        if self.mode in ("started", "done"):
            return "Y"
        if kind == "start":
            return "E" if status in ("I", "A") else status
        if status == "E":
            return "A" if self.cyclic else "C"
        return status

    def holds(self, status: str, kind: str) -> bool:
        if kind == "started":
            return status == "Y" if self.mode == "started" else status in ("E", "C")
        if kind == "done":
            return status == "Y" if self.mode == "done" else status == "C"
        return status == "E"


def _evaluate(node: Condition, status: dict[str, str], trackers: dict[str, _Tracker]) -> bool:
    if isinstance(node, Atom):
        return trackers[node.task].holds(status[node.task], node.kind)
    if isinstance(node, Const):
        return node.value
    if isinstance(node, Not):
        return not _evaluate(node.arg, status, trackers)
    if isinstance(node, And):
        return all(_evaluate(a, status, trackers) for a in node.args)
    return any(_evaluate(a, status, trackers) for a in node.args)


def translate_rule(rule: Rule, info: InstanceInfo) -> Automaton:
    kinds: dict[str, set[str]] = {}
    for atom in atoms(rule.condition):
        kinds.setdefault(atom.task, set()).add(atom.kind)
    trackers: dict[str, _Tracker] = {}
    for task, ks in kinds.items():
        mode = next(iter(ks)) if len(ks) == 1 and ks != {"executing"} else "full"
        trackers[task] = _Tracker(task, mode, info.is_cyclic(task))
    order = list(trackers)

    tracked_event = {e: t for t in trackers.values() for e in t.events}
    guarded = set(rule.events)
    events = list(tracked_event) + [e for e in rule.events if e not in tracked_event]

    def name(state: tuple[str, ...]) -> str:
        if not state:
            return "S0"
        if len(state) == 1:
            return state[0]
        return "_".join(f"T{task}{code}" for task, code in zip(order, state))

    initial = tuple(trackers[t].initial for t in order)
    index = {initial: 0}
    states = [initial]
    edges: list[Edge] = []
    k = 0
    while k < len(states):
        s = states[k]
        status = dict(zip(order, s))
        allowed = _evaluate(rule.condition, status, trackers)
        for e in events:
            if e in guarded and not allowed:
                continue
            t = tracked_event.get(e)
            nxt = s if t is None else tuple(
                t.step(code, e) if task == t.task else code for task, code in zip(order, s))
            if nxt not in index:
                index[nxt] = len(states)
                states.append(nxt)
            edges.append(Edge(name(s), e, name(nxt)))
        k += 1

    names = tuple(name(s) for s in states)
    return Automaton(name=rule.name, kind="SPEC", states=names, initial=names[0], marked=frozenset(names),
                     edges=tuple(edges), alphabet=frozenset(events))


# --------------------------------------------------------------------------- resources (§5.2, §5.3)

def translate_resource(resource: Resource) -> Automaton:
    holds = resource.holds
    states: list[str] = []
    edges: list[Edge] = []
    if resource.recalibrate is None:
        states = ["Free"] + [f"H_{h.take}" for h in holds]
        for h in holds:
            edges.append(Edge("Free", f"start_{h.take}", f"H_{h.take}"))
        for h in holds:
            edges.append(Edge(f"H_{h.take}", f"done_{h.release}", "Free"))
    else:
        c = resource.recalibrate
        for k in range(resource.cycles):
            states += [f"F_{k}"] + [f"H_{h.take}_{k}" for h in holds] + [f"D_{k}", f"C_{k}"]
            for h in holds:
                edges.append(Edge(f"F_{k}", f"start_{h.take}", f"H_{h.take}_{k}"))
            for h in holds:
                edges.append(Edge(f"H_{h.take}_{k}", f"done_{h.release}", f"D_{k}"))
            edges.append(Edge(f"D_{k}", f"start_{c}", f"C_{k}"))
            edges.append(Edge(f"C_{k}", f"done_{c}", f"F_{k + 1}"))
        states.append(f"F_{resource.cycles}")
    return Automaton(name=resource.name, kind="SPEC", states=tuple(states), initial=states[0],
                     marked=frozenset(states), edges=tuple(edges),
                     alphabet=frozenset(e.event for e in edges))


def translate(constraint: Rule | Resource, info: InstanceInfo) -> Automaton:
    if isinstance(constraint, Rule):
        return translate_rule(constraint, info)
    return translate_resource(constraint)
