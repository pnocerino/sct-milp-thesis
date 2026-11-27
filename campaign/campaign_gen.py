"""@package campaign.campaign_gen
@brief Generation of the campaign instances: candidates per base and family, checks 1-6, CLI steps (run_generator.py).

@details For every base (in the given order) the seeds 0, 1, 2, ... are tried for the families ``forced`` and ``mixed``
in turn, until each family has ``--per-family`` (2) accepted instances that are not hard, or the base has
``--max-per-base`` (60) candidates. Every candidate:
1. ``campaign.generate.make_candidate`` with the settings of ``config/campaign.cfg`` (``campaign.config``): checks 1-4,
   forced pattern of ``mixed`` chosen far from the critical path, thresholds of check 6 in the record (``acceptance``);
2. check 6: V1 (strengthen 1, presolve default, seed 0, WorkLimit GEN_CHECK6_WORK_LIMIT, Threads 1, no TimeLimit) in its own
   process (``campaign.worker``), classified by ``campaign.milp.classify_check6``: accepted (optimum - CP >= min_gap,
   mixed also optimum - CP_H >= min_choice_gap), rejected_check6 (``check6_reason`` trivial / min_gap /
   min_choice_gap), hard (V1 not optimal within the limit, unless its incumbent already fails a threshold).
   Only the first ``--hard-per-family`` (1) hard instances of a base and family stay ``hard``; the next ones get
   the status ``hard_extra`` (record kept, never selected);
3. CLI steps of ``campaign.prepare`` (supervisors and guards, with their checks) for accepted and kept hard instances.

Resumable: records, check 6 runs (JSON written at the end of the run) and ``prep.json`` are reused; the decisions
depend only on the seed order, so a restart reaches the same state. ``<root>/STOP`` stops after the current step;
``<root>/run.lock`` prevents two generators on one folder. One line per step in the progress log.
Lists: ``<root>/accepted_instances.csv`` and ``<root>/hard_instances.csv``, rebuilt at every step together with
``<root>/candidates.csv`` (``campaign.summary``).
"""

from __future__ import annotations

import datetime
import json
import os
import time
from collections import Counter
from pathlib import Path

from . import paths, worker
from .config import GeneratorConfig
from .generate import make_candidate, report_text
from .milp import OutputLock, apply_check6, check6_job, pid_alive, subprocess_runner
from .patterns import candidate_name
from .records import (ACCEPTED, ERROR, HARD, HARD_EXTRA, PENDING_MILP, iter_candidate_folders, read_candidate,
                      read_json, write_candidate, write_csv, write_json_atomic)
from .summary import write_summary

FAMILIES = ("forced", "mixed")
STOP_FILE = "STOP"
DONE_FILE = "generation_done.json"
LIST_COLUMNS = ["name", "base", "family", "seed", "status", "patterns", "constraints", "critical_path",
                "derived_critical_path", "v1_status", "v1_objective", "v1_bound", "gap", "choice_gap",
                "gap_closed_by_v4", "thresholds", "check6_work", "check6_runtime_s", "check6_wall_s",
                "check6_peak_mem_mb", "uncontrolled_states", "S_A", "V2_excluded", "V3_excluded"]


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Progress:
    def __init__(self, path: Path | None, echo=print):
        self.path, self.echo = path, echo

    def __call__(self, text: str) -> None:
        line = f"{_now()}  {text}"
        self.echo(line)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())


def _folder(root: Path, rec_or_name, family: str | None = None) -> Path:
    if isinstance(rec_or_name, dict):
        return Path(root) / rec_or_name["family"] / rec_or_name["name"]
    return Path(root) / family / rec_or_name


def run_check6(root: Path, rec: dict, cfg: GeneratorConfig, runner=None) -> dict:
    folder = _folder(root, rec)
    job = check6_job(folder, rec, cfg.check6_work_limit)
    path = worker.run_file(job.out_dir, rec["name"], "V1", 0)
    if path.is_file():                                      # run finished before an interruption: reuse it
        run = json.loads(path.read_text(encoding="utf-8"))
    else:
        t0 = time.perf_counter()
        run = (runner or subprocess_runner)(folder, "V1", 0, job.cfg, job.out_dir)
        if run is None:
            raise KeyboardInterrupt
        run.setdefault("process", {}).setdefault("wall_s", time.perf_counter() - t0)   # as in campaign.milp
    return apply_check6(folder, rec, run)


def _v1_text(rec: dict) -> str:
    v = rec.get("v1") or {}
    f = lambda x, d=1: "-" if x is None else (f"{x:.{d}f}" if isinstance(x, float) else str(x))
    return (f"V1 {v.get('status')} obj={f(v.get('objective'), 0)} bound={f(v.get('bound'), 2)} "
            f"work={f(v.get('work'), 3)} gurobi_s={f(v.get('runtime'))} wall_s={f(v.get('wall_s'))} "
            f"peak_mb={f(v.get('peak_mem_mb'), 0)}")


