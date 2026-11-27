"""@package campaign.milp
@brief Check 6 and the campaign runs V1-V4 (spec §1.4.6, §2.5, §2.6): the only module that needs Gurobi.

@details Input: a folder of candidates (``GEN``, a family folder or one candidate folder) produced by
``campaign.generate`` and ``campaign.prepare``. Two phases, both resumable:

**Check 6** for every candidate in ``pending_milp``: V1 with strengthen 1, presolve default, seed 0, Threads 1,
WorkLimit ``--check6-work-limit`` (800), no TimeLimit. OPTIMAL and validated: ``accepted`` if the optimum
exceeds CP, ``rejected_check6`` otherwise; not optimal within the limit: ``hard`` (kept, incumbent and bound
recorded); anything else: ``error_check6``. The candidate record gets the V1 result, gap = optimum - CP and the
fraction of the gap closed by V4, (CP_H - CP) / (optimum - CP). Run files in ``NAME/pipeline/check6/``.

**Runs** of every ``accepted`` / ``hard`` candidate that has ``pipeline/prep.json``: variants x presolve x seeds,
strengthen and WorkLimit as configured, TimeLimit large (the WorkLimit decides).
Every run is validated by ``sct_milp.validator`` (in ``sct_milp.batch.run_variant``); the optimum of V2/V3/V4
(and of V1 itself) is compared with the V1 optimum of the instance (check 6 run, else the V1 runs).
A variant excluded by ``campaign.prepare`` (guards or supervisors failing their check) gets one row
``EXCLUDED`` per run with the reason. One CSV per family, ``<out>/results_<family>.csv``, one row per run;
the run JSON and the Gurobi log are in ``<out>/<family>/NAME/strengthen<S>_presolve<P>/``.

**Processes.** Every run (check 6 included) is a separate process (``campaign.worker``): the CSV gets its wall
time (``wall_s``, process start to end, instance preparation included) and its peak memory (``peak_mem_mb``,
peak working set of the process). ``--workers N`` runs N processes at a time, each with Threads = 1 (``--threads``
must stay 1 with N > 1), so the Work of a run does not depend on N. Only this process writes the CSV files.

**Batches.** ``--batch NAME`` runs only the runs of one batch, declared in a JSON file (``--batches``, default
``<root>/batches.json``)::

    {"batches": {"night1": {"instances": ["JACKSON_*", "MITCHELL_forced_s0"], "seeds": [0, 1, 2, 3, 4],
                            "presolve": ["default", 0], "variants": ["V1", "V2", "V3", "V4"]}, ...}}

``instances`` / ``families`` (shell patterns) select the candidates, ``seeds`` / ``presolve`` / ``variants`` replace
the values of the command line; a missing key means "all candidates" or "the command-line value".

**Stop and resume.** A run already in the CSV is skipped; a run whose JSON exists but whose row is missing
(interruption between the two) is recovered from the JSON. The run JSON is written atomically at the end of the
run, so a run stopped midway is simply run again. To stop: Ctrl+C (the running runs are lost, the finished ones
are kept), or create the file ``<out>/STOP`` (no new run is started, the running ones finish; the file is removed
by the next start). ``<out>/run.lock`` prevents two runs of this script on the same output folder.
``--status`` prints, per batch, how many runs are finished, running (``<out>/running/``) and missing.
``--progress-log FILE`` appends one line per finished run.

``<out>/campaign_config.json`` fixes strengthen, WorkLimit, TimeLimit and threads of an output folder: a
different setting is refused (use another ``--out``).

Usage:
    python -m campaign.milp --root GEN [--out GEN/results] [--seeds 0 1 2 3 4] [--presolve default 0]
                            [--work-limit 1500] [--variants V1 V2 V3 V4] [--workers N] [--batch NAME]
                            [--batches FILE] [--progress-log FILE] [--only-check6] [--dry-run] [--status]
                            [--check6-work-limit 800]
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import fnmatch
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from . import guards_manifest, paths, worker
from .records import (ACCEPTED, HARD, PENDING_MILP, PIPELINE_DIR, RUNNABLE, append_csv_row,
                      iter_candidate_folders, prep_path, read_candidate, read_csv, read_json, write_candidate,
                      write_json_atomic)

TOL = 1e-4
CHECK6_DEFAULTS = {"work_limit": 800.0, "time_limit": None, "threads": 1, "strengthen": True, "presolve": -1, "seed": 0}
RUN_COLUMNS = [
    "instance", "family", "base", "variant", "strengthen", "presolve", "seed", "status", "objective", "bound",
    "mip_gap", "root_relaxation_bound", "root_bound_after_cuts", "lp_bound", "work_units", "node_count",
    "simplex_iters", "runtime_s", "wall_s", "peak_mem_mb", "num_vars", "num_bin_vars", "num_constrs",
    "num_derived_constrs", "critical_path", "derived_critical_path", "validation_ok", "validation_error",
    "optimum_check", "v1_reference", "work_limit", "time_limit", "threads", "wmod_sha256", "guards_sha256",
    "error_type", "error_message",
    # added on 02/11/2026 (GEN_LARGE): an older CSV keeps its own columns (records.append_csv_row)
    "guard_algorithm", "abs_gap", "root_bound_last", "first_sol_obj", "first_sol_time_s", "first_sol_work",
    "best_sol_time_s", "best_sol_work", "optimal_proof_work",
    # added on 26/11/2026: wall times of the phases of the run (lp_s: spent on the LP relaxation in THIS run, 0 when
    # the shared one is used; lp_once_s: the single computation of the (instance, variant))
    "prepare_s", "build_s", "lp_s", "mip_s", "validation_s", "lp_source", "lp_once_s",
]
FIXED_SETTINGS = ("strengthen", "work_limit", "time_limit", "threads", "mip_gap", "cuts", "heuristics",
                  "integrality_focus")
STOP_FILE = "STOP"
LOCK_FILE = "run.lock"
RUNNING_DIR = "running"
DEFAULT_BATCHES = "batches.json"
BATCH_KEYS = {"instances", "families", "seeds", "presolve", "variants", "description", "parts"}
PART_KEYS = {"instances", "families", "seeds"}
# exit codes of a worker stopped by Ctrl+C: its own code, STATUS_CONTROL_C_EXIT (Windows), SIGINT / SIGTERM (POSIX)
INTERRUPTED_CODES = {worker.EXIT_INTERRUPTED, 3221225786, -2, -15}
REFUSED = "REFUSED"                 # V2 run whose guard file does not match the manifest: not recorded
GUARD_VARIANTS = ("V2", "V5")       # variants that read the guards of V2 (V5 = V4 + V2): same hash check, same exclusion


def excluded_reason(excluded: dict, variant: str) -> str | None:
    """Why a variant is excluded by campaign.prepare (V5 follows the guards of V2)."""
    if variant == "V5":
        return excluded.get("V2") and f"V5 uses the guards of V2: {excluded['V2']}"
    if variant == "V6":
        return excluded.get("V3") and f"V6 uses the supervisors of V3: {excluded['V3']}"
    return excluded.get(variant)

Runner = Callable[..., "dict | None"]   # (folder, variant, seed, cfg, out_dir) -> run record, None if interrupted


def _presolve_label(p: int) -> str:
    return "default" if p == -1 else str(p)


def _presolve(text) -> int:
    return -1 if str(text) == "default" else int(text)


def _num(text: str | None) -> float | None:
    if text in (None, ""):
        return None
    return float(str(text).replace(",", "."))


def _config(**kw):
    from sct_milp.batch import load_batch_config
    return dataclasses.replace(load_batch_config(None), **kw)


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def pid_alive(pid: int) -> bool:
    if pid is None or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, int(pid))         # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return bool(ok) and code.value == 259                # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- one run = one process

def run_worker(spec: dict) -> subprocess.CompletedProcess:
    """``campaign.worker`` with ``spec`` on stdin, registered in ``sct_milp.procs`` (the pipeline can kill it; then
    ``procs.Interrupted`` is raised here and nothing is recorded)."""
    from sct_milp import procs
    cmd = [sys.executable, "-m", "campaign.worker"]
    p = procs.popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    cwd=str(paths.CAMPAIGN))
    try:
        out, err = p.communicate(input=json.dumps(spec))
    except BaseException:
        p.kill()
        p.communicate()
        raise
    finally:
        procs.done(p)
    procs.check_child(p.returncode)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def subprocess_runner(folder: Path, variant: str, seed: int, cfg, out_dir: Path,
                      lp_cache: Path | None = None) -> dict | None:
    """Run ``campaign.worker`` for one run and return its record; None if the worker was stopped by Ctrl+C.
    A worker that dies for another reason (e.g. out of memory) gives an ERROR record (not written as JSON)."""
    spec = worker.spec_for(folder, variant, seed, cfg, out_dir)
    if lp_cache is not None:
        spec["lp_cache"] = str(lp_cache)
    if variant in GUARD_VARIANTS:               # hash of the guard file expected by the manifest, checked again
        manifest = guards_manifest.load(Path(folder).parents[1]) or {}
        spec["expect_guards_sha256"] = (manifest.get(Path(folder).name) or {}).get("sha256")
    p = run_worker(spec)
    path = worker.run_file(out_dir, Path(folder).name, variant, seed)
    if p.returncode == 0 and path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    if p.returncode in INTERRUPTED_CODES:
        return None
    if p.returncode == worker.EXIT_REFUSED:
        return {"variant": variant, "seed": seed, "status": REFUSED,
                "error_message": (p.stdout or "").strip() or "guard file does not match the manifest"}
    tail = " | ".join((p.stderr or "").strip().splitlines()[-3:])
    return {"variant": variant, "seed": seed, "status": "ERROR", "error_type": "WorkerFailed",
            "error_message": f"worker exit code {p.returncode}: {tail}"}


def _process(r: dict) -> dict:
    return r.get("process") or {}


def _wall(r: dict) -> float | None:
    pr = _process(r)
    if pr.get("wall_s") is not None:
        return pr["wall_s"]
    if pr.get("prepare_s") is not None and pr.get("solve_wall_s") is not None:
        return pr["prepare_s"] + pr["solve_wall_s"]
    return None


@dataclasses.dataclass
class Job:
    kind: str                 # "check6" | "run"
    folder: Path
    rec: dict
    variant: str
    seed: int
    cfg: object               # sct_milp SolverConfig (presolve set)
    out_dir: Path             # folder of runs/ and logs/

    @property
    def presolve(self) -> str:
        return _presolve_label(self.cfg.presolve)

    @property
    def key(self) -> str:
        return f"{self.kind}_{self.rec['name']}_{self.variant}_P{self.presolve}_s{self.seed}"


class Executor:
    """Runs jobs one at a time or ``workers`` at a time; ``on_done(job, record)`` is called in this thread."""

    def __init__(self, out: Path, runner: Runner, workers: int = 1, echo=print):
        self.out, self.runner, self.workers, self.echo = Path(out), runner, max(1, int(workers)), echo
        self.interrupted = False

    def stop_requested(self) -> bool:
        return (self.out / STOP_FILE).is_file()

    def _task(self, job: Job):
        if self.stop_requested():
            return job, None, True
        marker = self.out / RUNNING_DIR / f"{job.key}.json"
        write_json_atomic(marker, {"pid": os.getpid(), "started": _now(), "instance": job.rec["name"],
                                   "variant": job.variant, "presolve": job.presolve, "seed": job.seed,
                                   "kind": job.kind})
        t0 = time.perf_counter()
        try:
            r = self.runner(job.folder, job.variant, job.seed, job.cfg, job.out_dir)
        finally:
            marker.unlink(missing_ok=True)
        if r is not None:
            r.setdefault("process", {})["wall_s"] = time.perf_counter() - t0
        return job, r, False

    def run(self, jobs: list[Job], on_done: Callable[[Job, dict], None]) -> None:
        if not jobs or self.interrupted:
            return
        try:
            if self.workers == 1:
                for job in jobs:
                    job, r, stopped = self._task(job)
                    if not self._handle(job, r, stopped, on_done):
                        break
            else:
                with ThreadPoolExecutor(self.workers) as ex:
                    futures = [ex.submit(self._task, j) for j in jobs]
                    try:
                        for f in as_completed(futures):
                            self._handle(*f.result(), on_done)
                    except KeyboardInterrupt:
                        ex.shutdown(wait=True, cancel_futures=True)
                        raise
        except KeyboardInterrupt:
            self.interrupted = True
            self.echo("interrupted (Ctrl+C): finished runs are kept, run the same command again to resume")

    def _handle(self, job: Job, r: dict | None, stopped: bool, on_done) -> bool:
        if stopped:
            if not self.interrupted:
                self.echo(f"STOP file found ({self.out / STOP_FILE}): no new run is started")
            self.interrupted = True
            return False
        if r is None:
            self.interrupted = True
            self.echo(f"  {job.key}: interrupted, not recorded")
            return False
        if r.get("status") == REFUSED:
            self.echo(f"  {job.key}: REFUSED, not recorded: {r.get('error_message')}")
            return True
        on_done(job, r)
        return True


def log_progress(path: Path | None, job: Job, status, objective, work, runtime, wall, peak, extra: str = "") -> None:
    if path is None:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    def f(x, d=1):
        return "-" if x is None or x == "" else (f"{x:.{d}f}" if isinstance(x, float) else str(x))

    line = (f"{_now()}  {job.kind:<6} {job.rec['name']:<24} {job.variant} P={job.presolve:<7} seed={job.seed:<2} "
            f"{str(status):<10} obj={f(objective, 0)} work={f(work, 3)} gurobi_s={f(runtime)} wall_s={f(wall)} "
            f"peak_mb={f(peak, 0)}{extra}\n")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


# --------------------------------------------------------------------------- check 6

def _gap_failure(value: float, cp: float, cp_h: float | None, min_gap: float | None,
                 min_choice_gap: float | None) -> tuple[str, str] | None:
    """Reason why ``value`` (optimum, or an incumbent: an upper bound of it) fails check 6, None if it does not."""
    if value - cp <= TOL:
        return "trivial", f"= CP {cp:g} (trivial)"
    if min_gap is not None and value - cp < min_gap - TOL:
        return "min_gap", f"- CP {cp:g} = {value - cp:g} < min_gap {min_gap:g}"
    if min_choice_gap is not None and cp_h is not None and value - cp_h < min_choice_gap - TOL:
        return "min_choice_gap", f"- CP_H {cp_h:g} = {value - cp_h:g} < min_choice_gap {min_choice_gap:g}"
    return None


def classify_check6(run: dict, cp: float, cp_h: float | None, min_gap: float | None = None,
                    min_choice_gap: float | None = None) -> dict:
    """
    @brief Candidate fields from the V1 run of check 6: status, check result, v1, gap, gap_closed_by_v4.
    @details Without thresholds (pilot): accepted if optimum > CP. With ``min_gap`` / ``min_choice_gap`` (campaign
             generator, stored in the candidate record as ``acceptance``): also optimum - CP >= min_gap and
             optimum - CP_H >= min_choice_gap. A V1 not optimal within the limit is ``hard``, unless its incumbent
             (>= optimum) already fails a threshold: then it is rejected (``check6_reason``).
    """
    sol = run.get("solution") or {}
    stats = sol.get("stats") or {}
    validation = (run.get("validation") or {}).get("ok")
    v1 = {"status": run.get("status"), "objective": sol.get("makespan"), "bound": stats.get("obj_bound"),
          "work": stats.get("work_units"), "runtime": stats.get("runtime"), "nodes": stats.get("node_count"),
          "wall_s": _wall(run), "peak_mem_mb": _process(run).get("peak_working_set_mb"),
          "validation_ok": validation, "error": run.get("error_message")}
    out = {"v1": v1, "gap": None, "gap_closed_by_v4": None, "check6_reason": None, "choice_gap": None}
    status = run.get("status")
    if status == "OPTIMAL" and validation is True:
        opt = sol["makespan"]
        gap = opt - cp
        out["gap"] = gap
        out["choice_gap"] = None if cp_h is None else opt - cp_h
        if gap > TOL:
            out["gap_closed_by_v4"] = None if cp_h is None else (cp_h - cp) / gap
        fail = _gap_failure(opt, cp, cp_h, min_gap, min_choice_gap)
        if fail is None:
            out.update(status=ACCEPTED, result="passed", detail=f"V1 optimum {opt:g} > CP {cp:g}"
                       + ("" if min_gap is None else f", gap {gap:g} >= min_gap {min_gap:g}")
                       + ("" if min_choice_gap is None or cp_h is None else
                          f", optimum - CP_H {opt - cp_h:g} >= min_choice_gap {min_choice_gap:g}"))
        else:
            out["check6_reason"] = fail[0]
            out.update(status="rejected_check6", result="failed", detail=f"V1 optimum {opt:g} {fail[1]}")
    elif status in ("TIME_LIMIT", "WORK_LIMIT"):
        inc, bnd = sol.get("makespan"), stats.get("obj_bound")
        if inc is not None:
            out["gap_upper"] = inc - cp
        if bnd is not None:
            out["gap_lower"] = bnd - cp
        fail = None if inc is None else _gap_failure(inc, cp, cp_h, min_gap, min_choice_gap)
        if fail is not None:
            out["check6_reason"] = fail[0]
            out.update(status="rejected_check6", result="failed",
                       detail=f"V1 not optimal within the limit, incumbent {inc:g} {fail[1]} (bound {bnd})")
        else:
            out.update(status=HARD, result="hard",
                       detail=f"V1 not optimal within the limit: incumbent {inc}, bound {bnd}")
            if min_gap is not None or min_choice_gap is not None:
                certain = bnd is not None and _gap_failure(bnd, cp, cp_h, min_gap, min_choice_gap) is None
                out["thresholds"] = "satisfied (by the bound)" if certain else "undetermined"
    else:
        why = "validation FAILED" if status == "OPTIMAL" else f"status {status}"
        out.update(status="error_check6", result="error", detail=f"V1 {why}: {run.get('error_message') or ''}".strip())
    return out


def check6_job(folder: Path, rec: dict, work_limit: float) -> Job:
    """V1 of check 6: deterministic limit (WorkLimit, Threads 1) and no TimeLimit."""
    cfg = _config(work_limit=work_limit, time_limit=None, threads=1, strengthen=True, presolve=-1)
    return Job("check6", Path(folder), rec, "V1", 0, cfg, Path(folder) / PIPELINE_DIR / "check6")


def apply_check6(folder: Path, rec: dict, run: dict) -> dict:
    acc = rec.get("acceptance") or {}
    res = classify_check6(run, rec["critical_path"], rec["derived_critical_path"], acc.get("min_gap"),
                          acc.get("min_choice_gap"))
    rec = dict(rec)
    rec["status"] = res.pop("status")
    rec["checks"]["6"].update(result=res.pop("result"), detail=res.pop("detail"))
    if rec["status"] == "rejected_check6":
        rec["rejected_at"] = "6"
    rec.update(res)
    write_candidate(folder, rec)
    return rec


def run_check6(folder: Path, rec: dict, work_limit: float, runner: Runner | None = None) -> dict:
    """Check 6 of one candidate, in this thread (``run_campaign`` uses the executor instead)."""
    job = check6_job(folder, rec, work_limit)
    run = (runner or subprocess_runner)(job.folder, "V1", 0, job.cfg, job.out_dir)
    if run is None:
        raise KeyboardInterrupt
    return apply_check6(folder, rec, run)


# --------------------------------------------------------------------------- runs

@dataclasses.dataclass
class Settings:
    variants: tuple[str, ...] = ("V1", "V2", "V3", "V4")
    presolve: tuple[int, ...] = (-1, 0)
    seeds: tuple[int, ...] = (0, 1, 2, 3, 4)
    strengthen: bool = True
    work_limit: float = 1500.0
    time_limit: float | None = 86400.0
    threads: int = 1

    def solver_config(self):
        return _config(strengthen=self.strengthen, work_limit=self.work_limit, time_limit=self.time_limit,
                       threads=self.threads)


def check_out_config(out: Path, cfg) -> None:
    """Fix the solver settings of an output folder; refuse a different setting."""
    fixed = {k: getattr(cfg, k) for k in FIXED_SETTINGS}
    path = Path(out) / "campaign_config.json"
    old = read_json(path)
    if old is None:
        write_json_atomic(path, fixed)
    elif old != json.loads(json.dumps(fixed)):
        raise SystemExit(f"'{out}' holds runs with settings {old}; this call uses {fixed}. "
                         f"Refused: choose another --out.")


def run_row(r: dict, rec: dict, cfg, v1_ref: float | None) -> dict:
    sol = r.get("solution") or {}
    stats = sol.get("stats") or {}
    validation = r.get("validation") or {}
    if stats.get("incumbents"):      # also for run JSONs written before the correction of 03/11/2026 (their best_sol_*
        from sct_milp.model_types import best_incumbent   # is the last report of the solver, at the end of the run)
        best = best_incumbent(stats["incumbents"])
        stats = {**stats, "best_sol_time_s": best[0], "best_sol_work": best[1]}
    row = {
        "instance": rec["name"], "family": rec["family"], "base": rec["base"], "variant": r.get("variant"),
        "strengthen": cfg.strengthen, "presolve": _presolve_label(cfg.presolve), "seed": r.get("seed"),
        "status": r.get("status"), "objective": sol.get("makespan"), "bound": stats.get("obj_bound"),
        "mip_gap": stats.get("mip_gap"), "root_relaxation_bound": stats.get("root_relaxation_bound"),
        "root_bound_after_cuts": stats.get("root_bound_after_cuts"), "lp_bound": stats.get("lp_bound"),
        "work_units": stats.get("work_units"), "node_count": stats.get("node_count"),
        "simplex_iters": stats.get("simplex_iters"), "runtime_s": stats.get("runtime"),
        "wall_s": _wall(r), "peak_mem_mb": _process(r).get("peak_working_set_mb"),
        "num_vars": stats.get("num_vars"), "num_bin_vars": stats.get("num_bin_vars"),
        "num_constrs": stats.get("num_constrs"), "num_derived_constrs": stats.get("num_derived_constrs"),
        "critical_path": rec["critical_path"], "derived_critical_path": rec["derived_critical_path"],
        "validation_ok": validation.get("ok"), "validation_error": (validation.get("errors") or [None])[0],
        "work_limit": cfg.work_limit, "time_limit": cfg.time_limit, "threads": cfg.threads,
        "wmod_sha256": r.get("wmod_sha256"), "guards_sha256": r.get("guards_sha256"),
        "error_type": r.get("error_type"), "error_message": r.get("error_message"), "v1_reference": v1_ref,
        **{k: stats.get(k) for k in ("abs_gap", "root_bound_last", "first_sol_obj", "first_sol_time_s",
                                     "first_sol_work", "best_sol_time_s", "best_sol_work")},
        "optimal_proof_work": stats.get("work_units") if r.get("status") == "OPTIMAL" else None,
        **{k: (r.get("timing") or {}).get(k) for k in ("prepare_s", "build_s", "lp_s", "mip_s", "validation_s")},
        "lp_source": stats.get("lp_source"), "lp_once_s": stats.get("lp_once_s"),
    }
    if r.get("status") == "OPTIMAL" and sol.get("makespan") is not None:
        row["optimum_check"] = ("n/a (no V1 optimum)" if v1_ref is None else
                                "equal" if abs(sol["makespan"] - v1_ref) <= TOL else "DIFFERENT")
    return row


def _key(instance, variant, strengthen, presolve, seed) -> tuple:
    return (str(instance), str(variant), "true" if strengthen in (True, "true") else "false", str(presolve), str(seed))


def run_sub(out: Path, family: str, name: str, strengthen: bool, presolve: int) -> Path:
    return Path(out) / family / name / f"strengthen{int(strengthen)}_presolve{_presolve_label(presolve)}"


def done_keys(out: Path) -> set[tuple]:
    keys = set()
    for csv_path in Path(out).glob("results_*.csv"):
        keys |= {_key(r["instance"], r["variant"], r["strengthen"], r["presolve"], r["seed"]) for r in read_csv(csv_path)}
    return keys


def v1_reference(rec: dict, out: Path) -> float | None:
    v1 = rec.get("v1") or {}
    if v1.get("status") == "OPTIMAL" and v1.get("validation_ok"):
        return v1.get("objective")
    opts = [_num(r["objective"]) for r in read_csv(Path(out) / f"results_{rec['family']}.csv")
            if r["instance"] == rec["name"] and r["variant"] == "V1" and r["status"] == "OPTIMAL"]
    return min(opts) if opts else None


class RunWriter:
    """Writes the CSV row (and the progress-log line) of every finished run; keeps the V1 reference per instance."""

    def __init__(self, out: Path, echo, progress_log: Path | None):
        self.out, self.echo, self.progress_log = Path(out), echo, progress_log
        self.v1_ref: dict[str, float | None] = {}
        self.n = 0

    def ref(self, rec: dict) -> float | None:
        if rec["name"] not in self.v1_ref:
            self.v1_ref[rec["name"]] = v1_reference(rec, self.out)
        return self.v1_ref[rec["name"]]

    def __call__(self, job: Job, r: dict, recovered: bool = False) -> None:
        rec = job.rec
        row = run_row(r, rec, job.cfg, self.ref(rec))
        row["guard_algorithm"] = ((read_json(prep_path(job.folder)) or {}).get("guards") or {}).get("guard_algorithm")
        if job.variant == "V1" and self.v1_ref.get(rec["name"]) is None and row["status"] == "OPTIMAL":
            self.v1_ref[rec["name"]] = row["objective"]
        append_csv_row(self.out / f"results_{rec['family']}.csv", RUN_COLUMNS, row)
        self.n += 1
        tag = " (recovered from JSON)" if recovered else ""
        log_progress(self.progress_log, job, row["status"], row["objective"], row["work_units"], row["runtime_s"],
                     row["wall_s"], row["peak_mem_mb"], tag)
        wall, peak = row["wall_s"], row["peak_mem_mb"]
        self.echo(f"  {rec['name']:<26} {job.variant} P={job.presolve:<7} seed={job.seed:<2} {row['status']:<10} "
                  f"obj={row['objective']} work={row['work_units']} "
                  f"wall={'-' if wall is None else f'{wall:.1f}'}s peak={'-' if peak is None else f'{peak:.0f}'}MB "
                  f"validation={row['validation_ok']} optimum={row.get('optimum_check')}{tag}"
                  + (f" [{row['error_message']}]" if row['error_message'] else ""))


def plan_instance(folder: Path, rec: dict, s: Settings, out: Path, done: set[tuple]) -> list[tuple[str, Job]]:
    """The missing runs of one candidate as (what, job): what = "excluded" | "recover" | "run"."""
    excluded = (read_json(prep_path(folder)) or {}).get("excluded") or {}
    base_cfg = s.solver_config()
    items = []
    for presolve in s.presolve:
        cfg = dataclasses.replace(base_cfg, presolve=presolve)
        sub = run_sub(out, rec["family"], rec["name"], s.strengthen, presolve)
        for seed in s.seeds:
            for variant in s.variants:
                if _key(rec["name"], variant, s.strengthen, _presolve_label(presolve), seed) in done:
                    continue
                job = Job("run", Path(folder), rec, variant, seed, cfg, sub)
                if excluded_reason(excluded, variant):
                    items.append(("excluded", job))
                elif worker.run_file(sub, rec["name"], variant, seed).is_file():
                    items.append(("recover", job))
                else:
                    items.append(("run", job))
    return items


# --------------------------------------------------------------------------- batches

def load_batches(path: Path) -> dict[str, dict]:
    data = read_json(path)
    if data is None:
        raise SystemExit(f"batch file '{path}' not found")
    batches = data.get("batches") if isinstance(data, dict) else None
    if not isinstance(batches, dict) or not batches:
        raise SystemExit(f"'{path}': expected {{\"batches\": {{NAME: {{...}}, ...}}}}")
    for name, b in batches.items():
        unknown = set(b) - BATCH_KEYS
        for part in b.get("parts", []):
            unknown |= {f"parts.{k}" for k in set(part) - PART_KEYS}
        if unknown:
            raise SystemExit(f"'{path}': batch '{name}' has unknown keys {sorted(unknown)}")
    return batches


def batch_settings(s: Settings, batch: dict | None) -> Settings:
    if not batch:
        return s
    kw = {}
    if "seeds" in batch:
        kw["seeds"] = tuple(int(x) for x in batch["seeds"])
    if "presolve" in batch:
        kw["presolve"] = tuple(_presolve(x) for x in batch["presolve"])
    if "variants" in batch:
        kw["variants"] = tuple(batch["variants"])
    return dataclasses.replace(s, **kw)


def batch_selects(batch: dict | None, name: str, family: str) -> bool:
    if not batch:
        return True
    if "instances" in batch and not any(fnmatch.fnmatchcase(name, p) for p in batch["instances"]):
        return False
    if "families" in batch and not any(fnmatch.fnmatchcase(family, p) for p in batch["families"]):
        return False
    return True


def instance_settings(s: Settings, batch: dict | None, name: str, family: str) -> Settings | None:
    """Settings of the runs of one instance in a batch, None if the batch does not contain it.
    A batch with ``parts`` (list of {instances, families, seeds}) contains the union of its parts; presolve and
    variants come from the batch itself."""
    if not batch:
        return s
    if "parts" not in batch:
        return batch_settings(s, batch) if batch_selects(batch, name, family) else None
    parts = [p for p in batch["parts"] if batch_selects(p, name, family)]
    if not parts:
        return None
    top = batch_settings(s, {k: v for k, v in batch.items() if k != "parts"})
    seeds = sorted({int(x) for p in parts for x in p.get("seeds", top.seeds)})
    return dataclasses.replace(top, seeds=tuple(seeds))


# --------------------------------------------------------------------------- campaign

class OutputLock:
    """``<out>/run.lock``: one run of this script per output folder (a lock left by a dead process is taken over)."""

    def __init__(self, out: Path):
        self.path = Path(out) / LOCK_FILE

    def __enter__(self):
        old = read_json(self.path)
        if old and old.get("pid") != os.getpid() and pid_alive(old.get("pid")):
            raise SystemExit(f"'{self.path.parent}' is in use by process {old['pid']} (started {old.get('started')}). "
                             f"Refused: wait for it or stop it (file {STOP_FILE}).")
        write_json_atomic(self.path, {"pid": os.getpid(), "started": _now()})
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def _clean_stale_markers(out: Path) -> None:
    for m in (Path(out) / RUNNING_DIR).glob("*.json"):
        m.unlink(missing_ok=True)


def run_campaign(root: Path, out: Path, s: Settings,
                 check6_work_limit: float = CHECK6_DEFAULTS["work_limit"], only_check6: bool = False,
                 families: list[str] | None = None, instances: list[str] | None = None,
                 runner: Runner | None = None, dry_run: bool = False, echo=print, workers: int = 1,
                 batch: dict | None = None, progress_log: Path | None = None) -> dict:
    from .summary import write_summary
    root, out = Path(root), Path(out)
    t0 = time.perf_counter()
    if workers > 1 and s.threads != 1:
        raise SystemExit("--workers > 1 needs --threads 1 (deterministic Work)")
    folders = [f for f in iter_candidate_folders(root) if (instances is None or f.name in instances)]
    stats = {"check6_run": 0, "runs": 0, "not_prepared": [], "interrupted": False}
    runner = runner or subprocess_runner

    def settings_of(rec):
        return instance_settings(s, batch, rec["name"], rec["family"])

    def selected(rec):
        return (rec is not None and not (families and rec["family"] not in families)
                and settings_of(rec) is not None)

    if dry_run:
        return _dry_run(folders, selected, settings_of, out, stats, echo)
    os.environ["SCT_PARALLEL_RUNS"] = str(workers)          # recorded by every worker (gurobi_final.parallel_runs)

    out.mkdir(parents=True, exist_ok=True)
    (out / STOP_FILE).unlink(missing_ok=True)
    with OutputLock(out):
        _clean_stale_markers(out)
        ex = Executor(out, runner, workers, echo)

        echo("== check 6 (V1 > CP)")
        jobs = []
        for folder in folders:
            rec = read_candidate(folder)
            if not selected(rec) or rec["status"] != PENDING_MILP:
                continue
            job = check6_job(folder, rec, check6_work_limit)
            path = worker.run_file(job.out_dir, rec["name"], "V1", 0)
            if path.is_file():                              # interrupted after the run, before the record
                _done_check6(job, json.loads(path.read_text(encoding="utf-8")), stats, echo, progress_log, " (recovered)")
            else:
                jobs.append(job)
        ex.run(jobs, lambda j, r: _done_check6(j, r, stats, echo, progress_log))
        write_summary(root, echo=lambda *_: None)
        if only_check6 or ex.interrupted:
            stats["interrupted"] = ex.interrupted
            return stats

        echo("== runs V1-V4")
        check_out_config(out, s.solver_config())
        writer = RunWriter(out, echo, progress_log)
        done = done_keys(out)
        manifest = guards_manifest.load(root)
        stats["refused_v2"] = []
        jobs = []
        for folder in folders:
            rec = read_candidate(folder)
            if not selected(rec) or rec["status"] not in RUNNABLE:
                continue
            prep_rec = read_json(prep_path(folder))
            if prep_rec is None or prep_rec.get("layout_error"):
                stats["not_prepared"].append(rec["name"])
                echo(f"  {rec['name']}: SKIPPED, " + ("not prepared (run campaign.prepare)" if prep_rec is None
                                                     else f"layout error {prep_rec['layout_error']}"))
                continue
            refusal = guards_manifest.check(manifest, folder, rec["name"])
            for what, job in plan_instance(folder, rec, settings_of(rec), out, done):
                if job.variant in GUARD_VARIANTS and refusal and what in ("run", "recover"):
                    stats["refused_v2"].append(job.key)      # not recorded: it stays missing
                    continue
                if what == "run":
                    jobs.append(job)
                elif what == "excluded":
                    writer(job, {"variant": job.variant, "seed": job.seed, "status": "EXCLUDED",
                                 "error_type": "Excluded",
                                 "error_message": excluded_reason(prep_rec["excluded"], job.variant)})
                else:
                    path = worker.run_file(job.out_dir, rec["name"], job.variant, job.seed)
                    writer(job, json.loads(path.read_text(encoding="utf-8")), recovered=True)
            if refusal:
                echo(f"  {rec['name']}: V2 REFUSED, {refusal} (runs not recorded)")
        if workers > 1:
            echo(f"  {len(jobs)} runs to do, {workers} at a time")
        ex.run(jobs, writer)
        stats["runs"] = writer.n
        stats["interrupted"] = ex.interrupted
    stats["seconds"] = time.perf_counter() - t0
    echo(f"done: check 6 on {stats['check6_run']} candidates, {stats['runs']} runs written, {stats['seconds']:.0f} s"
         + (" (stopped before the end: run the same command again to resume)" if ex.interrupted else "")
         + (f"; {len(stats['refused_v2'])} V2 runs REFUSED (guards hash)" if stats.get("refused_v2") else ""))
    return stats


def _done_check6(job: Job, run: dict, stats: dict, echo, progress_log, tag: str = "") -> None:
    rec = apply_check6(job.folder, job.rec, run)
    stats["check6_run"] += 1
    v1 = rec.get("v1") or {}
    log_progress(progress_log, job, v1.get("status"), v1.get("objective"), v1.get("work"), v1.get("runtime"),
                 v1.get("wall_s"), v1.get("peak_mem_mb"), f" -> {rec['status']} (CP {rec['critical_path']:g}){tag}")
    echo(f"  {rec['name']:<26} {rec['status']:<16} {rec['checks']['6']['detail']}"
         + (f", gap closed by V4 {rec['gap_closed_by_v4']:.3f}" if rec.get("gap_closed_by_v4") is not None else "")
         + tag)


def _dry_run(folders, selected, settings_of, out: Path, stats: dict, echo) -> dict:
    echo("== check 6 (V1 > CP)")
    for folder in folders:
        rec = read_candidate(folder)
        if selected(rec) and rec["status"] == PENDING_MILP:
            echo(f"  would run check 6 on {rec['name']}")
    echo("== runs V1-V4")
    done = done_keys(out)
    for folder in folders:
        rec = read_candidate(folder)
        if not selected(rec) or rec["status"] not in RUNNABLE + (PENDING_MILP,):
            continue
        prep_rec = read_json(prep_path(folder))
        if prep_rec is None or prep_rec.get("layout_error"):
            stats["not_prepared"].append(rec["name"])
            echo(f"  {rec['name']}: SKIPPED, not prepared")
            continue
        refusal = guards_manifest.check(guards_manifest.load(Path(folder).parents[1]), folder, rec["name"])
        for what, job in plan_instance(folder, rec, settings_of(rec), out, done):
            if job.variant in GUARD_VARIANTS and refusal and what != "excluded":
                stats.setdefault("refused_v2", []).append(job.key)
                echo(f"  would REFUSE {rec['name']} V2 presolve={job.presolve} seed={job.seed}: {refusal}")
                continue
            stats["runs"] += 1
            echo(f"  would run {rec['name']} {job.variant} presolve={job.presolve} seed={job.seed}"
                 + (f" -> EXCLUDED ({excluded_reason(prep_rec['excluded'], job.variant)})" if what == "excluded" else "")
                 + (" -> recovered from JSON" if what == "recover" else ""))
    echo(f"done: {stats['runs']} runs planned"
         + (f", {len(stats['refused_v2'])} V2 runs would be REFUSED (guards hash)" if stats.get("refused_v2") else ""))
    return stats


# --------------------------------------------------------------------------- status

def campaign_status(root: Path, out: Path, s: Settings, batches: dict[str, dict] | None,
                    families: list[str] | None = None, instances: list[str] | None = None) -> list[dict]:
    """Per batch (or for the whole campaign): check 6 done / pending, runs finished / running / missing."""
    root, out = Path(root), Path(out)
    records = [(f, read_candidate(f)) for f in iter_candidate_folders(root) if instances is None or f.name in instances]
    records = [(f, r) for f, r in records if r is not None and not (families and r["family"] not in families)]
    rows = {}
    for csv_path in out.glob("results_*.csv"):
        for r in read_csv(csv_path):
            rows[_key(r["instance"], r["variant"], r["strengthen"], r["presolve"], r["seed"])] = r["status"]
    lock = read_json(out / LOCK_FILE)
    alive = bool(lock) and pid_alive(lock.get("pid"))
    running = set()
    if alive:
        for m in (out / RUNNING_DIR).glob("*.json"):
            d = read_json(m) or {}
            running.add((d.get("kind"), d.get("instance"), d.get("variant"), str(d.get("presolve")), str(d.get("seed"))))
    result = []
    for bname, batch in ([(n, b) for n, b in batches.items()] if batches else [("(all)", None)]):
        c = Counter()
        statuses = Counter()
        for folder, rec in records:
            bs = instance_settings(s, batch, rec["name"], rec["family"])
            if bs is None:
                continue
            c["instances"] += 1
            if rec["status"] == PENDING_MILP:
                c["check6_pending"] += 1
                if ("check6", rec["name"], "V1", "default", "0") in running:
                    c["check6_running"] += 1
            elif rec["status"] in RUNNABLE:
                c["check6_done"] += 1
            else:
                c["not_runnable"] += 1
                continue
            for presolve in bs.presolve:
                sub = run_sub(out, rec["family"], rec["name"], bs.strengthen, presolve)
                for seed in bs.seeds:
                    for variant in bs.variants:
                        c["total"] += 1
                        k = _key(rec["name"], variant, bs.strengthen, _presolve_label(presolve), seed)
                        if k in rows:
                            c["finished"] += 1
                            statuses[rows[k]] += 1
                        elif ("run", rec["name"], variant, _presolve_label(presolve), str(seed)) in running:
                            c["running"] += 1
                        elif worker.run_file(sub, rec["name"], variant, seed).is_file():
                            c["finished"] += 1
                            statuses["(JSON, row on next start)"] += 1
                        else:
                            c["missing"] += 1
        result.append({"batch": bname, **{k: c[k] for k in ("instances", "check6_done", "check6_pending",
                                                              "check6_running", "not_runnable", "total", "finished",
                                                              "running", "missing")},
                       "statuses": dict(statuses), "active": alive, "lock": lock})
    return result


def print_status(status: list[dict], echo=print) -> None:
    lock = status[0]["lock"] if status else None
    if status and status[0]["active"]:
        echo(f"active: process {lock['pid']} started {lock.get('started')}")
    else:
        echo("active: none" + (" (stale lock)" if lock else ""))
    echo(f"{'batch':<16} {'inst.':>5} {'c6 done':>7} {'c6 todo':>7} {'runs':>6} {'finished':>8} {'running':>7} "
         f"{'missing':>7}  finished by status")
    for b in status:
        echo(f"{b['batch']:<16} {b['instances']:>5} {b['check6_done']:>7} {b['check6_pending']:>7} {b['total']:>6} "
             f"{b['finished']:>8} {b['running'] + b['check6_running']:>7} {b['missing']:>7}  "
             + ", ".join(f"{k} {v}" for k, v in sorted(b["statuses"].items())))
    if any(b["check6_pending"] for b in status):
        echo("note: runs of instances still waiting for check 6 are counted as missing (rejected ones will drop out)")


# --------------------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check 6 and campaign runs V1-V4 (needs Gurobi)")
    ap.add_argument("--root", type=Path, default=paths.DEFAULT_GEN, help="folder of candidates (GEN)")
    ap.add_argument("--out", type=Path, help="results folder (default <root>/results)")
    ap.add_argument("--families", nargs="+")
    ap.add_argument("--instances", nargs="+")
    ap.add_argument("--variants", nargs="+", default=["V1", "V2", "V3", "V4"], choices=["V1", "V2", "V3", "V4", "V5", "V6"])
    ap.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2, 3, 4])
    ap.add_argument("--presolve", nargs="+", type=_presolve, default=[-1, 0], help="'default' and/or integers")
    ap.add_argument("--strengthen", type=int, choices=[0, 1], default=1)
    ap.add_argument("--work-limit", type=float, default=1500.0)
    ap.add_argument("--time-limit", type=float, default=86400.0)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--workers", type=int, default=1, help="runs in parallel (each with Threads = 1)")
    ap.add_argument("--batches", type=Path, help=f"batch file (default <root>/{DEFAULT_BATCHES})")
    ap.add_argument("--batch", help="run only this batch of the batch file")
    ap.add_argument("--status", action="store_true", help="finished / running / missing runs per batch")
    ap.add_argument("--progress-log", type=Path, help="append one line per finished run to this file")
    ap.add_argument("--check6-work-limit", type=float, default=CHECK6_DEFAULTS["work_limit"])
    ap.add_argument("--only-check6", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="list what would run; Gurobi is not called")
    a = ap.parse_args(argv)
    s = Settings(variants=tuple(a.variants), presolve=tuple(a.presolve), seeds=tuple(a.seeds),
                 strengthen=bool(a.strengthen), work_limit=a.work_limit, time_limit=a.time_limit, threads=a.threads)
    out = a.out or Path(a.root) / "results"
    batch_file = a.batches or Path(a.root) / DEFAULT_BATCHES
    batches = load_batches(batch_file) if (a.batch or a.batches or (a.status and batch_file.is_file())) else None
    if a.status:
        print_status(campaign_status(a.root, out, s, batches, a.families, a.instances))
        return 0
    batch = None
    if a.batch:
        if a.batch not in batches:
            raise SystemExit(f"batch '{a.batch}' not in {batch_file} (batches: {', '.join(batches)})")
        batch = batches[a.batch]
    stats = run_campaign(a.root, out, s, a.check6_work_limit, a.only_check6, a.families, a.instances,
                         dry_run=a.dry_run, workers=a.workers, batch=batch, progress_log=a.progress_log)
    return 1 if stats["not_prepared"] else (2 if stats.get("interrupted") else 0)


if __name__ == "__main__":
    sys.exit(main())
