"""@package sct_milp.derive
@brief Helpers of the V4 time precedences: single tasks, ancestors, order of the inequalities, CP_H, text format.

@details The precedences themselves come from the BDD synthesis of the guards in Supremica (NONBLOCKING_CONTROLLABLE,
``sct_milp.supremica_bdd``: SD / SS on the BDDs of the supervisor, pairs with b an ancestor of a discarded); until
28/10/2026 from the BDD synthesis NONBLOCKING (S_B). The explicit derivation from S_B computed in Python was moved to
``legacy/sct_milp_explicit/derive_explicit.py`` on 27/10/2026.

``CP_H`` (``derived_critical_path``) is the longest path in the graph of the precedence arcs i -> j (weight D_i)
and of the derived arcs b -> a (weight D_b for ``start a >= done b``, 0 for ``start a >= start b``), plus the
duration of the last task.
"""

from __future__ import annotations

import networkx as nx

from .io_instance import TaskData
from .model_types import System

Inequality = tuple[str, str, str]      # (a, "start" | "done", b): ts[a] >= ts[b] / td[b]


def task_key(task: str) -> tuple:
    return (0, int(task), task) if task.isdigit() else (1, 0, task)


def single_tasks(system: System, task_data: TaskData) -> list[str]:
    """Single-execution tasks (task_type single, simple form), in task order."""
    return sorted((j for j, t in system.tasks.items() if task_data.task_type.get(j) == "single" and t.simple_form),
                  key=task_key)


def ancestors_of(arcs: list[tuple[str, str]]) -> dict[str, set[str]]:
    graph = nx.DiGraph(arcs)
    return {j: nx.ancestors(graph, j) for j in graph.nodes}


# names used by the legacy explicit derivation
_key, _single_tasks, _ancestors = task_key, single_tasks, ancestors_of


def longest_path(system: System, arcs: list[tuple[str, str]], inequalities: list[Inequality]) -> float:
    """CP_H: precedence arcs i -> j (weight D_i), derived arcs b -> a (D_b for done, 0 for start), + D of the last task."""
    tasks = system.tasks
    single = {j for j, t in tasks.items() if t.simple_form}
    graph = nx.DiGraph()
    graph.add_nodes_from(single)

    def arc(i: str, j: str, w: float) -> None:
        if i in single and j in single and (not graph.has_edge(i, j) or graph[i][j]["w"] < w):
            graph.add_edge(i, j, w=w)

    for i, j in arcs:
        arc(i, j, tasks[i].duration)
    for a, kind, b in inequalities:
        arc(b, a, tasks[b].duration if kind == "done" else 0.0)
    if not nx.is_directed_acyclic_graph(graph):
        raise ValueError(f"precedence + derived arcs contain a cycle: {nx.find_cycle(graph)}")
    earliest: dict[str, float] = {}
    for j in nx.topological_sort(graph):
        earliest[j] = max((earliest[i] + graph[i][j]["w"] for i in graph.predecessors(j)), default=0.0)
    return max((earliest[j] + tasks[j].duration for j in earliest), default=0.0)


def format_inequalities(inequalities: list[Inequality]) -> list[str]:
    """Lines ``start A >= done B`` / ``start A >= start B``, with the ``>=`` aligned (format of NAME_derived.txt)."""
    width = max((len(a) for a, _, _ in inequalities), default=0)
    return [f"start {a:<{width}} >= {kind} {b}" for a, kind, b in inequalities]
