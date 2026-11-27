"""@package campaign.generate
@brief Instance generator (spec §1): one candidate per (base, family, seed) and the acceptance checks 1-4 (and 6).

@details For a candidate ``NAME = <BASE>_<family>_s<seed>`` the folder ``<out>/<family>/NAME/`` receives
NAME.json (base instance + added cyclic tasks), NAME.constraints, NAME.wmod and NAME_generation_report.txt
(constraint framework), NAME_candidate_report.txt and ``pipeline/candidate.json``. Checks, in this order,
stopping at the first failure (spec §1.4):
1. framework: the file is accepted in default mode (MILP rules) and every automaton passes check 4.4
   (a done event is never disabled while its task runs); one event per XML edge;
2. size: uncontrolled system <= ``max_states`` states;
3. non-empty supervisor S_A;
4. blocking exists: uncontrolled states > states of S_A.
(Check 5, S_A = S_B with the synthesis NONBLOCKING, was removed on 28/10/2026: under the restrictions of the framework
S_A = S_B holds by construction, theoretical note, Theorem 1. Numbering of the checks unchanged.)
The only synthesis is NONBLOCKING_CONTROLLABLE (S_A); no supervisor is computed in Python. Files in ``pipeline/bdd/``:
- canonical invocation of the guards (``sct_milp.supremica_bdd.canonical``, MONOLITHICBDD): the counts of checks 2-4
  (intersected with the reachable states) and the guards of V2 (``NAME_cli.xls``, SHA-256 in the record, used by
  ``campaign.prepare``);
- after check 4, the JVM of the guard check (``check_guards`` with the V4 tasks, ``bdd_check_guards.js``): the same
  synthesis, the check of the guard file as written and the V4 check on the BDDs of S_A (SD / SS): CP, CP_H and the
  derived inequalities (NAME_derived_auto.txt in the folder, ``pipeline/NAME_derived.json``). V4 is not computed in
  the canonical run because any change to export_guards.js changes the text of the canonical guards.
Check 6 (V1 optimum > CP) needs Gurobi: it is left ``pending_milp`` and run by ``campaign.milp``.

Pilot mode (``--quota``): seeds 0, 1, 2, ... round robin over the bases and the families that still need
candidates, until every family has its quota of candidates that passed checks 1-4 (and were not rejected by
check 6 later), or ``--max-candidates`` candidates exist. Existing candidates are reused (resumable); a folder
without ``candidate.json`` is an interrupted candidate and is generated again.

Usage:
    python -m campaign.generate --out GEN --bases JACKSON MITCHELL ROSZIEG --quota forced=5 mixed=5
    python -m campaign.generate --out GEN --bases JACKSON --families forced --seeds 3      (single candidates)
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import shutil
import sys
import time
from pathlib import Path

from . import paths
from .patterns import FAMILIES, Candidate, NoCandidate, build_candidate, candidate_name
from .records import (CHECK_NAMES, CHECKS, ERROR, PASSED_1_TO_4, PENDING_MILP, REJECTED_GENERATION, PIPELINE_DIR,
                      read_candidate, write_candidate, write_json_atomic)

from automationSupremica import generate_instance  # noqa: E402
from sct_milp import procs  # noqa: E402
from sct_milp import supremica_bdd as sb  # noqa: E402
from sct_milp.io_instance import load_task_data  # noqa: E402
from sct_milp.io_wmod import parse_wmod  # noqa: E402
from sct_milp.preprocessing import build_system  # noqa: E402

DEFAULT_MAX_STATES = 200_000
DEFAULT_BDD_TIMEOUT = 600.0
GENERATOR_VERSION = 1


def load_base(name: str, salbp_dir: Path = paths.SALBP) -> dict:
    path = Path(salbp_dir) / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"base instance '{name}': {path} not found")
    return json.loads(path.read_text(encoding="utf-8"))


def _empty_checks() -> dict:
    return {k: {"check": CHECK_NAMES[k], "result": "not_run", "detail": None} for k in CHECKS}


def _record(cand: Candidate | None, base: str, family: str, seed: int) -> dict:
    return {
        "name": candidate_name(base, family, seed), "base": base, "family": family, "seed": seed,
        "generator_version": GENERATOR_VERSION,
        "patterns": [dataclasses.asdict(p) for p in cand.patterns] if cand else [],
        "cyclic_tasks": {p.cyclic_task: p.cyclic_duration for p in cand.patterns if p.cyclic_task} if cand else {},
        "checks": _empty_checks(), "status": None, "rejected_at": None,
        "states": {"uncontrolled": None, "S_A": None},
        "critical_path": cand.critical_path if cand else None,
        "derived_critical_path": None, "num_derived": None,
        "v1": None, "gap": None, "gap_closed_by_v4": None,
        "timing_s": {},
    }


def _fail(rec: dict, check: str, detail: str) -> dict:
    rec["checks"][check].update(result="failed", detail=detail)
    rec["status"], rec["rejected_at"] = f"rejected_check{check}", check
    return rec


def framework_check(cand: Candidate, folder: Path, rec: dict):
    """Candidate files in ``folder`` and check 1; returns (result of generate_instance, automata), or (None, None)
    with the rejection in ``rec``."""
    name = cand.name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(cand.data, indent=4), encoding="utf-8")
    (folder / f"{name}.constraints").write_text(cand.constraints_text(), encoding="utf-8")
    t0 = time.perf_counter()
    res = generate_instance(folder / f"{name}.json", folder / f"{name}.constraints", None)
    rec["timing_s"]["framework"] = time.perf_counter() - t0
    if res.status != "GENERATED":
        _fail(rec, "1", res.message.split("; report in")[0] + " (see NAME_generation_report.txt)")
        return None, None
    entries = res.report.entries
    bad = [f"{e.constraint.name}: {e.status}" for e in entries if e.status != "ACCEPTED"]
    bad += [f"{e.constraint.name}: check 4.4 {e.done_check.failure}" for e in entries
            if e.done_check is None or not e.done_check.ok]
    automata = parse_wmod(str(res.wmod_path))
    bad += [f"{n}: several events on one XML edge" for n, a in automata.items() if a.multi_label]
    if bad:
        _fail(rec, "1", "; ".join(bad))
        return None, None
    rec["checks"]["1"].update(result="passed", detail=f"{len(entries)} constraints ACCEPTED, check 4.4 PASSED")
    return res, automata


def evaluate(cand: Candidate, folder: Path, max_states: int = DEFAULT_MAX_STATES,
             bdd_timeout: float = DEFAULT_BDD_TIMEOUT) -> dict:
    """Write the candidate files in ``folder`` and run checks 1-4 (and the derivation); return the record.
    Checks 2-4, the guards and the V4 precedences come from the BDD synthesis NONBLOCKING_CONTROLLABLE of Supremica
    (canonical invocation of the guards, then the JVM of the guard check with V4)."""
    name = cand.name
    rec = _record(cand, cand.base, cand.family, cand.seed)
    res, automata = framework_check(cand, folder, rec)
    if res is None:
        return rec

    # 2.-4. the BDD synthesis NONBLOCKING_CONTROLLABLE of the candidate, canonical invocation of the guards
    # (sct_milp.supremica_bdd.canonical): counts of bdd_lib.js and guards of V2, no explicit supervisor
    t0 = time.perf_counter()
    bdd_dir = folder / PIPELINE_DIR / "bdd"
    try:
        r_a = sb.canonical(res.wmod_path, bdd_dir, timeout=bdd_timeout)
    except sb.BddError as exc:
        rec["status"] = ERROR
        rec["error"] = f"BDD synthesis: {exc}"
        return rec
    n_unc, n_a = int(r_a["uncontrolled_reachable_states"]), int(r_a["closed_loop_states"])
    rec["states"].update(uncontrolled=n_unc, S_A=n_a)
    rec["bdd"] = {"algorithm": r_a["algorithm"], "invocation": "canonical", "S_A": _bdd_summary(r_a)}
    if r_a["guards"] is not None:
        g = r_a["guards"]
        rec["guards"] = {"file": f"{PIPELINE_DIR}/bdd/{Path(g['xls']).name}", "sha256": g["sha256"], "rows": g["rows"],
                         "args": g["args"]}
    rec["timing_s"]["states"] = time.perf_counter() - t0
    if n_unc > max_states:
        return _fail(rec, "2", f"{n_unc} uncontrolled states > limit {max_states} (BDD count)")
    rec["checks"]["2"].update(result="passed", detail=f"{n_unc} states <= {max_states} (BDD count)")
    if n_a == 0:
        return _fail(rec, "3", "S_A is empty (BDD synthesis)")
    rec["checks"]["3"].update(result="passed", detail=f"|S_A| = {n_a} (BDD)")
    if not n_unc > n_a:
        return _fail(rec, "4", f"uncontrolled {n_unc} = |S_A| {n_a}: no blocking state (BDD counts)")
    rec["checks"]["4"].update(result="passed", detail=f"uncontrolled {n_unc} > |S_A| {n_a} (BDD counts)")
    rec["checks"]["6"].update(result="pending_milp", detail="V1 (strengthen 1, presolve default, seed 0, "
                                                            "WorkLimit GEN_CHECK6_WORK_LIMIT) to be run by campaign.milp")

    # V4 precedences: in the JVM of the guard check (bdd_check_guards.js: the same synthesis, the guard file as
    # written, SD / SS on the BDDs of S_A); CP, CP_H from the graph with the derived arcs
    t0 = time.perf_counter()
    try:
        task_data = load_task_data(folder / f"{name}.json")
        system = build_system(automata, task_data.durations)
        c = sb.check_guards(res.wmod_path, Path(r_a["guards"]["xls"]), bdd_dir / f"{name}_guard_check_bdd.json",
                            "MONOLITHICBDD", bdd_timeout, tasks=sb.v4_tasks(automata, system, task_data))
        rec["guards"]["bdd_check"] = {k: c["guard_check"].get(k) for k in ("ok", "closed_loop", "S_A", "blocking")}
        rec["guards"]["check_file"] = f"{PIPELINE_DIR}/bdd/{name}_guard_check_bdd.json"
        rec["bdd"]["guard_check_and_v4"] = {"wall_s": c["process"]["wall_s"], "peak_mem_mb": c["process"]["peak_mem_mb"],
                                            "closed_loop_states": c["closed_loop_states"]}
        d = sb.derivation(c, automata, system)
        sb.write_derived(folder, name, d, PIPELINE_DIR)
    except Exception as exc:
        rec["status"] = ERROR
        rec["error"] = f"derivation: {type(exc).__name__}: {exc}"
        return rec
    rec["timing_s"]["derivation"] = time.perf_counter() - t0
    if abs(d.critical_path - cand.critical_path) > 1e-9:
        rec["status"] = ERROR
        rec["error"] = f"critical path of sct_milp {d.critical_path} != generator {cand.critical_path}"
        return rec
    rec.update(derived_critical_path=d.derived_critical_path, num_derived=len(d.inequalities))
    rec["status"] = PENDING_MILP
    return rec


def _bdd_summary(r: dict) -> dict:
    keys = ("synthesis_type", "algorithm", "bdd_vars", "uncontrolled_reachable_states", "supremica_supervisor_states",
            "supervisor_and_reachable_states", "closed_loop_states", "closed_loop_blocking_states", "times_ms",
            "jvm_heap_peak_mb")
    return {k: r.get(k) for k in keys} | {"wall_s": r["process"]["wall_s"], "peak_mem_mb": r["process"]["peak_mem_mb"]}


def report_text(rec: dict) -> str:
    lines = [f"Candidate {rec['name']} (base {rec['base']}, family {rec['family']}, seed {rec['seed']})", "",
             f"status            : {rec['status']}"]
    if rec.get("error"):
        lines.append(f"error             : {rec['error']}")
    lines.append(f"critical path CP  : {rec['critical_path']}")
    lines.append(f"CP_H (derived)    : {rec['derived_critical_path']}  ({rec['num_derived']} derived inequalities)")
    s = rec["states"]
    lines.append(f"states            : uncontrolled {s['uncontrolled']}, S_A {s['S_A']}"
                 + (f", S_B {s['S_B']} (record before 28/10/2026)" if s.get("S_B") is not None else ""))
    if rec.get("v1"):
        v = rec["v1"]
        lines.append(f"V1 (check 6)      : {v.get('status')}, objective {v.get('objective')}, bound {v.get('bound')}")
        lines.append(f"gap = opt - CP    : {rec.get('gap')}, closed by V4 {rec.get('gap_closed_by_v4')}")
    if rec.get("acceptance"):
        lines.append(f"check 6 thresholds: {rec['acceptance']}")
    lines += ["", "patterns:"]
    for p in rec["patterns"]:
        if p.get("selection") == "low_delay":
            choice = (f"{'<=' if p['preferred'] else '>'} CP + max_delay, low-delay selection, "
                      f"min slack {p['min_slack']:g}")
        else:
            choice = "> CP" if p["preferred"] else "<= CP"
        lines.append(f"  {p['pattern']} {p['name']}: tasks {', '.join(p['tasks'])}, implied bound "
                     f"{p['implied_bound']:g} ({choice}), {p['n_candidates']} candidates"
                     + (f", cyclic task {p['cyclic_task']} D={p['cyclic_duration']}" if p.get("cyclic_task") else ""))
        lines.append(f"     {p['text']}")
    lines += ["", "acceptance checks:"]
    for k in CHECKS:
        c = rec["checks"][k]
        lines.append(f"  {k}. {c['check']}: {c['result']}" + (f" - {c['detail']}" if c["detail"] else ""))
    return "\n".join(lines) + "\n"


def make_candidate(base: str, family: str, seed: int, out: Path, max_states: int = DEFAULT_MAX_STATES,
                   salbp_dir: Path = paths.SALBP, mixed_policy: dict | None = None,
                   acceptance: dict | None = None, bdd_timeout: float = DEFAULT_BDD_TIMEOUT, evaluator=None) -> dict:
    """Generate and check one candidate, or return its existing record (resume).
    ``mixed_policy`` / ``acceptance``: campaign generator (generator version 2): selection of the forced pattern of
    the family mixed (``patterns.build_candidate``) and thresholds of check 6 (``milp.classify_check6``).
    ``evaluator(cand, folder)``: checks 1-4 other than ``evaluate`` (large graphs, ``campaign.large_gen``)."""
    name = candidate_name(base, family, seed)
    folder = Path(out) / family / name
    existing = read_candidate(folder)
    if existing is not None:
        return existing
    if folder.exists():                        # interrupted: no candidate.json, nothing of it is a result
        shutil.rmtree(folder)
    t0 = time.perf_counter()
    try:
        cand = build_candidate(base, load_base(base, salbp_dir), family, seed, mixed_policy)
    except NoCandidate as exc:
        rec = _record(None, base, family, seed)
        rec["status"], rec["error"] = REJECTED_GENERATION, str(exc)
    else:
        try:
            rec = evaluator(cand, folder) if evaluator else evaluate(cand, folder, max_states, bdd_timeout)
        except Exception as exc:
            rec = _record(cand, base, family, seed)
            rec["status"], rec["error"] = ERROR, f"{type(exc).__name__}: {exc}"
    rec["max_states"] = max_states
    if mixed_policy is not None or acceptance is not None:
        rec["generator_version"] = 2
        rec["mixed_policy"] = mixed_policy
        rec["acceptance"] = acceptance
    rec["timing_s"]["total"] = time.perf_counter() - t0
    procs.check()                              # terminating: no record, the candidate is redone at the next start
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}_candidate_report.txt").write_text(report_text(rec), encoding="utf-8")
    write_candidate(folder, rec)
    return read_candidate(folder)


def run_pilot(out: Path, bases: list[str], quota: dict[str, int], max_candidates: int,
              max_states: int = DEFAULT_MAX_STATES, echo=print, salbp_dir: Path = paths.SALBP) -> list[dict]:
    """Candidates until every family of ``quota`` has that many that passed checks 1-4, or ``max_candidates``."""
    records: list[dict] = []
    ok = {f: 0 for f in quota}
    seed = 0
    while len(records) < max_candidates and any(ok[f] < quota[f] for f in quota):
        for base in bases:
            for family in quota:
                if ok[family] >= quota[family] or len(records) >= max_candidates:
                    continue
                rec = make_candidate(base, family, seed, out, max_states, salbp_dir)
                records.append(rec)
                passed = rec["status"] in PASSED_1_TO_4 and rec["status"] != "rejected_check6"
                ok[family] += passed
                echo(f"[{len(records):>3}] {rec['name']:<28} {rec['status']:<20} "
                     f"CP {rec['critical_path']}  CP_H {rec['derived_critical_path']}  "
                     f"states {rec['states']['uncontrolled']}/{rec['states']['S_A']}"
                     + (f"  {rec['checks'][rec['rejected_at']]['detail']}" if rec.get("rejected_at") else "")
                     + (f"  {rec.get('error')}" if rec.get("error") else ""))
        seed += 1
    echo(f"candidates {len(records)}; passed checks 1-4: " + ", ".join(f"{f} {ok[f]}/{quota[f]}" for f in quota))
    return records


def _quota(items: list[str]) -> dict[str, int]:
    out = {}
    for item in items:
        family, _, n = item.partition("=")
        if family not in FAMILIES or not n.isdigit():
            raise argparse.ArgumentTypeError(f"--quota: expected <family>=<n> with family in {FAMILIES}, found {item!r}")
        out[family] = int(n)
    return out


def main(argv: list[str] | None = None) -> int:
    from .summary import write_summary
    ap = argparse.ArgumentParser(description="Instance generator and acceptance checks 1-4 (spec §1)")
    ap.add_argument("--out", type=Path, default=paths.DEFAULT_GEN, help="GEN folder (default CAMPAIGN/GEN)")
    ap.add_argument("--bases", nargs="+", required=True, help="base instances (instances/salbp/NAME.json)")
    ap.add_argument("--quota", nargs="+", help="pilot mode: <family>=<n> ..., e.g. forced=5 mixed=5")
    ap.add_argument("--max-candidates", type=int, default=100)
    ap.add_argument("--families", nargs="+", choices=FAMILIES, help="single mode: families")
    ap.add_argument("--seeds", nargs="+", type=int, help="single mode: seeds")
    ap.add_argument("--max-states", type=int, default=DEFAULT_MAX_STATES)
    a = ap.parse_args(argv)
    if a.quota:
        run_pilot(a.out, a.bases, _quota(a.quota), a.max_candidates, a.max_states)
    else:
        if not (a.families and a.seeds is not None):
            ap.error("without --quota, --families and --seeds are required")
        for base in a.bases:
            for family in a.families:
                for seed in a.seeds:
                    rec = make_candidate(base, family, seed, a.out, a.max_states)
                    print(f"{rec['name']:<28} {rec['status']}")
    write_summary(a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
