"""@package campaign.large_gen
@brief Instances on the graphs with 45-70 tasks (run_generator_large.py): same patterns, families and checks as the
campaign generator (``campaign.campaign_gen``), with another synthesis. No campaign run is made here.

@details Differences from the campaign generator:
- **checks 2-4 and V4**: one run of export_guards.js with PARTITIONBDD, without guards, with the V4 check on the BDDs of
  the same supervisor (``pipeline/bdd_partition/``), timeout LARGE_BDD_TIMEOUT (1200 s), JVM -Xss / -Xmx LARGE_JAVA_XSS /
  LARGE_JAVA_XMX (1g, 8g). CP_D is ``derived_critical_path`` of the record (CP_H in the older code);
- **check 2**: there is no limit on the states (it was for the explicit synthesis). What is left of it is the synthesis
  itself: a run that does not finish (timeout, out of memory, stack overflow) is ``rejected_check2``, ``synthesis_failure``
  in the record says why;
- **check 6**: as in the campaign (V1, WorkLimit GEN_CHECK6_WORK_LIMIT, thresholds GEN_MIN_GAP / GEN_MIN_CHOICE_GAP), but
  a ``hard`` instance counts in the quota and there is no ``hard_extra``. In the family mixed a hard instance with an
  incumbent also records ``choice_gap_estimate`` = incumbent - CP_D;
- **guards of V2** (``prepare_large``): canonical invocation with MONOLITHICBDD, timeout LARGE_BDD_TIMEOUT; if it does not
  finish, the same arguments with PARTITIONBDD. ``guard_algorithm`` and ``attempts`` in ``prep.json`` record which one made the
  guards. Then the guard check on the BDDs (PARTITIONBDD) and the reader of V2 (limit V2_MAX_DNF_TERMS, 1000);
- **supervisors of V3**: as in the campaign (``prepare.supervisors_step``, the CLI keeps its -Xmx2g), timeout LARGE_CLI_TIMEOUT.

Loop: for every base in order, the seeds 0, 1, ... for ``forced`` and ``mixed`` in turn, until each family has ``per_family``
instances (accepted or hard) or the base has ``max_candidates`` candidates. Resumable and stoppable as the campaign
generator: records, check 6 runs and ``prep.json`` are reused; ``<root>/STOP``; ``<root>/run.lock``.
"""

from __future__ import annotations

import dataclasses
import time
from functools import partial
from pathlib import Path

from . import paths  # noqa: F401  (sys.path for sct_milp and the framework)
from .campaign_gen import DONE_FILE, FAMILIES, STOP_FILE, Progress, _folder, _now, _v1_text, run_check6, write_lists
from .config import GeneratorConfig, read_cfg
from .generate import _bdd_summary, _fail, _record, framework_check, make_candidate, report_text
from .milp import OutputLock
from .patterns import Candidate, candidate_name
from .prepare import guards_step, supervisors_step
from .records import (ACCEPTED, ERROR, HARD, PENDING_MILP, PIPELINE_DIR, prep_path, read_candidate, read_json,
                      write_candidate, write_json_atomic)

from sct_milp import supremica_bdd as sb  # noqa: E402
from sct_milp.io_instance import _instance_files, load_task_data  # noqa: E402
from sct_milp.preprocessing import build_system  # noqa: E402

BASES = ("KILBRID", "HAHN", "WARNECKE", "TONGE70")
MAX_CANDIDATES = {"TONGE70": 5}          # the other bases: --max-per-base
CHECK_2 = "synthesis finishes within the timeout (no limit on the states)"
GUARD_ALGORITHMS = ("MONOLITHICBDD", "PARTITIONBDD")
SYNTHESIS_ALGORITHM = "PARTITIONBDD"


@dataclasses.dataclass(frozen=True)
class LargeConfig:
    bdd_timeout: float = 1200.0
    cli_timeout: float = 1200.0
    java_xss: str = "1g"
    java_xmx: str = "8g"

    @classmethod
    def from_cfg(cls, path: Path = paths.CONFIG) -> "LargeConfig":
        cfg = read_cfg(path)
        return cls(bdd_timeout=float(cfg.get("LARGE_BDD_TIMEOUT", cls.bdd_timeout)),
                   cli_timeout=float(cfg.get("LARGE_CLI_TIMEOUT", cls.cli_timeout)),
                   java_xss=cfg.get("LARGE_JAVA_XSS", cls.java_xss), java_xmx=cfg.get("LARGE_JAVA_XMX", cls.java_xmx))

    def apply_jvm(self) -> None:
        # same heap on the retry: a run out of memory at this heap is not run again
        sb.JVM_OVERRIDES.update(BDD_JAVA_XMX=self.java_xmx, BDD_JAVA_XMX_RETRY=self.java_xmx,
                                BDD_JAVA_XSS=self.java_xss)


