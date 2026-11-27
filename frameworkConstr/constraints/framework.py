"""@package constraints.framework
@brief From a constraint file to the SPEC automata and the report (spec §4, §6.1).

@details ``build_specs`` parses the file, runs the admissibility checks, translates every constraint that can
be generated and runs the check of §4.4 on it. The result says whether the ``.wmod`` may be written:
- a syntax error stops everything;
- default mode: any rejected constraint, or an accepted constraint failing §4.4, means no ``.wmod``;
- robustness mode: constraints with admissibility violations are generated and labelled ROBUSTNESS
  (a §4.4 failure of such a constraint is reported, not fatal); errors still reject;
- pure-framework mode (``pure``): the rules needed by the MILP are not applied. Admissibility violations and §4.4
  failures are reported as notes, only errors reject; ``robustness`` is ignored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .checks import ACCEPTED, REJECTED, ROBUSTNESS, CheckResult, check_constraint
from .instance import InstanceInfo
from .language import Constraint, ConstraintSyntaxError, parse_constraints
from .translate import Automaton, translate
from .verify import DoneCheck, check_done_events


class ConstraintError(Exception):
    """The constraints cannot be generated; ``report`` explains why."""

    def __init__(self, message: str, report: "ConstraintReport"):
        super().__init__(message)
        self.report = report


@dataclass
class ConstraintEntry:
    constraint: Constraint
    check: CheckResult
    status: str
    automaton: Automaton | None = None
    done_check: DoneCheck | None = None


@dataclass
class ConstraintReport:
    source: str
    robustness: bool
    entries: list[ConstraintEntry] = field(default_factory=list)
    pure: bool = False                     # pure framework: no MILP rules
    fatal: str | None = None               # syntax error, name clash or §4.4 failure
    wmod_path: str | None = None           # set by the writer when the .wmod has been written

    @property
    def ok(self) -> bool:
        if self.fatal is not None:
            return False
        return all(e.status != REJECTED for e in self.entries)

    @property
    def automata(self) -> list[Automaton]:
        return [e.automaton for e in self.entries if e.status != REJECTED and e.automaton is not None]

    def text(self, header: dict[str, str] | None = None) -> str:
        lines = ["Constraint report (constraint_language_spec v1.0)", ""]
        info = dict(header or {})
        info.setdefault("constraints", self.source)
        info["mode"] = mode_name(self.robustness, self.pure)
        if self.ok:
            info["result"] = f".wmod written: {self.wmod_path}" if self.wmod_path else "constraints generated"
        else:
            info["result"] = "REJECTED, no .wmod written"
        width = max(len(k) for k in info)
        lines += [f"  {k:<{width}} : {v}" for k, v in info.items()]
        if self.fatal is not None:
            lines += ["", f"ERROR: {self.fatal}"]
        counts = {s: sum(1 for e in self.entries if e.status == s) for s in (ACCEPTED, ROBUSTNESS, REJECTED)}
        lines += ["", f"{len(self.entries)} constraints: " + ", ".join(f"{n} {s}" for s, n in counts.items())]
        for k, e in enumerate(self.entries, start=1):
            c = e.constraint
            lines += ["", f"[{k}] {c.kind} {c.name} (line {c.line})", f"    checks     : {e.status}"]
            lines += [f"      - error: {m}" for m in e.check.errors]
            label = "note (MILP rule, not applied)" if self.pure else (
                "violation" if e.status != ROBUSTNESS else "robustness")
            lines += [f"      - {label}: {m}" for m in e.check.violations]
            if e.automaton is not None:
                a = e.automaton
                lines.append(f"    automaton  : {a.name}, {len(a.states)} states, {len(a.edges)} edges, "
                             f"alphabet {{{', '.join(sorted(a.alphabet, key=_event_key))}}}")
            else:
                lines.append("    automaton  : not generated")
            if e.done_check is not None:
                d = e.done_check
                lines.append(f"    check 4.4  : " + (f"PASSED ({d.product_states} states of the local product)"
                                                     if d.ok else f"FAILED: {d.failure}"))
        return "\n".join(lines) + "\n"


def mode_name(robustness: bool, pure: bool) -> str:
    if pure:
        return "pure framework (no MILP rules)"
    return "robustness" if robustness else "default (MILP rules)"


def _event_key(event: str) -> tuple:
    kind, _, task = event.partition("_")
    return (int(task) if task.isdigit() else float("inf"), task, kind != "start")


def build_specs(text: str, info: InstanceInfo, source: str = "<constraints>", robustness: bool = False,
                reserved_names: set[str] | frozenset[str] = frozenset(), pure: bool = False) -> ConstraintReport:
    """
    @brief Parse, check, translate and verify the constraints of ``text``.
    @param reserved_names Names of the components already in the module (plants, precedences).
    @param pure Pure framework: the MILP rules (admissibility, §4.4) do not reject anything.
    @return The report; ``report.ok`` tells whether the generated automata (``report.automata``) may be written.
    """
    robustness = robustness and not pure
    report = ConstraintReport(source=source, robustness=robustness, pure=pure)
    try:
        constraints = parse_constraints(text)
    except ConstraintSyntaxError as exc:
        report.fatal = f"syntax error in '{source}', {exc}"
        return report

    for c in constraints:
        check = check_constraint(c, info)
        if c.name in reserved_names:
            check.errors.append(f"{c.kind} {c.name} (line {c.line}): name '{c.name}' is already used by a "
                                f"component of the module")
        entry = ConstraintEntry(constraint=c, check=check, status=check.status(robustness, pure))
        if not check.errors:
            entry.automaton = translate(c, info)
            entry.done_check = check_done_events(entry.automaton, info)
        report.entries.append(entry)

    for e in report.entries:
        if not pure and e.status in (ACCEPTED, ROBUSTNESS) and e.done_check is not None and not e.done_check.ok:
            report.fatal = f"check 4.4 failed on a {e.status} constraint (translation error): {e.done_check.failure}"
            break
    return report


def build_specs_from_file(path: str | Path, info: InstanceInfo, robustness: bool = False,
                          reserved_names: set[str] | frozenset[str] = frozenset(),
                          pure: bool = False) -> ConstraintReport:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    return build_specs(text, info, str(path), robustness, reserved_names, pure)
