"""Edges with several events: parser bookkeeping, ambiguous guard rows, split of the .wmod."""

from __future__ import annotations

import shutil
from pathlib import Path

from sct_milp.io_guards import load_guards
from sct_milp.io_wmod import compare_components, parse_wmod
from sct_milp.model_types import Edge
from sct_milp.split_edges import split_multi_label_edges

# Dedicated copy of the old MERTENS.wmod, whose DynConstr_1 has XML edges with several events
# (the shared fixture tests/dataset/MERTENS is MERTENS_1, with the edges already split).
MERTENS = Path(__file__).parent / "split_edges_data"


def test_parser_distinguishes_events_of_one_xml_edge():
    dyn = parse_wmod(str(MERTENS / "MERTENS.wmod"))["DynConstr_1"]
    assert Edge("S0", "start_7", "S0") in dyn.edges and Edge("S0", "start_3", "S0") in dyn.edges
    assert dyn.multi_label[Edge("S0", "start_7", "S0")] == {"start_7", "start_3"}
    assert Edge("S1", "start_8", "S2") not in dyn.multi_label


def test_guard_rows_on_multi_label_edges_are_reported(tmp_path):
    automata = parse_wmod(str(MERTENS / "MERTENS.wmod"))
    xls = tmp_path / "g.xls"
    xls.write_text("Edge <source, event, target>\tAutomaton\tGuard expression\tGuard size\n"
                   "<S0, start_7, S0>\tDynConstr_1\tFALSE\t1\n"
                   "<S0, start_3, S1>\tT3\tDynConstr_1_curr != S0\t1\n", encoding="utf-8")
    _, counts = load_guards(str(xls), automata)
    assert len(counts["ambiguous_rows"]) == 1
    assert "DynConstr_1" in counts["ambiguous_rows"][0] and "start_7" in counts["ambiguous_rows"][0]


def test_split_keeps_automata_and_removes_multi_label_edges(tmp_path):
    f = tmp_path / "MERTENS.wmod"
    shutil.copy(MERTENS / "MERTENS.wmod", f)
    before = parse_wmod(str(f))
    assert split_multi_label_edges(f) == 4
    after = parse_wmod(str(f))
    assert compare_components(before, after) == [] and compare_components(after, before) == []
    assert not any(a.multi_label for a in after.values())
    assert (tmp_path / "MERTENS.wmod.orig").read_bytes() == (MERTENS / "MERTENS.wmod").read_bytes()
    assert split_multi_label_edges(f) == 0