def generate_campaign(root: Path, bases: list[str], cfg: GeneratorConfig, per_family: int = 2,
                      hard_per_family: int = 1, max_per_base: int = 60, progress: Progress | None = None,
                      runner=None, prepare: bool = True, prepare_fn=None) -> dict:
    """The loop of the module documentation; returns {(base, family): Counter of statuses} and the totals."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    log = progress or Progress(None)
    if prepare and prepare_fn is None:
        from .prepare import prepare_candidate as prepare_fn
    (root / STOP_FILE).unlink(missing_ok=True)
    (root / DONE_FILE).unlink(missing_ok=True)
    stopped = False
    with OutputLock(root):
        log(f"START bases {' '.join(bases)}; per family {per_family} accepted + {hard_per_family} hard, "
            f"max {max_per_base} candidates per base; config {cfg}")
        for base in bases:
            accepted = {f: 0 for f in FAMILIES}
            hard = {f: 0 for f in FAMILIES}
            n = 0
            seed = 0
            while n < max_per_base and any(accepted[f] < per_family for f in FAMILIES):
                for family in FAMILIES:
                    if accepted[family] >= per_family or n >= max_per_base:
                        continue
                    if (root / STOP_FILE).is_file():
                        stopped = True
                        break
                    n += 1
                    rec = _one(root, base, family, seed, cfg, hard[family] >= hard_per_family, log, runner,
                               prepare, prepare_fn)
                    accepted[family] += rec["status"] == ACCEPTED
                    hard[family] += rec["status"] == HARD
                if stopped:
                    break
                seed += 1
            if stopped:
                log(f"STOP file found: stopped (run the same command again to resume)")
                break
            log(f"BASE {base} done: {n} candidates; accepted forced {accepted['forced']}, mixed {accepted['mixed']}; "
                f"hard kept forced {hard['forced']}, mixed {hard['mixed']}"
                + ("" if all(accepted[f] >= per_family for f in FAMILIES) else
                   f"; quota NOT reached within {max_per_base} candidates"))
        write_lists(root)
        if not stopped:
            write_json_atomic(root / DONE_FILE, {"finished": _now(), "bases": bases})
            log("DONE")
    return {"stopped": stopped}


def _one(root, base, family, seed, cfg: GeneratorConfig, hard_full: bool, log, runner, prepare, prepare_fn) -> dict:
    name = candidate_name(base, family, seed)
    folder = _folder(root, name, family)
    fresh = read_candidate(folder) is None
    t0 = time.perf_counter()
    try:
        rec = make_candidate(base, family, seed, root, cfg.max_states, mixed_policy=cfg.mixed_policy(),
                             acceptance=cfg.acceptance(family), bdd_timeout=cfg.bdd_timeout)
    except Exception as exc:                                     # never stop the whole generation
        log(f"{name:<28} ERROR in generation: {type(exc).__name__}: {exc}")
        return {"status": ERROR}
    if fresh:
        detail = rec["checks"][rec["rejected_at"]]["detail"] if rec.get("rejected_at") else (rec.get("error") or "")
        log(f"{name:<28} checks 1-4: {rec['status']:<20} CP {rec['critical_path']} CP_H {rec['derived_critical_path']} "
            f"states {rec['states']['uncontrolled']}/{rec['states']['S_A']} ({time.perf_counter() - t0:.1f} s) {detail}")
    if rec["status"] == PENDING_MILP:
        try:
            rec = run_check6(root, rec, cfg, runner)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log(f"{name:<28} ERROR in check 6: {type(exc).__name__}: {exc}")
            return rec
        if rec["status"] == HARD and hard_full:
            rec["status"] = HARD_EXTRA
            rec["checks"]["6"]["detail"] += " (hard_extra: hard instances of this base and family already kept)"
            write_candidate(folder, rec)
        (folder / f"{name}_candidate_report.txt").write_text(report_text(rec), encoding="utf-8")
        log(f"{name:<28} check 6: {rec['status']:<16} {_v1_text(rec)}; {rec['checks']['6']['detail']}")
        write_lists(root)
    if prepare and rec["status"] in (ACCEPTED, HARD) and read_json(folder / "pipeline" / "prep.json") is None:
        try:
            prep = prepare_fn(folder)
        except Exception as exc:
            log(f"{name:<28} ERROR in CLI steps: {type(exc).__name__}: {exc}")
            return rec
        s, g = prep["supervisors"], prep["guards"]
        log(f"{name:<28} CLI steps: supervisors {'PASS' if s['ok'] else 'FAIL'} ({s['detail']}); "
            f"guards {'PASS' if g['ok'] else 'FAIL'} ({g['detail']})"
            + (f"; LAYOUT ERROR {prep['layout_error']}" if prep.get("layout_error") else ""))
        write_lists(root)
    return rec


# --------------------------------------------------------------------------- lists and status

def _list_row(folder: Path, rec: dict) -> dict:
    v1 = rec.get("v1") or {}
    prep = read_json(folder / "pipeline" / "prep.json") or {}
    excl = prep.get("excluded") or {}
    return {"name": rec["name"], "base": rec["base"], "family": rec["family"], "seed": rec["seed"],
            "status": rec["status"], "patterns": "; ".join(f"{p['pattern']} {p['name']}" for p in rec["patterns"]),
            "constraints": " / ".join(p["text"] for p in rec["patterns"]),
            "critical_path": rec["critical_path"], "derived_critical_path": rec["derived_critical_path"],
            "v1_status": v1.get("status"), "v1_objective": v1.get("objective"), "v1_bound": v1.get("bound"),
            "gap": rec.get("gap"), "choice_gap": rec.get("choice_gap"), "gap_closed_by_v4": rec.get("gap_closed_by_v4"),
            "thresholds": rec.get("thresholds"), "check6_work": v1.get("work"), "check6_runtime_s": v1.get("runtime"),
            "check6_wall_s": v1.get("wall_s"), "check6_peak_mem_mb": v1.get("peak_mem_mb"),
            "uncontrolled_states": rec["states"]["uncontrolled"], "S_A": rec["states"]["S_A"],
            "V2_excluded": excl.get("V2") if prep else "not prepared", "V3_excluded": excl.get("V3") if prep else "not prepared"}


def load(root: Path) -> list[tuple[Path, dict]]:
    return [(f, r) for f in iter_candidate_folders(root) if (r := read_candidate(f)) is not None]


def write_lists(root: Path) -> None:
    root = Path(root)
    recs = load(root)
    key = lambda fr: (fr[1]["base"], fr[1]["family"], fr[1]["seed"])
    for status, file in ((ACCEPTED, "accepted_instances.csv"), (HARD, "hard_instances.csv")):
        rows = [_list_row(f, r) for f, r in sorted(recs, key=key) if r["status"] == status]
        write_csv(root / file, LIST_COLUMNS, rows)
    write_summary(root, echo=lambda *_: None)


def tally(root: Path) -> dict[tuple[str, str], Counter]:
    out: dict[tuple[str, str], Counter] = {}
    for _, r in load(root):
        c = out.setdefault((r["base"], r["family"]), Counter())
        c["candidates"] += 1
        st = r["status"]
        if st == "rejected_check6":
            st = f"rejected_check6_{r.get('check6_reason') or '?'}"
        c[st] += 1
    return out


STATUS_COLUMNS = [("candidates", "cand"), ("rejected_generation", "gen"), ("rejected_check1", "c1"),
                  ("rejected_check2", "c2"), ("rejected_check3", "c3"), ("rejected_check4", "c4"),
                  ("rejected_check5", "c5"),                     # check removed on 28/10/2026: records before only
                  ("rejected_check6_trivial", "c6=CP"), ("rejected_check6_min_gap", "minGap"),
                  ("rejected_check6_min_choice_gap", "minChoice"), ("error", "err"), ("error_check6", "err6"),
                  ("pending_milp", "pend"), ("hard", "hard"), ("hard_extra", "hardX"), ("accepted", "acc")]


def status_lines(root: Path, bases: list[str] | None = None) -> list[str]:
    root = Path(root)
    t = tally(root)
    lock = read_json(root / "run.lock")
    lines = []
    if lock and pid_alive(lock.get("pid")):
        lines.append(f"generator RUNNING: process {lock['pid']} started {lock.get('started')}")
    elif (root / DONE_FILE).is_file():
        lines.append(f"generator FINISHED {read_json(root / DONE_FILE).get('finished')}")
    else:
        lines.append("generator NOT running" + (" (stale lock)" if lock else "") + " and not finished: "
                     "run the same command again to resume")
    keys = sorted(t, key=lambda k: ((bases or []).index(k[0]) if bases and k[0] in bases else 99, k[0], k[1]))
    head = f"{'base':<9} {'family':<7} " + " ".join(f"{h:>{max(4, len(h))}}" for _, h in STATUS_COLUMNS)
    lines.append(head)
    total = Counter()
    for k in keys:
        c = t[k]
        total.update(c)
        lines.append(f"{k[0]:<9} {k[1]:<7} " + " ".join(f"{c[s]:>{max(4, len(h))}}" for s, h in STATUS_COLUMNS))
    lines.append(f"{'total':<17} " + " ".join(f"{total[s]:>{max(4, len(h))}}" for s, h in STATUS_COLUMNS))
    return lines
