"""Helpers of the V4 precedences (sct_milp.derive): CP_H, inequalities added to the model.

The precedences come from the BDD synthesis of the guards, NONBLOCKING_CONTROLLABLE (tests/test_supremica_bdd.py); the
tests of the explicit derivation
are in legacy/tests/test_derive_explicit.py.
"""

from __future__ import annotations

import pytest

from sct_milp.batch import SolverConfig
from sct_milp.derive import longest_path
from sct_milp.io_instance import TaskData
from sct_milp.milp_model import build_model, dispose
from sct_milp.model_types import Automaton, Edge
from sct_milp.preprocessing import build_system, precedence_arcs


def _aut(name, kind, edges, marked, states=None):
    edges = tuple(Edge(*e) for e in edges)
    states = frozenset(states or ({"S0"} | {e.src for e in edges} | {e.dst for e in edges}))
    return Automaton(name, kind, states, "S0", frozenset(marked), edges, frozenset(e.event for e in edges))


def _plant(j):
    return _aut(f"T{j}", "PLANT", [("S0", f"start_{j}", "S1"), ("S1", f"done_{j}", "S2")], {"S2"})


def _prec(i, j):
    return _aut(f"prec_T{i}_T{j}", "SPEC", [("S0", f"done_{i}", "S1"), ("S1", f"start_{j}", "S2")], {"S0", "S1", "S2"})


def _instance(specs, durations, preds=None):
    automata = {f"T{j}": _plant(j) for j in durations}
    automata.update({a.name: a for a in specs})
    task_data = TaskData(durations={j: float(d) for j, d in durations.items()}, predecessors=preds or {},
                         task_type={j: "single" for j in durations})
    return automata, build_system(automata, task_data.durations), task_data


def test_longest_path_uses_the_heaviest_arc():
    automata, system, _ = _instance([_prec("1", "3")], {"1": 5, "2": 1, "3": 2})
    arcs = precedence_arcs(automata)
    assert longest_path(system, arcs, []) == 7
    assert longest_path(system, arcs, [("2", "done", "1")]) == 7      # 1 -> 2: 5 + 1 < 1 -> 3: 5 + 2
    assert longest_path(system, arcs, [("2", "start", "3")]) == 7     # 1 -> 3 -> 2 with weight 0: 5 + 0 + 1
    assert longest_path(system, arcs, [("2", "done", "3")]) == 8      # 1 -> 3 -> 2: 5 + 2 + 1


def test_in_memory_inequalities_are_added_to_the_model():
    automata, system, _ = _instance([], {"1": 1, "2": 2})
    h = build_model(system, None, SolverConfig(output_flag=0), derived=[("2", "done", "1"), ("1", "start", "2")])
    try:
        names = [c.ConstrName for c in h.model.getConstrs() if c.ConstrName.startswith("DER_")]
        assert names == ["DER_auto_1", "DER_auto_2"]
    finally:
        dispose(h)
    with pytest.raises(ValueError, match="task '9'"):
        build_model(system, None, SolverConfig(output_flag=0), derived=[("9", "done", "1")])
