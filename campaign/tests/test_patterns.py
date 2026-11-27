"""campaign.graph and campaign.patterns: precedence graph, pattern validity, families, determinism."""

import pytest

from conftest import base_data, chain_instance

from campaign.graph import PrecedenceGraph
from campaign.patterns import (FAMILIES, RECAL_DURATION, NoCandidate, build_candidate, p1_candidates,
                               p2_candidates, p3_candidates)
from constraints import InstanceInfo, build_specs

BASES = ("JACKSON", "MITCHELL", "ROSZIEG")
SEEDS = range(25)


def test_graph_on_jackson(jackson):
    g = PrecedenceGraph.from_json_data(jackson)
    assert g.critical_path == 25
    assert g.reachable("1", "11") and not g.reachable("11", "1")
    assert g.independent("2", "5") and not g.independent("1", "2")
    assert all(g.head[t] + g.tail[t] <= g.critical_path for t in g.tasks)
    assert {t for t in g.tasks if g.slack(t) == 0} >= {"1", "4", "7", "9", "11"}


def test_graph_ignores_cyclic_tasks(jackson):
    jackson["tau"]["12"] = 3
    jackson["task_type"]["12"] = "cycle"
    g = PrecedenceGraph.from_json_data(jackson)
    assert "12" not in g.durations and g.critical_path == 25


def _all_candidates():
    for base in BASES:
        data = base_data(base)
        for family in FAMILIES:
            for seed in SEEDS:
                try:
                    yield base, data, family, seed, build_candidate(base, data, family, seed)
                except NoCandidate:
                    continue


@pytest.fixture(scope="module")
def candidates():
    return list(_all_candidates())


def test_same_triple_same_constraint_file():
    data = base_data("MITCHELL")
    for family in FAMILIES:
        a = build_candidate("MITCHELL", data, family, 7)
        b = build_candidate("MITCHELL", data, family, 7)
        assert a.constraints_text() == b.constraints_text() and a.data == b.data
    texts = {build_candidate("MITCHELL", data, "forced", s).constraints_text() for s in range(10)}
    assert len(texts) > 5


def test_base_data_is_not_modified():
    data = base_data("JACKSON")
    before = repr(data)
    for seed in range(10):
        build_candidate("JACKSON", data, "choice", seed)
    assert repr(data) == before


def test_pattern_rules_and_families(candidates):
    assert len(candidates) > 150
    for base, data, family, seed, c in candidates:
        g = PrecedenceGraph.from_json_data(data)
        kinds = [p.pattern for p in c.patterns]
        if family == "forced":
            assert 1 <= len(kinds) <= 2 and set(kinds) <= {"P1", "P2"}
        elif family == "choice":
            assert 1 <= len(kinds) <= 2 and set(kinds) == {"P3"}
        else:
            assert len(kinds) == 2 and kinds[0] in ("P1", "P2") and kinds[1] == "P3"
        names = [p.name for p in c.patterns]
        assert len(set(names)) == len(names)
        used = [t for p in c.patterns for t in p.tasks]
        assert len(set(used)) == len(used), "constraints of one file share a task"
        for p in c.patterns:
            if p.pattern == "P1":
                x, y = p.tasks
                assert g.independent(x, y)
                assert p.text == f"RULE zone_{x}_{y}: start_{x} if not started({y})"
            elif p.pattern == "P2":
                a, b, cc = p.tasks
                assert g.reachable(a, b) and g.reachable(cc, b)
                assert not g.reachable(cc, a) and not g.reachable(a, cc) and a != cc
            else:
                i, j = p.tasks
                assert g.independent(i, j)
                assert p.implied_bound > g.critical_path
                if p.cyclic_task:
                    assert RECAL_DURATION[0] <= p.cyclic_duration <= RECAL_DURATION[1]
                    assert c.data["task_type"][p.cyclic_task] == "cycle"
                    assert c.data["tau"][p.cyclic_task] == p.cyclic_duration
                    assert p.cyclic_task not in c.data["predecessors"]
                    assert f"recalibrate {p.cyclic_task}, cycles 2" in p.text
        n_cyclic = sum(1 for p in c.patterns if p.cyclic_task)
        assert len(c.data["tau"]) == len(data["tau"]) + n_cyclic


def test_every_constraint_file_is_accepted_by_the_framework(candidates):
    """Default mode (MILP rules): parse, admissibility checks and check 4.4 of every automaton."""
    for base, data, family, seed, c in candidates:
        report = build_specs(c.constraints_text(), InstanceInfo.from_json_data(c.data), c.name)
        assert report.ok, report.text()
        assert all(e.status == "ACCEPTED" and e.done_check.ok for e in report.entries), report.text()


def test_preferred_candidates_delay_the_critical_path(candidates):
    pref = [p for *_, c in candidates for p in c.patterns if p.pattern in ("P1", "P2")]
    assert pref and sum(p.preferred for p in pref) / len(pref) > 0.8
    for *_, c in candidates:
        for p in c.patterns:
            if p.preferred:
                assert p.implied_bound > c.critical_path


def test_no_candidate_on_a_chain():
    data = chain_instance()
    g = PrecedenceGraph.from_json_data(data)
    assert not p1_candidates(g, set()) and not p2_candidates(g, set()) and not p3_candidates(g, set(), 0.0)
    for family in FAMILIES:
        with pytest.raises(NoCandidate):
            build_candidate("CHAIN", data, family, 0)
