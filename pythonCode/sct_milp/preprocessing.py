"""@package sct_milp.preprocessing
@brief Tasks, repetition bounds R_j, parameters L and H (SPEC §5, report §7.1).
"""

from __future__ import annotations

import json
import math
import re

import networkx as nx

from .model_types import Automaton, System, Task

EVENT_RE = re.compile(r"^(start|done)_(.+)$")


BENCHMARK_KEYS = {"tau", "predecessors", "task_type"}


def load_durations(path: str) -> dict[str, float]:
    """
    @brief Read the task durations from JSON.
    @details Two formats are accepted:
    - flat: ``{"<id>": duration, ...}``;
    - benchmark generator: ``{"tau": {"<id>": duration, ...}, "predecessors": {...}, "task_type": {...}}``;
      only ``tau`` is used (precedences and task types are already encoded in the automata).
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"'{path}': expected a JSON object {{task id: duration}}")
    if "tau" in data:
        if not set(data) <= BENCHMARK_KEYS or not isinstance(data["tau"], dict):
            raise ValueError(f"'{path}': benchmark format expects the keys {sorted(BENCHMARK_KEYS)} "
                             f"with 'tau' an object {{task id: duration}}, found keys {sorted(data)}")
        data = data["tau"]
    durations: dict[str, float] = {}
    for key, value in data.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"'{path}': duration of task '{key}' is not a number: {value!r}")
        durations[str(key)] = float(value)
    return durations


def trim(aut: Automaton) -> tuple[set[str], list]:
    """Return the trim states (reachable and co-reachable) and the edges between them."""
    succ: dict[str, set[str]] = {q: set() for q in aut.states}
    pred: dict[str, set[str]] = {q: set() for q in aut.states}
    for e in aut.edges:
        succ[e.src].add(e.dst)
        pred[e.dst].add(e.src)

    def search(start: set[str], nbrs: dict[str, set[str]]) -> set[str]:
        seen, stack = set(start), list(start)
        while stack:
            for v in nbrs[stack.pop()]:
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        return seen

    states = search({aut.initial}, succ) & search(set(aut.marked), pred)
    edges = [e for e in aut.edges if e.src in states and e.dst in states]
    return states, edges


def repetition_bound(aut: Automaton, event: str) -> float:
    """
    @brief beta^m_j of Proposition 3: maximum number of ``event`` edges on a path of trim(A^m) from q0.
    @return ``math.inf`` if an ``event`` edge lies inside a strongly connected component of the trim part.
            0 if the initial state is not in the trim part (no marked state is reachable).
    """
    states, edges = trim(aut)
    if aut.initial not in states:
        return 0
    graph = nx.MultiDiGraph()
    graph.add_nodes_from(states)
    for e in edges:
        graph.add_edge(e.src, e.dst, event=e.event)

    comp_of: dict[str, int] = {}
    for idx, comp in enumerate(nx.strongly_connected_components(graph)):
        for q in comp:
            comp_of[q] = idx
    if any(e.event == event and comp_of[e.src] == comp_of[e.dst] for e in edges):
        return math.inf

    dag = nx.DiGraph()
    dag.add_nodes_from(set(comp_of.values()))
    for e in edges:
        a, b = comp_of[e.src], comp_of[e.dst]
        if a != b:
            w = 1 if e.event == event else 0
            if not dag.has_edge(a, b) or dag[a][b]["w"] < w:
                dag.add_edge(a, b, w=w)

    best: dict[int, float] = {comp_of[aut.initial]: 0}
    for c in nx.topological_sort(dag):
        if c not in best:
            continue
        for _, d, data in dag.out_edges(c, data=True):
            best[d] = max(best.get(d, -math.inf), best[c] + data["w"])
    return max(best.values())


def _has_cycle(aut: Automaton) -> bool:
    states, edges = trim(aut)
    graph = nx.DiGraph()
    graph.add_nodes_from(states)
    graph.add_edges_from((e.src, e.dst) for e in edges)
    return not nx.is_directed_acyclic_graph(graph)


def _check_alternation(plant: Automaton, start: str, done: str) -> None:
    """start_j and done_j must alternate along the plant, starting with start_j (needed by (11)-(13))."""
    out_events: dict[str, set[str]] = {q: set() for q in plant.states}
    for e in plant.edges:
        out_events[e.src].add(e.event)
    if done in out_events[plant.initial]:
        raise ValueError(f"plant '{plant.name}': '{done}' is enabled in the initial state")
    for e in plant.edges:
        after = out_events[e.dst]
        if e.event == start and after != {done}:
            raise ValueError(f"plant '{plant.name}': after edge {e} the only outgoing event must be '{done}', "
                             f"found {sorted(after)}")
        if e.event == done and not after <= {start}:
            raise ValueError(f"plant '{plant.name}': after edge {e} the only possible outgoing event is '{start}', "
                             f"found {sorted(after)}")


def precedence_arcs(automata: dict[str, Automaton]) -> list[tuple[str, str]]:
    """
    @brief Arcs (i, j) of the SPEC components ``prec_T{i}_T{j}``.
    @details Every such component must be exactly q0 --done_i--> q1 --start_j--> q2 (three distinct states,
             two edges) and its name must match the events; otherwise ``ValueError``.
    """
    arcs: list[tuple[str, str]] = []
    for name, a in automata.items():
        if a.kind != "SPEC" or not name.startswith("prec_T"):
            continue
        first = [e for e in a.edges if e.src == a.initial]
        second = [e for e in a.edges if first and e.src == first[0].dst]
        ok = len(a.edges) == 2 and len(first) == 1 and len(second) == 1
        if ok:
            m1, m2 = EVENT_RE.match(first[0].event), EVENT_RE.match(second[0].event)
            ok = (m1 is not None and m1.group(1) == "done" and m2 is not None and m2.group(1) == "start"
                  and len({a.initial, first[0].dst, second[0].dst}) == 3 and len(a.states) == 3
                  and name == f"prec_T{m1.group(2)}_T{m2.group(2)}")
        if not ok:
            raise ValueError(f"precedence component '{name}' is not q0 --done_i--> q1 --start_j--> q2 "
                             f"with name prec_T<i>_T<j>; edges: {[str(e) for e in a.edges]}")
        arcs.append((m1.group(2), m2.group(2)))
    return sorted(arcs)


def critical_path(tasks: dict[str, Task], arcs: list[tuple[str, str]]) -> float:
    """Longest path (sum of the durations) in the precedence graph restricted to the single-execution tasks."""
    single = {j for j, t in tasks.items() if t.simple_form}
    graph = nx.DiGraph()
    graph.add_nodes_from(single)
    graph.add_edges_from((i, j) for i, j in arcs if i in single and j in single)
    finish: dict[str, float] = {}
    for j in nx.topological_sort(graph):
        finish[j] = max((finish[i] for i in graph.predecessors(j)), default=0.0) + tasks[j].duration
    return max(finish.values(), default=0.0)


def build_system(automata: dict[str, Automaton], durations: dict[str, float]) -> System:
    """
    @brief Derive tasks, R_j, L and H from the automata and the durations.
    @details Every check of SPEC §5 raises ``ValueError`` on failure.
    """
    events = frozenset().union(*(a.alphabet for a in automata.values()))

    # --- Tasks from the global alphabet ---
    ids: dict[str, set[str]] = {}
    for sigma in sorted(events):
        match = EVENT_RE.match(sigma)
        if match is None:
            raise ValueError(f"event '{sigma}' does not match start_<id> or done_<id>")
        ids.setdefault(match.group(2), set()).add(match.group(1))
    for j, kinds in ids.items():
        if kinds != {"start", "done"}:
            missing = ({"start", "done"} - kinds).pop()
            raise ValueError(f"task '{j}': event '{missing}_{j}' does not exist in any automaton")
    if not ids:
        raise ValueError("the system has no task events")

    # --- Durations ---
    for key in durations:
        if key not in ids:
            raise ValueError(f"durations file: task '{key}' does not exist in the model")
    for j in ids:
        if j not in durations:
            raise ValueError(f"durations file: no duration for task '{j}'")
        if not durations[j] > 0:
            raise ValueError(f"task '{j}': duration must be > 0, found {durations[j]}")

    tasks: dict[str, Task] = {}
    unbounded: list[str] = []
    for j in sorted(ids):
        start, done = f"start_{j}", f"done_{j}"
        plants = [a for a in automata.values() if a.kind == "PLANT" and a.alphabet == {start, done}]
        if len(plants) != 1:
            raise ValueError(f"task '{j}': expected exactly one PLANT with alphabet {{{start}, {done}}}, "
                             f"found {len(plants)} {[p.name for p in plants]}")
        plant = plants[0]
        _check_alternation(plant, start, done)

        # --- Repetition bound (Proposition 3) ---
        betas = {m: repetition_bound(a, start) for m, a in automata.items() if start in a.alphabet}
        R = min(betas.values())
        if R == math.inf:
            inf_automata = sorted(m for m, b in betas.items() if b == math.inf)
            unbounded.append(f"task '{j}': R_j is unbounded; automata with beta = inf: {inf_automata}")
            continue

        # State reached after done_j (for single-execution plants it is unique).
        after_done = {e.dst for e in plant.edges if e.event == done}
        simple_form = R == 1 and len(after_done) == 1 and plant.marked == after_done
        tasks[j] = Task(id=j, start=start, done=done, duration=durations[j], plant=plant.name,
                        repetitive=_has_cycle(plant), R=int(R), simple_form=simple_form)
    if unbounded:
        raise ValueError("unbounded number of executions; the specifications must be revised:\n  "
                         + "\n  ".join(unbounded))

    L = sum(2 * t.R for t in tasks.values())
    H = sum(t.R * t.duration for t in tasks.values())
    return System(automata=dict(automata), tasks=tasks, events=events, L=L, H=H)