def failure_kind(exc: Exception, console: Path | None = None) -> str:
    """Why a BDD run did not finish: timeout, out_of_memory, stack_overflow or error."""
    text = str(exc)
    if console is not None and console.is_file():
        text += console.read_text(encoding="utf-8", errors="replace")
    if "timeout after" in text or "(timeout)" in text:
        return "timeout"
    if "OutOfMemoryError" in text:
        return "out_of_memory"
    if "StackOverflowError" in text:
        return "stack_overflow"
    return "error"


def evaluate_large(cand: Candidate, folder: Path, lc: LargeConfig) -> dict:
    """Check 1, then checks 2-4 and V4 from one PARTITIONBDD run (module documentation); returns the record."""
    name = cand.name
    rec = _record(cand, cand.base, cand.family, cand.seed)
    rec["checks"]["2"]["check"] = CHECK_2
    res, automata = framework_check(cand, folder, rec)
    if res is None:
        return rec
    t0 = time.perf_counter()
    out = folder / PIPELINE_DIR / "bdd_partition"
    task_data = load_task_data(folder / f"{name}.json")
    system = build_system(automata, task_data.durations)
    try:
        r = sb.synthesis(res.wmod_path, out, sb.S_A, SYNTHESIS_ALGORITHM, guards=False, check_guards=False,
                         tasks=sb.v4_tasks(automata, system, task_data), timeout=lc.bdd_timeout)
    except sb.BddError as exc:
        wall = time.perf_counter() - t0
        rec["timing_s"]["synthesis"] = wall
        kind = failure_kind(exc, out / f"{name}_cli_console.txt")
        rec["bdd"] = {"algorithm": SYNTHESIS_ALGORITHM, "failure": kind}
        if kind == "error":
            rec["status"], rec["error"] = ERROR, f"BDD synthesis: {exc}"
            return rec
        rec["synthesis_failure"] = kind
        return _fail(rec, "2", f"{SYNTHESIS_ALGORITHM}: {kind} after {wall:.0f} s (limit {lc.bdd_timeout:g} s, "
                               f"-Xss{lc.java_xss} -Xmx{lc.java_xmx})")
    rec["timing_s"]["synthesis"] = time.perf_counter() - t0
    n_unc, n_a = int(r["uncontrolled_reachable_states"]), int(r["closed_loop_states"])
    rec["states"].update(uncontrolled=n_unc, S_A=n_a)
    rec["bdd"] = {"algorithm": SYNTHESIS_ALGORITHM, "S_A": _bdd_summary(r)}
    rec["checks"]["2"].update(result="passed", detail=f"finished in {rec['timing_s']['synthesis']:.0f} s "
                                                      f"(limit {lc.bdd_timeout:g} s), {n_unc} uncontrolled states")
    if n_a == 0:
        return _fail(rec, "3", "S_A is empty (BDD synthesis)")
    rec["checks"]["3"].update(result="passed", detail=f"|S_A| = {n_a} (BDD)")
    if not n_unc > n_a:
        return _fail(rec, "4", f"uncontrolled {n_unc} = |S_A| {n_a}: no blocking state (BDD counts)")
    rec["checks"]["4"].update(result="passed", detail=f"uncontrolled {n_unc} > |S_A| {n_a} (BDD counts)")
    rec["checks"]["6"].update(result="pending_milp", detail="V1 (strengthen 1, presolve default, seed 0) to be run")
    try:
        d = sb.derivation(r, automata, system)
        sb.write_derived(folder, name, d, PIPELINE_DIR)
    except Exception as exc:
        rec["status"], rec["error"] = ERROR, f"derivation: {type(exc).__name__}: {exc}"
        return rec
    if abs(d.critical_path - cand.critical_path) > 1e-9:
        rec["status"] = ERROR
        rec["error"] = f"critical path of sct_milp {d.critical_path} != generator {cand.critical_path}"
        return rec
    rec.update(derived_critical_path=d.derived_critical_path, num_derived=len(d.inequalities))
    rec["status"] = PENDING_MILP
    return rec


