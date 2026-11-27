"""@package verification
@brief Verification of a generated ``.wmod`` with the BDD synthesis of Supremica (sct_milp.supremica_bdd).

@details Checks on the generated module alone (spec §6.2, the ones that need no MILP). No supervisor is computed in
Python: S_A is the BDD synthesis NONBLOCKING_CONTROLLABLE, S_B the BDD synthesis NONBLOCKING (every event treated as
controllable), each intersected with the reachable states (counts of tools/guards_cli/bdd_lib.js):
- one event per XML edge;
- non-empty supervisor (§6.2.1);
- blocking exists: more uncontrolled states than states of S_B (§6.2.2);
- S_A = S_B, same number of states (§6.2.3). It is the condition needed by the MILP: with ``milp=False`` (pure
  framework) it is only reported, not checked, and so is §6.2.2.

Checks against a reference module (e.g. a hand-written one), when given:
- the plants and precedences of the generated module are in the reference, unchanged;
- same number of uncontrolled and supervisor states (BDD counts of both modules).
The explicit comparison of the languages with the reference is in legacy/frameworkConstr/verification_language.py.

Optional expected values (uncontrolled, supervisor states) are compared too.
"""

from __future__ import annotations

import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pythonCode"))

from sct_milp import supremica_bdd as sb  # noqa: E402
from sct_milp.io_wmod import compare_components, parse_wmod  # noqa: E402


@dataclass
class Verification:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)   # (label, passed, detail)
    info: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(passed for _, passed, _ in self.checks)

    def add(self, label: str, passed: bool, detail: str = "") -> None:
        self.checks.append((label, passed, detail))

    def lines(self) -> list[str]:
        out = [f"  [{'PASS' if p else 'FAIL'}] {label}" + (f": {detail}" if detail else "")
               for label, p, detail in self.checks]
        return out + [f"  {line}" for line in self.info]


@dataclass
class _Model:
    automata: dict
    uncontrolled: int
    s_a: int
    s_b: int


def _model(wmod: Path, algorithm: str = "MONOLITHICBDD") -> _Model:
    automata = parse_wmod(str(wmod))
    with tempfile.TemporaryDirectory() as tmp:
        a = sb.synthesis(wmod, Path(tmp), sb.S_A, algorithm, guards=False)
        b = sb.synthesis(wmod, Path(tmp), sb.S_B, algorithm)
    return _Model(automata, int(a["uncontrolled_reachable_states"]), int(a["closed_loop_states"]),
                  int(b["closed_loop_states"]))


def verify(gen_wmod: Path, constraint_names: list[str], reference_wmod: Path | None = None,
           expected: tuple[int, int] | None = None, max_states: int | None = None,
           milp: bool = True, algorithm: str = "MONOLITHICBDD") -> Verification:
    """
    @param constraint_names Components generated from the constraint file; the others are plants and precedences.
    @param expected (uncontrolled states, supervisor states), or None.
    @param max_states Not used (kept for the callers): the BDD synthesis has no state limit.
    @param milp False (pure framework): S_A = S_B is reported as information, not checked.
    """
    v = Verification()
    gen = _model(Path(gen_wmod), algorithm)
    multi = [n for n, a in gen.automata.items() if a.multi_label]
    v.add("one event per XML edge", not multi, ", ".join(multi))

    n_unc, n_sa, n_sb = gen.uncontrolled, gen.s_a, gen.s_b
    v.info.append(f"uncontrolled states {n_unc}, supervisor states {n_sa} (BDD synthesis, {algorithm}), "
                  f"constraint automata {[(n, len(gen.automata[n].states)) for n in constraint_names]}")
    v.add("non-empty supervisor (6.2.1)", n_sa > 0, f"{n_sa} states")
    blocking = f"uncontrolled {n_unc}, S_B {n_sb}"
    detail = f"|S_A| = {n_sa}, |S_B| = {n_sb} (BDD counts)"
    if milp:
        v.add("blocking exists (6.2.2)", n_unc > n_sb, blocking)
        v.add("S_A = S_B, same number of states (6.2.3)", n_sa == n_sb, detail)
    else:
        v.info.append(f"blocking exists not checked (pure framework): {'yes' if n_unc > n_sb else 'NO'}, {blocking}")
        v.info.append(f"S_A = S_B not checked (pure framework): {'equal' if n_sa == n_sb else 'DIFFERENT'}, {detail}")

    if expected is not None:
        exp_unc, exp_sup = expected
        v.add("uncontrolled states = expected", n_unc == exp_unc, f"{n_unc}, expected {exp_unc}")
        v.add("supervisor states = expected", n_sa == exp_sup, f"{n_sa}, expected {exp_sup}")

    if reference_wmod is not None:
        ref = _model(Path(reference_wmod), algorithm)
        static = {n: a for n, a in gen.automata.items() if n not in constraint_names}
        diffs = compare_components(static, ref.automata)
        v.add("plants and precedences identical to the reference", not diffs, "; ".join(diffs))
        v.info.append(f"reference: {reference_wmod}, other components "
                      f"{[(n, len(a.states)) for n, a in ref.automata.items() if n not in static]}")
        v.add("uncontrolled states = reference", n_unc == ref.uncontrolled, f"{n_unc}, reference {ref.uncontrolled}")
        v.add("supervisor states = reference", n_sa == ref.s_a, f"{n_sa}, reference {ref.s_a}")
    return v
