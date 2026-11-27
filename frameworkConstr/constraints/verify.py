"""@package constraints.verify
@brief Check of the generated automata (spec §4.4): a done event is never disabled while its task is running.

@details For a generated automaton S the local product is S composed with:
- the plant of every task that has an event in the alphabet of S;
- for every pair (i, j) of those tasks with j reachable from i in the precedence graph, an automaton
  ``done_i`` before ``start_j`` (the precedence implied by the static ``prec_*`` specifications).

The spec (§4.4) names only the plant of j. The precedences are needed for holds ``i -> j`` with ``i != j``:
without them the product contains the state "resource free, j executing", which the static precedences
exclude, and a correct hold would fail the check. The local product still over-approximates the global
system (every automaton added is implied by it), so a pass is a pass for the global system.

In every reachable state of the product where the plant of j is executing, ``done_j`` must be enabled in S
for every ``done_j`` of the alphabet of S.
"""

from __future__ import annotations

from dataclasses import dataclass

from .instance import InstanceInfo
from .translate import Automaton, Edge, task_of

EXECUTING = "E"


def _plant(task: str, cyclic: bool) -> Automaton:
    s, d = f"start_{task}", f"done_{task}"
    if cyclic:
        edges = (Edge("A", s, "E"), Edge("E", d, "A"))
        states = ("A", "E")
    else:
        edges = (Edge("I", s, "E"), Edge("E", d, "C"))
        states = ("I", "E", "C")
    return Automaton(name=f"plant_{task}", kind="PLANT", states=states, initial=states[0],
                     marked=frozenset(states), edges=edges, alphabet=frozenset((s, d)))


def _precedence(i: str, j: str) -> Automaton:
    edges = (Edge("P0", f"done_{i}", "P1"), Edge("P1", f"start_{j}", "P2"))
    return Automaton(name=f"prec_{i}_{j}", kind="SPEC", states=("P0", "P1", "P2"), initial="P0",
                     marked=frozenset(("P0", "P1", "P2")), edges=edges,
                     alphabet=frozenset(e.event for e in edges))


@dataclass
class DoneCheck:
    ok: bool
    product_states: int
    failure: str | None = None


def check_done_events(aut: Automaton, info: InstanceInfo) -> DoneCheck:
    tasks = list(dict.fromkeys(task_of(e)[1] for e in sorted(aut.alphabet)))
    plants = {t: _plant(t, info.is_cyclic(t)) for t in tasks}
    precs = [_precedence(i, j) for i in tasks for j in tasks
             if i != j and not info.is_cyclic(i) and not info.is_cyclic(j) and info.reachable(i, j)]
    auts = [aut] + list(plants.values()) + precs
    plant_index = {t: 1 + k for k, t in enumerate(plants)}
    done_events = sorted(e for e in aut.alphabet if task_of(e)[0] == "done")

    events = sorted(set().union(*(a.alphabet for a in auts)))
    sharing = {e: [i for i, a in enumerate(auts) if e in a.alphabet] for e in events}
    delta = [{(t.src, t.event): t.dst for t in a.edges} for a in auts]

    s0 = tuple(a.initial for a in auts)
    seen = {s0}
    stack = [s0]
    while stack:
        s = stack.pop()
        for e in done_events:
            j = task_of(e)[1]
            if s[plant_index[j]] == EXECUTING and (s[0], e) not in delta[0]:
                return DoneCheck(False, len(seen),
                                 f"automaton '{aut.name}', state '{s[0]}': event '{e}' is disabled "
                                 f"while task {j} is executing")
        for e in events:
            nxt = list(s)
            for i in sharing[e]:
                d = delta[i].get((s[i], e))
                if d is None:
                    break
                nxt[i] = d
            else:
                t = tuple(nxt)
                if t not in seen:
                    seen.add(t)
                    stack.append(t)
    return DoneCheck(True, len(seen))
