"""@package constraints.checks
@brief Admissibility checks of rules and resources (spec §4.2, §4.3).

@details Every failed check gives one message. The messages are of two kinds:
- **errors**: the constraint cannot be translated or has no meaning (unknown task, atom not defined for a
  cyclic task, recalibration by a non-cyclic task, ``cycles`` without ``recalibrate``, two holds taken by
  the same start event, i.e. a non-deterministic automaton). They reject the constraint in every mode;
- **admissibility violations**: the constraint can be translated, but a completion event could close an
  option (spec §4.1): a literal ``not done(X)`` / ``executing(X)``, a ``done`` event on the left-hand side,
  a hold ``i -> j`` with ``j`` not reachable from ``i``, two holds released by the same completion. They
  reject the constraint in default mode; in robustness mode the constraint is generated and labelled
  ROBUSTNESS.

The admissibility violations are the rules needed by the MILP (S_A = S_B). In pure-framework mode they are only
reported as notes: the constraint is ACCEPTED unless it has errors.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .instance import InstanceInfo
from .language import EVENT_RE, And, Atom, Condition, Const, Constraint, Not, Or, Resource, Rule, atoms

ACCEPTED, REJECTED, ROBUSTNESS = "ACCEPTED", "REJECTED", "ROBUSTNESS"


@dataclass(frozen=True)
class Literal:
    atom: Atom
    positive: bool

    def __str__(self) -> str:
        return str(self.atom) if self.positive else f"not {self.atom}"


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    def status(self, robustness: bool, pure: bool = False) -> str:
        if pure:
            return REJECTED if self.errors else ACCEPTED
        if self.errors or (self.violations and not robustness):
            return REJECTED
        return ROBUSTNESS if self.violations else ACCEPTED


# --------------------------------------------------------------------------- negation normal form

def to_nnf(node: Condition, negate: bool = False):
    """Push every ``not`` down to the atoms (De Morgan), remove double negations.
    The result is made of Literal, Const, And, Or."""
    if isinstance(node, Atom):
        return Literal(node, not negate)
    if isinstance(node, Const):
        return Const(node.value != negate)
    if isinstance(node, Not):
        return to_nnf(node.arg, not negate)
    args = tuple(to_nnf(a, negate) for a in node.args)
    if isinstance(node, And):
        return Or(args) if negate else And(args)
    return And(args) if negate else Or(args)


def literals(nnf) -> list[Literal]:
    if isinstance(nnf, Literal):
        return [nnf]
    if isinstance(nnf, (And, Or)):
        return [lit for a in nnf.args for lit in literals(a)]
    return []


# §4.2 table: literal -> reason for the rejection (None: allowed).
def _literal_violation(lit: Literal) -> str | None:
    task = lit.atom.task
    if lit.atom.kind == "done" and not lit.positive:
        return f"done_{task} makes it false"
    if lit.atom.kind == "executing" and lit.positive:
        return f"done_{task} makes it false"
    return None


# --------------------------------------------------------------------------- rules (§4.2)

def check_rule(rule: Rule, info: InstanceInfo) -> CheckResult:
    res = CheckResult()
    where = f"RULE {rule.name} (line {rule.line})"
    for event in rule.events:
        kind, task = EVENT_RE.match(event).groups()
        if not info.exists(task):
            res.errors.append(f"{where}: event '{event}': task {task} does not exist in the instance")
        if kind == "done":
            res.violations.append(f"{where}: check 4.2.5 failed: '{event}' on the left-hand side; "
                                  f"only start events can be constrained")

    unknown: set[str] = set()
    for atom in atoms(rule.condition):
        if not info.exists(atom.task):
            if atom.task not in unknown:
                res.errors.append(f"{where}: check 4.2.3 failed: '{atom}': task {atom.task} "
                                  f"does not exist in the instance")
                unknown.add(atom.task)
        elif info.is_cyclic(atom.task) and atom.kind != "executing":
            res.errors.append(f"{where}: check 4.2.4 failed: '{atom}': task {atom.task} is cyclic, "
                              f"only executing({atom.task}) is allowed")

    for lit in dict.fromkeys(literals(to_nnf(rule.condition))):
        reason = _literal_violation(lit)
        if reason is not None:
            res.violations.append(f"{where}: check 4.2.2 failed: literal '{lit}' in the negation normal form "
                                  f"is not admissible ({reason})")
    return res


# --------------------------------------------------------------------------- resources (§4.3)

def check_resource(resource: Resource, info: InstanceInfo) -> CheckResult:
    res = CheckResult()
    where = f"RESOURCE {resource.name} (line {resource.line})"

    for hold in resource.holds:
        missing = [t for t in dict.fromkeys((hold.take, hold.release)) if not info.exists(t)]
        for t in missing:
            res.errors.append(f"{where}: check 4.3.1 failed: hold '{hold}': task {t} does not exist in the instance")
        if missing or hold.take == hold.release:
            continue
        cyclic = [t for t in (hold.take, hold.release) if info.is_cyclic(t)]
        if cyclic:
            res.errors.append(f"{where}: check 4.3.3 failed: hold '{hold}': cyclic task {cyclic[0]} may appear "
                              f"only as {cyclic[0]} -> {cyclic[0]}")
        elif not info.reachable(hold.take, hold.release):
            res.violations.append(f"{where}: check 4.3.2 failed: hold '{hold}': task {hold.release} is not "
                                  f"reachable from task {hold.take} in the precedence graph, so done_{hold.release} "
                                  f"could occur while the resource is not held by {hold.take}")

    if resource.recalibrate is not None:
        c = resource.recalibrate
        if not info.exists(c):
            res.errors.append(f"{where}: check 4.3.1 failed: recalibrate {c}: task {c} does not exist in the instance")
        elif not info.is_cyclic(c):
            res.errors.append(f"{where}: check 4.3.4 failed: recalibrate {c}: task {c} is not cyclic")
        if resource.cycles is None:
            res.errors.append(f"{where}: check 4.3.5 failed: 'recalibrate' requires 'cycles'")
        elif resource.cycles < 1:
            res.errors.append(f"{where}: check 4.3.5 failed: 'cycles' must be >= 1, found {resource.cycles}")
    elif resource.cycles is not None:
        res.errors.append(f"{where}: check 4.3.5 failed: 'cycles' is allowed only together with 'recalibrate'")

    for attr, check, event, is_error in (("release", "4.3.6", "done", False), ("take", "4.3.7", "start", True)):
        by_task: dict[str, list[str]] = {}
        for hold in resource.holds:
            by_task.setdefault(getattr(hold, attr), []).append(str(hold))
        for task, hs in by_task.items():
            if len(hs) > 1:
                msg = (f"{where}: check {check} failed: {event}_{task} "
                       f"{'releases' if attr == 'release' else 'takes'} several holds {hs}")
                (res.errors if is_error else res.violations).append(msg)
    return res


def check_constraint(c: Constraint, info: InstanceInfo) -> CheckResult:
    return check_rule(c, info) if isinstance(c, Rule) else check_resource(c, info)