def apply_large_check6(folder: Path, rec: dict) -> dict:
    """Family mixed, V1 not closed: incumbent - CP_D as the estimate of the gap due to the choice."""
    inc = (rec.get("v1") or {}).get("objective")
    if rec["family"] == "mixed" and rec["status"] == HARD and inc is not None and rec["derived_critical_path"] is not None:
        rec["choice_gap_estimate"] = inc - rec["derived_critical_path"]
        write_candidate(folder, rec)
    return rec


def guards_attempts(wmod: Path, bdd: Path, timeout: float, generate=None) -> tuple[dict | None, list[dict]]:
    """MONOLITHICBDD, then PARTITIONBDD if it does not finish; returns (guards of the first that finished, attempts)."""
    generate = generate or sb.generate_guards
    attempts = []
    for alg in GUARD_ALGORITHMS:
        out_dir = bdd / alg
        t0 = time.perf_counter()
        try:
            g = generate(wmod, out_dir, timeout, alg)
        except sb.BddError as exc:
            attempts.append({"algorithm": alg, "finished": False, "wall_s": time.perf_counter() - t0,
                             "failure": failure_kind(exc, out_dir / f"{wmod.stem}_cli_console.txt"),
                             "detail": str(exc)[:500]})
            continue
        attempts.append({"algorithm": alg, "finished": True, "wall_s": time.perf_counter() - t0,
                         "peak_mem_mb": g["process"].get("peak_mem_mb"), "rows": g["rows"], "sha256": g["sha256"]})
        return g, attempts
    return None, attempts


def prepare_large(folder: Path, lc: LargeConfig, generate=None) -> dict | None:
    """Guards and supervisors of one accepted / hard candidate; ``pipeline/prep.json`` written last (resumable)."""
    folder = Path(folder)
    rec = read_candidate(folder)
    if rec is None or rec["status"] not in (ACCEPTED, HARD):
        return None
    done = read_json(prep_path(folder))
    if done is not None:
        return done
    name = rec["name"]
    wmod = folder / f"{name}.wmod"
    cli = folder / PIPELINE_DIR / "cli"
    cli.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    g, attempts = guards_attempts(wmod, folder / PIPELINE_DIR / "bdd", lc.bdd_timeout, generate)
    if g is None:
        grd = {"ok": False, "detail": "guards: " + "; ".join(f"{a['algorithm']} {a['failure']}" for a in attempts)}
    else:
        alg = attempts[-1]["algorithm"]
        grd = guards_step(folder, name, cli, lc.bdd_timeout, SYNTHESIS_ALGORITHM, generated=g)
        grd["source"] = f"canonical arguments with {alg} (export_guards.js, NONBLOCKING_CONTROLLABLE)"
        grd["guard_algorithm"] = alg
    grd["attempts"] = attempts
    s_a = int(rec["states"]["S_A"])
    sup = supervisors_step(folder, name, cli, lc.cli_timeout, s_a, SYNTHESIS_ALGORITHM)
    log = cli / f"{name}_comp_cli_synthesis_log.txt"
    if not sup["ok"] and log.is_file():
        sup["cli_log_tail"] = log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
    write_json_atomic(folder / PIPELINE_DIR / f"{name}_states.json", {
        "source": f"Supremica BDD synthesis ({SYNTHESIS_ALGORITHM}), counts of tools/guards_cli/bdd_lib.js",
        "uncontrolled_states": rec["states"]["uncontrolled"], "supervisor_states": s_a,
        "comp_closed_loop_states": sup.get("closed_loop"), "comp_blocking_states": sup.get("blocking")})
    prep = {"name": name, "algorithm": SYNTHESIS_ALGORITHM, "supervisors": sup, "guards": grd,
            "excluded": {"V2": None if grd["ok"] else f"guards: {grd['detail']}",
                         "V3": None if sup["ok"] else f"supervisors: {sup['detail']}"},
            "layout_error": _instance_files(folder).error, "seconds": time.perf_counter() - t0,
            "finished": time.strftime("%Y-%m-%dT%H:%M:%S")}
    write_json_atomic(prep_path(folder), prep)
    from .guards_manifest import write_manifest
    write_manifest(folder.parent.parent)
    return prep


