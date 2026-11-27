"""Syntax of the constraint language (spec §2)."""

import pytest

from constraints.language import (And, Atom, ConstraintSyntaxError, Hold, Not, Or, Resource, Rule,
                                  parse_constraints)


def test_rule_with_event_list_and_precedence_of_operators():
    [r] = parse_constraints("RULE after_A: start_4, start_5 if done(2) or not started(3) and executing(8)\n")
    assert isinstance(r, Rule) and r.name == "after_A" and r.line == 1
    assert r.events == ("start_4", "start_5")
    assert r.condition == Or((Atom("done", "2", 1), And((Not(Atom("started", "3", 1)), Atom("executing", "8", 1)))))


def test_parentheses_constants_and_comments():
    text = "# header\n\nRULE r: start_2 if not (done(3) or true) and false   # comment\n"
    [r] = parse_constraints(text)
    assert r.line == 3
    assert str(r.condition) == "not (done(3) or true) and false"


def test_resource_multi_line_and_one_line_forms_are_equal():
    multi = parse_constraints("RESOURCE tool:\n    holds { 3 -> 3, 7 -> 7 }\n    recalibrate 8\n    cycles 2\n")
    one = parse_constraints("RESOURCE tool: holds { 3 -> 3, 7 -> 7 }, recalibrate 8, cycles 2\n")
    for [res] in (multi, one):
        assert isinstance(res, Resource)
        assert [(h.take, h.release) for h in res.holds] == [("3", "3"), ("7", "7")]
        assert res.recalibrate == "8" and res.cycles == 2


def test_resource_without_recalibration():
    [res] = parse_constraints("RESOURCE fixture:\n    holds { 3 -> 5, 4 -> 6, 9 -> 9 }\n")
    assert res.holds == (Hold("3", "5", 2), Hold("4", "6", 2), Hold("9", "9", 2))
    assert res.recalibrate is None and res.cycles is None


def test_several_statements_keep_order_and_lines():
    cs = parse_constraints("RULE a: start_1 if true\nRESOURCE b:\n  holds { 1 -> 1 }\nRULE c: start_2 if false\n")
    assert [(c.kind, c.name, c.line) for c in cs] == [("RULE", "a", 1), ("RESOURCE", "b", 2), ("RULE", "c", 4)]


@pytest.mark.parametrize("text, line, fragment", [
    ("CASCADE c1: ...\n", 1, "CASCADE not supported in version 1"),
    ("RULE r: start_1 if true\n\nCASCADE c1: x\n", 3, "CASCADE not supported in version 1"),
    ("RULE r: start_1 if\n", 1, "expected started(<task>)"),
    ("RULE r: start_1 if\n    done(2)\n", 2, "a rule must fit on one line"),
    ("RULE r: start_1 if done(2)\n  and done(3)\n", 2, "a rule must fit on one line"),
    ("rule r: start_1 if true\n", 1, "expected RULE or RESOURCE"),
    ("RULE 1r: start_1 if true\n", 1, "invalid rule name"),
    ("RULE if: start_1 if true\n", 1, "invalid rule name"),
    ("RULE r: begin_1 if true\n", 1, "expected an event"),
    ("RULE r: start_1, start_1 if true\n", 1, "listed twice"),
    ("RULE r: start_1 if done(2) done(3)\n", 1, "unexpected 'done'"),
    ("RULE r: start_1 if (done(2)\n", 1, "expected ')'"),
    ("RULE r: start_1 if done(2) & done(3)\n", 1, "unexpected character '&'"),
    ("RULE r: start_1 if true\nRULE r: start_2 if true\n", 2, "already used at line 1"),
    ("RESOURCE t:\n", 1, "expected a clause"),
    ("RESOURCE t: recalibrate 8, cycles 2\n", 1, "'holds' is required"),
    ("RESOURCE t: holds { }\n", 1, "at least one element"),
    ("RESOURCE t: holds { 3 -> 3 } recalibrate 8\n", 1, "expected ',' between clauses"),
    ("RESOURCE t:\n  holds { 3 -> 3 }\n  holds { 4 -> 4 }\n", 3, "given twice"),
    ("RESOURCE t: holds { 3 -> 3 }, cycles two\n", 1, "expected an integer"),
    ("RESOURCE t: holds { 3 3 }\n", 1, "expected '->'"),
])
def test_syntax_errors_have_line_numbers(text, line, fragment):
    with pytest.raises(ConstraintSyntaxError) as exc:
        parse_constraints(text)
    assert exc.value.line == line
    assert str(exc.value).startswith(f"line {line}:")
    assert fragment in str(exc.value)
