"""Translation into automata (spec §5) and check of the generated automata (§4.4)."""

from constraints import build_specs
from constraints.language import parse_constraints
from constraints.translate import Automaton, Edge, translate
from constraints.verify import check_done_events


def _aut(text, info) -> Automaton:
    [c] = parse_constraints(text)
    return translate(c, info)


def _edges(aut):
    return {(e.src, e.event, e.dst) for e in aut.edges}


def test_worked_example_5_1(mertens):
    """RULE zone: start_7 if not started(2) -> states N (initial), Y; start_2: N -> Y and self-loop on Y;
    start_7: self-loop on N only; both states marked."""
    aut = _aut("RULE zone: start_7 if not started(2)", mertens)
    assert aut.name == "zone" and aut.kind == "SPEC"
    assert aut.states == ("N", "Y") and aut.initial == "N" and aut.marked == {"N", "Y"}
    assert _edges(aut) == {("N", "start_2", "Y"), ("Y", "start_2", "Y"), ("N", "start_7", "N")}
    assert len(aut.edges) == 3
    assert aut.alphabet == {"start_2", "start_7"}


def test_tracked_events_enabled_in_every_state(mertens):
    """Every tracked event has an edge in every state (a missing done self-loop would disable a completion)."""
    aut = _aut("RULE r: start_7 if not executing(3) and started(2)", mertens)
    tracked = {"start_3", "done_3", "start_2"}
    for q in aut.states:
        assert tracked <= {e.event for e in aut.edges if e.src == q}, q
    # full status of 3 (I/E/C) x started(2) (N/Y)
    assert set(aut.states) == {f"T3{a}_T2{b}" for a in "IEC" for b in "NY"}
    allowed = {e.src for e in aut.edges if e.event == "start_7"}
    assert allowed == {"T3I_T2Y", "T3C_T2Y"}


def test_guarded_event_that_is_also_tracked(mertens):
    aut = _aut("RULE r: start_4 if done(1) and not started(4)", mertens)
    assert aut.states == ("T1N_T4N", "T1Y_T4N", "T1Y_T4Y")
    # start_4 is the tracking edge of 4: kept only where done(1) holds and 4 has not started.
    assert _edges(aut) >= {("T1N_T4N", "done_1", "T1Y_T4N"), ("T1Y_T4N", "start_4", "T1Y_T4Y")}
    assert not any(e.event == "start_4" and e.src.startswith("T1N") for e in aut.edges)
    # done_1 is enabled everywhere, start_4 is never a self-loop on a state where 4 has started.
    assert {e.src for e in aut.edges if e.event == "done_1"} == set(aut.states)
    assert not any(e.event == "start_4" and e.src.endswith("T4Y") for e in aut.edges)


def test_cyclic_task_full_status(mertens):
    aut = _aut("RULE r: start_3 if not executing(8)", mertens)
    assert aut.states == ("A", "E")
    assert _edges(aut) == {("A", "start_8", "E"), ("E", "start_8", "E"), ("A", "done_8", "A"),
                           ("E", "done_8", "A"), ("A", "start_3", "A")}


def test_constant_conditions(mertens):
    aut = _aut("RULE r: start_3 if true", mertens)
    assert aut.states == ("S0",) and _edges(aut) == {("S0", "start_3", "S0")}
    aut = _aut("RULE r: start_3, start_4 if false", mertens)
    assert aut.states == ("S0",) and aut.edges == () and aut.alphabet == {"start_3", "start_4"}


def test_resource_without_recalibration(mertens):
    aut = _aut("RESOURCE fixture: holds { 2 -> 5, 4 -> 4, 8 -> 8 }", mertens)
    assert aut.states == ("Free", "H_2", "H_4", "H_8") and aut.initial == "Free"
    assert _edges(aut) == {("Free", "start_2", "H_2"), ("Free", "start_4", "H_4"), ("Free", "start_8", "H_8"),
                           ("H_2", "done_5", "Free"), ("H_4", "done_4", "Free"), ("H_8", "done_8", "Free")}
    assert aut.marked == set(aut.states)


def test_resource_with_recalibration_is_an_unrolled_chain(mertens):
    aut = _aut("RESOURCE tool: holds { 3 -> 3, 7 -> 7 }, recalibrate 8, cycles 2", mertens)
    assert aut.states == ("F_0", "H_3_0", "H_7_0", "D_0", "C_0", "F_1", "H_3_1", "H_7_1", "D_1", "C_1", "F_2")
    assert aut.initial == "F_0" and aut.marked == set(aut.states)
    assert len(aut.edges) == 12
    assert {("F_0", "start_3", "H_3_0"), ("H_7_0", "done_7", "D_0"), ("D_0", "start_8", "C_0"),
            ("C_0", "done_8", "F_1"), ("C_1", "done_8", "F_2")} <= _edges(aut)
    assert not any(e.src == "F_2" for e in aut.edges)


def test_one_event_per_edge_and_determinism(mertens):
    for text in ("RULE r: start_7 if not executing(3) and started(2) or done(5)",
                 "RESOURCE t: holds { 3 -> 3, 7 -> 7 }, recalibrate 8, cycles 3"):
        aut = _aut(text, mertens)
        keys = [(e.src, e.event) for e in aut.edges]
        assert len(keys) == len(set(keys))


# --------------------------------------------------------------------------- §4.4

def test_done_check_passes_on_holds_across_tasks(mertens):
    """2 -> 5: needs the precedence 2 -> 5 in the local product (spec §4.4 names only the plant of 5)."""
    res = check_done_events(_aut("RESOURCE f: holds { 2 -> 5 }", mertens), mertens)
    assert res.ok, res.failure


def test_done_check_detects_a_disabled_completion(mertens):
    res = check_done_events(_aut("RESOURCE f: holds { 5 -> 3 }", mertens), mertens)
    assert not res.ok
    assert "automaton 'f', state 'Free': event 'done_3' is disabled while task 3 is executing" == res.failure


def test_done_check_detects_a_missing_self_loop(mertens):
    """done_3 is tracked but its self-loop is missing in Y, where task 3 can be executing."""
    broken = Automaton(name="zone", kind="SPEC", states=("N", "Y"), initial="N", marked=frozenset({"N", "Y"}),
                       edges=(Edge("N", "start_2", "Y"), Edge("Y", "start_2", "Y"), Edge("N", "done_3", "N")),
                       alphabet=frozenset({"start_2", "done_3"}))
    res = check_done_events(broken, mertens)
    assert not res.ok
    assert res.failure == "automaton 'zone', state 'Y': event 'done_3' is disabled while task 3 is executing"


def test_robustness_constraint_failing_4_4_is_rejected(mertens):
    """Unreachable hold (4.3.2 violation, ROBUSTNESS) whose check 4.4 fails: fatal, as for an ACCEPTED constraint."""
    report = build_specs("RESOURCE r7: holds { 5 -> 3 }\n", mertens, robustness=True)
    assert not report.ok
    [entry] = report.entries
    assert entry.status == "ROBUSTNESS" and not entry.done_check.ok
    assert "check 4.4 failed on a ROBUSTNESS constraint" in report.fatal
    text = report.text()
    assert "check 4.4  : FAILED" in text and "REJECTED, no .wmod written" in text
    # pure framework: the same constraint is only reported
    assert build_specs("RESOURCE r7: holds { 5 -> 3 }\n", mertens, pure=True).ok
