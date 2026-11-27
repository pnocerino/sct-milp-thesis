"""Admissibility checks (spec §4.2, §4.3) and the rejection cases of Appendix A.4 (on MERTENS_1)."""

import pytest

from constraints import build_specs
from constraints.checks import ACCEPTED, REJECTED, ROBUSTNESS, check_constraint, literals, to_nnf
from constraints.language import parse_constraints

# Appendix A.4: constraint -> (check in the message, fragment, status in robustness mode).
A4 = {
    "RULE r1:  start_3 if not done(4)": ("4.2.2", "'not done(4)'", ROBUSTNESS),
    "RULE r2:  start_3 if executing(4)": ("4.2.2", "'executing(4)'", ROBUSTNESS),
    "RULE r3:  start_2 if started(8)": ("4.2.4", "task 8 is cyclic", REJECTED),
    "RULE r4:  done_2 if started(7)": ("4.2.5", "'done_2' on the left-hand side", ROBUSTNESS),
    "RULE r5:  start_2 if not (done(3) or started(4))": ("4.2.2", "'not done(3)'", ROBUSTNESS),
    "RULE r6:  start_2 if done(99)": ("4.2.3", "task 99 does not exist", REJECTED),
    "RESOURCE r7: holds { 5 -> 3 }": ("4.3.2", "task 3 is not reachable from task 5", ROBUSTNESS),
    "RESOURCE r8: holds { 3 -> 3 }, cycles 2": ("4.3.5", "only together with 'recalibrate'", REJECTED),
    "RESOURCE r9: holds { 3 -> 3 }, recalibrate 4, cycles 2": ("4.3.4", "task 4 is not cyclic", REJECTED),
}

# ROBUSTNESS constraints of A4 whose check 4.4 fails (done_j disabled while j is executing): rejected also in robustness mode.
FAILS_44 = {"RULE r4:  done_2 if started(7)", "RESOURCE r7: holds { 5 -> 3 }"}


def _check(text, info):
    [c] = parse_constraints(text)
    return check_constraint(c, info)


@pytest.mark.parametrize("text", list(A4))
def test_A4_rejected_in_default_mode(text, mertens):
    check, fragment, _ = A4[text]
    report = build_specs(text + "\n", mertens)
    assert not report.ok
    [entry] = report.entries
    assert entry.status == REJECTED
    messages = entry.check.errors + entry.check.violations
    assert any(f"check {check} failed" in m and fragment in m for m in messages), messages
    assert entry.constraint.name in messages[0]


@pytest.mark.parametrize("text", list(A4))
def test_A4_in_robustness_mode(text, mertens):
    expected = A4[text][2]
    report = build_specs(text + "\n", mertens, robustness=True)
    [entry] = report.entries
    assert entry.status == expected
    # a ROBUSTNESS constraint whose check 4.4 fails is fatal (report.ok False, no .wmod), the automaton stays in the report
    accepted = expected == ROBUSTNESS and text not in FAILS_44
    assert report.ok == accepted
    assert (entry.automaton is not None) == (expected == ROBUSTNESS)
    if expected == ROBUSTNESS and not accepted:
        assert "check 4.4 failed on a ROBUSTNESS constraint" in report.fatal


@pytest.mark.parametrize("text", list(A4))
def test_A4_in_pure_framework_mode(text, mertens):
    """Pure framework: the MILP rules are notes, only errors reject; robustness is ignored."""
    expected = A4[text][2]
    report = build_specs(text + "\n", mertens, robustness=True, pure=True)
    [entry] = report.entries
    assert entry.status == (REJECTED if expected == REJECTED else ACCEPTED)
    assert report.ok == (expected != REJECTED)
    if expected != REJECTED:
        assert "note (MILP rule, not applied)" in report.text() and "pure framework" in report.text()


def test_A4_cascade_is_a_syntax_error(mertens):
    report = build_specs("CASCADE c1: ...\n", mertens)
    assert not report.ok and "CASCADE not supported in version 1" in report.fatal


def test_whole_file_is_rejected_when_one_constraint_fails(mertens):
    report = build_specs("RULE zone: start_7 if not started(2)\nRULE r1: start_3 if not done(4)\n", mertens)
    assert [e.status for e in report.entries] == [ACCEPTED, REJECTED]
    assert not report.ok and "REJECTED, no .wmod written" in report.text()


@pytest.mark.parametrize("text", [
    "RULE a: start_7 if not started(2)",
    "RULE a: start_7 if started(2) and done(3)",
    "RULE a: start_7 if not executing(3) or true",
    "RULE a: start_7 if not executing(8)",                  # cyclic task: executing only
    "RULE a: start_7 if not (not done(3))",                 # double negation
    "RULE a: start_8 if not (executing(3) or not done(4))",  # NNF: not executing(3) and done(4)
    "RULE a: start_2, start_4 if false",
])
def test_admissible_rules(text, mertens):
    res = _check(text, mertens)
    assert res.errors == [] and res.violations == []


def test_negation_normal_form():
    [r] = parse_constraints("RULE a: start_1 if not (done(3) or not (started(4) and not executing(5)))")
    assert [str(lit) for lit in literals(to_nnf(r.condition))] == ["not done(3)", "started(4)", "not executing(5)"]


@pytest.mark.parametrize("text, check, is_error", [
    ("RESOURCE a: holds { 2 -> 6 }", None, None),                        # 1 -> 2 -> 5 -> 6
    ("RESOURCE a: holds { 8 -> 8 }", None, None),                        # cyclic task as C -> C
    ("RESOURCE a: holds { 3 -> 3, 7 -> 7 }, recalibrate 8, cycles 2", None, None),
    ("RESOURCE a: holds { 8 -> 3 }", "4.3.3", True),
    ("RESOURCE a: holds { 99 -> 99 }", "4.3.1", True),
    ("RESOURCE a: holds { 3 -> 3 }, recalibrate 8", "4.3.5", True),
    ("RESOURCE a: holds { 3 -> 3 }, recalibrate 8, cycles 0", "4.3.5", True),
    ("RESOURCE a: holds { 2 -> 3, 5 -> 3 }", "4.3.6", False),
    ("RESOURCE a: holds { 2 -> 3, 2 -> 5 }", "4.3.7", True),
])
def test_resource_checks(text, check, is_error, mertens):
    res = _check(text, mertens)
    if check is None:
        assert res.errors == [] and res.violations == []
    else:
        found = res.errors if is_error else res.violations
        assert any(f"check {check} failed" in m for m in found), (res.errors, res.violations)


def test_name_clash_with_module_components(mertens):
    report = build_specs("RULE T3: start_7 if true\n", mertens, reserved_names={"T3", "prec_T1_T2"})
    assert not report.ok and "already used by a component" in report.entries[0].check.errors[0]