def _one(root: Path, base: str, family: str, seed: int, cfg: GeneratorConfig, lc: LargeConfig, log, runner,
         prepare_fn) -> dict:
    name = candidate_name(base, family, seed)
    folder = _folder(root, name, family)
    fresh = read_candidate(folder) is None
    t0 = time.perf_counter()
    try:
        rec = make_candidate(base, family, seed, root, None, mixed_policy=cfg.mixed_policy(),
                             acceptance=cfg.acceptance(family), evaluator=partial(evaluate_large, lc=lc))
    except Exception as exc:                                     # never stop the whole generation
        log(f"{name:<28} ERROR in generation: {type(exc).__name__}: {exc}")
        return {"status": ERROR}
    if fresh:
        detail = rec["checks"][rec["rejected_at"]]["detail"] if rec.get("rejected_at") else (rec.get("error") or "")
        log(f"{name:<28} checks 1-4: {rec['status']:<20} CP {rec['critical_path']} CP_D {rec['derived_critical_path']} "
            f"states {rec['states']['uncontrolled']}/{rec['states']['S_A']} ({time.perf_counter() - t0:.1f} s) {detail}")
    if rec["status"] == PENDING_MILP:
        try:
            rec = apply_large_check6(folder, run_check6(root, rec, cfg, runner))
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log(f"{name:<28} ERROR in check 6: {type(exc).__name__}: {exc}")
            return rec
        (folder / f"{name}_candidate_report.txt").write_text(report_text(rec), encoding="utf-8")
        log(f"{name:<28} check 6: {rec['status']:<16} {_v1_text(rec)}; {rec['checks']['6']['detail']}")
        write_lists(root)
    if rec["status"] in (ACCEPTED, HARD) and read_json(prep_path(folder)) is None:
        try:
            prep = prepare_fn(folder, lc)
        except Exception as exc:
            log(f"{name:<28} ERROR in CLI steps: {type(exc).__name__}: {exc}")
            return rec
        s, g = prep["supervisors"], prep["guards"]
        log(f"{name:<28} guards {'PASS' if g['ok'] else 'FAIL'} ({g.get('guard_algorithm')}; {g['detail']}); "
            f"supervisors {'PASS' if s['ok'] else 'FAIL'} ({s['detail']})"
            + (f"; LAYOUT ERROR {prep['layout_error']}" if prep.get("layout_error") else ""))
        write_lists(root)
    return rec


def generate_large(root: Path, bases: list[str], cfg: GeneratorConfig, lc: LargeConfig, per_family: int = 2,
                   max_per_base: int = 60, max_candidates: dict[str, int] | None = None, progress: Progress | None = None,
                   runner=None, prepare_fn=None) -> dict:
    """The loop of the module documentation. Returns {"stopped": bool, "bases": {base: per-base outcome}}."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    log = progress or Progress(None)
    limits = MAX_CANDIDATES if max_candidates is None else max_candidates
    prepare_fn = prepare_fn or prepare_large
    lc.apply_jvm()
    (root / STOP_FILE).unlink(missing_ok=True)
    (root / DONE_FILE).unlink(missing_ok=True)
    out: dict = {"stopped": False, "bases": {}}
    with OutputLock(root):
        log(f"START bases {' '.join(bases)}; per family {per_family} (accepted or hard), max candidates "
            f"{max_per_base} per base, {limits}; {lc}; check 6 WorkLimit {cfg.check6_work_limit:g}, min_gap {cfg.min_gap:g}, "
            f"min_choice_gap {cfg.min_choice_gap:g}")
        for base in bases:
            kept = {f: 0 for f in FAMILIES}
            n, seed = 0, 0
            limit = limits.get(base, max_per_base)
            while n < limit and any(kept[f] < per_family for f in FAMILIES):
                for family in FAMILIES:
                    if kept[family] >= per_family or n >= limit:
                        continue
                    if (root / STOP_FILE).is_file():
                        out["stopped"] = True
                        break
                    n += 1
                    rec = _one(root, base, family, seed, cfg, lc, log, runner, prepare_fn)
                    kept[family] += rec["status"] in (ACCEPTED, HARD)
                if out["stopped"]:
                    break
                seed += 1
            if out["stopped"]:
                log("STOP file found: stopped (run the same command again to resume)")
                break
            out["bases"][base] = {"candidates": n, **kept}
            log(f"BASE {base} done: {n} candidates; kept forced {kept['forced']}, mixed {kept['mixed']}"
                + ("" if all(kept[f] >= per_family for f in FAMILIES) else f"; quota NOT reached within {limit} candidates"))
        write_lists(root)
        if not out["stopped"]:
            write_json_atomic(root / DONE_FILE, {"finished": _now(), "bases": bases})
            log("DONE")
    return out
