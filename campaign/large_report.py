"""@package campaign.large_report
@brief Report of GEN_LARGE, estimate of the runs and batch files (files only: nothing is run).

@details Tables (``<root>/report_large.md``, ``<root>/instances_large.csv``): per base and family the candidates, the
rejections per check and the times of the synthesis; the kept instances with CP, CP_D, V1 and status; exclusions from
V2 and V3.

**Estimate** of variants x presolve x seeds with N runs in parallel, from the finished campaign (``--campaign``, read only):
- ``r(v, p)`` = sum over the accepted campaign instances of the mean Work of (v, p), over the sum of their check 6 Work;
- ``s(v, p)``: median Gurobi seconds per Work and ``o(v, p)``: median wall - Gurobi seconds, on the largest campaign graphs
  (BIG_BASES), runs with Work >= 20, without the runs above MAX_S_PER_WORK (machine asleep during the run). These were
  measured with 4 runs in parallel, so they already hold the contention of 4 runs;
- concurrency = mean number of runs active while the campaign was active (from its progress log), which is the
  efficiency of a batch with 4 workers.
Work of a run of an instance: accepted: min(r x W6, WorkLimit). Hard, whose W6 is cut by the time limit: between
``low`` = min(r x W6, WorkLimit), a lower estimate, and ``high`` = WorkLimit. Seconds of a run = s x Work + max(o, overhead
of the check 6 run of the instance). Excluded variants cost nothing. Wall hours = sum of seconds / concurrency / 3600.
Whether a reduced version is needed is judged on ``high``. Batches are sized on ``high`` (``campaign.batches.make_batches``).

Usage: python -m campaign.large_report --root GEN_LARGE [--seeds 0 1 2] [--workers 4] [--work-limit 1500]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

from . import paths
from .batches import make_batches, write_batch_file
from .campaign_gen import FAMILIES, load
from .records import ACCEPTED, HARD, RUNNABLE, iter_candidate_folders, prep_path, read_candidate, read_csv, read_json, \
    write_csv, write_json_atomic

BIG_BASES = ("BUXEY", "GUNTHER", "LUTZ1", "SAWYER30")
MAX_S_PER_WORK = 8.0
MIN_WORK = 20.0
LIMIT_HOURS = 60.0
VARIANTS = ["V1", "V2", "V3", "V4"]
PRESOLVE = ["default", "0"]
LOG_LINE = re.compile(r"^(\S+ \S+)\s+run\s+\S+\s+V\d P=\S+\s+seed=\d+\s+\S+\s+obj=\S+ work=(\S+) gurobi_s=(\S+) wall_s=(\S+)")
SCENARIOS = {                      # name -> (variants, presolve, description)
    "full": (VARIANTS, PRESOLVE, "V1-V4 x presolve on/off"),
    "no_V3": (["V1", "V2", "V4"], PRESOLVE, "V1, V2, V4 x presolve on/off"),
    "presolve_on": (VARIANTS, ["default"], "V1-V4 x presolve on"),
    "no_V3_presolve_on": (["V1", "V2", "V4"], ["default"], "V1, V2, V4 x presolve on"),
}
INSTANCE_COLUMNS = ["name", "base", "family", "status", "CP", "CP_D", "num_derived", "uncontrolled_states", "S_A",
                    "v1_status", "v1_optimum", "v1_incumbent", "v1_bound", "gap_opt_minus_CP", "choice_gap_opt_minus_CP_D",
                    "choice_gap_estimate_incumbent_minus_CP_D", "thresholds", "check6_work", "check6_gurobi_s", "check6_wall_s",
                    "check6_peak_mem_mb", "synthesis_s", "synthesis_peak_mem_mb", "guard_algorithm", "guard_rows",
                    "guard_seconds", "V2_excluded", "V3_excluded", "supervisors", "patterns", "constraints"]


def _num(x):
    return None if x in (None, "") else float(str(x).replace(",", "."))


# --------------------------------------------------------------------------- model from the campaign

def effective_concurrency(log: Path) -> dict:
    """Mean number of runs active while the campaign was active, without the runs above MAX_S_PER_WORK."""
    events = []
    for line in Path(log).read_text(encoding="utf-8").splitlines():
        m = LOG_LINE.match(line)
        if not m:
            continue
        try:
            work, gurobi, wall = float(m[2]), float(m[3]), float(m[4])
        except ValueError:
            continue
        if work >= MIN_WORK and gurobi / work > MAX_S_PER_WORK:
            continue
        end = dt.datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timestamp()
        events += [(end - wall, 1), (end, -1)]
    events.sort()
    level, last, active, weighted = 0, events[0][0], 0.0, 0.0
    for t, d in events:
        if level > 0:
            active += t - last
            weighted += level * (t - last)
        level += d
        last = t
    return {"mean_concurrency": weighted / active, "active_hours": active / 3600}


def campaign_model(root: Path, log: Path) -> dict:
    root = Path(root)
    rows = []
    for f in ("results_forced.csv", "results_mixed.csv"):
        rows += read_csv(root / "results" / f)
    w6 = {}
    for folder in iter_candidate_folders(root):
        rec = read_candidate(folder)
        if rec is not None and rec["status"] == ACCEPTED:
            w6[rec["name"]] = rec["v1"]["work"]
    per: dict[tuple, dict[str, list[float]]] = {}
    for r in rows:
        work = _num(r["work_units"])
        if work is not None and r["instance"] in w6:
            per.setdefault((r["variant"], r["presolve"]), {}).setdefault(r["instance"], []).append(work)
    model: dict = {"ratio": {}, "s_per_work": {}, "overhead_s": {}, "n_runs": len(rows), "accepted_instances": len(w6)}
    for (v, p), by_inst in per.items():
        key = f"{v}|{p}"
        model["ratio"][key] = sum(statistics.mean(x) for x in by_inst.values()) / sum(w6[i] for i in by_inst)
        big = [r for r in rows if r["variant"] == v and r["presolve"] == p and r["base"] in BIG_BASES
               and (_num(r["work_units"]) or 0) >= MIN_WORK and _num(r["runtime_s"]) / _num(r["work_units"]) <= MAX_S_PER_WORK]
        model["s_per_work"][key] = statistics.median(_num(r["runtime_s"]) / _num(r["work_units"]) for r in big)
        model["overhead_s"][key] = statistics.median(_num(r["wall_s"]) - _num(r["runtime_s"]) for r in big)
    model.update(effective_concurrency(log))
    model["peak_ratio_presolve_0"] = (
        statistics.median(_num(r["peak_mem_mb"]) for r in rows if r["presolve"] == "0" and r["base"] in BIG_BASES and r["peak_mem_mb"])
        / statistics.median(_num(r["peak_mem_mb"]) for r in rows if r["presolve"] == "default" and r["base"] in BIG_BASES and r["peak_mem_mb"]))
    return model


def run_seconds(rec: dict, prep: dict | None, model: dict, variant: str, presolve: str, work_limit: float) -> tuple[float, float]:
    """(low, high) seconds of one run of an instance; (0, 0) for an excluded variant."""
    if ((prep or {}).get("excluded") or {}).get(variant):
        return 0.0, 0.0
    key = f"{variant}|{presolve}"
    v1 = rec["v1"]
    low = min(model["ratio"][key] * v1["work"], work_limit)
    high = work_limit if rec["status"] == HARD else low
    over = v1["wall_s"] - v1["runtime"] if v1.get("wall_s") is not None and v1.get("runtime") is not None else 0.0
    over = max(model["overhead_s"][key], over)
    s = model["s_per_work"][key]
    return s * low + over, s * high + over


def estimate(instances: list[tuple[dict, dict | None]], model: dict, variants: list[str], presolve: list[str],
             n_seeds: int, work_limit: float, workers: int) -> dict:
    per = []
    for rec, prep in instances:
        secs = [run_seconds(rec, prep, model, v, p, work_limit) for v in variants for p in presolve]
        per.append({"instance": rec["name"], "status": rec["status"], "seconds_low": sum(x[0] for x in secs),
                    "seconds_high": sum(x[1] for x in secs), "runs_per_seed": sum(1 for x in secs if x[1] > 0)})
    conc = min(model["mean_concurrency"], workers) if workers == 4 else workers * model["mean_concurrency"] / 4
    low = sum(p["seconds_low"] for p in per) * n_seeds
    high = sum(p["seconds_high"] for p in per) * n_seeds
    return {"runs": sum(p["runs_per_seed"] for p in per) * n_seeds, "concurrency": conc, "wall_hours_low": low / conc / 3600,
            "wall_hours_high": high / conc / 3600, "sequential_hours_low": low / 3600, "sequential_hours_high": high / 3600,
            "per_instance": per}


# --------------------------------------------------------------------------- tables

def _instance_row(folder: Path, rec: dict) -> dict:
    v1 = rec.get("v1") or {}
    prep = read_json(prep_path(folder)) or {}
    excl = prep.get("excluded") or {}
    g, s = prep.get("guards") or {}, prep.get("supervisors") or {}
    closed = v1.get("status") == "OPTIMAL"
    attempt = (g.get("attempts") or [{}])[-1]
    bdd = (rec.get("bdd") or {}).get("S_A") or {}
    return {"name": rec["name"], "base": rec["base"], "family": rec["family"], "status": rec["status"],
            "CP": rec["critical_path"], "CP_D": rec["derived_critical_path"], "num_derived": rec["num_derived"],
            "uncontrolled_states": rec["states"]["uncontrolled"], "S_A": rec["states"]["S_A"],
            "v1_status": v1.get("status"), "v1_optimum": v1.get("objective") if closed else None,
            "v1_incumbent": None if closed else v1.get("objective"), "v1_bound": v1.get("bound"),
            "gap_opt_minus_CP": rec.get("gap"), "choice_gap_opt_minus_CP_D": rec.get("choice_gap"),
            "choice_gap_estimate_incumbent_minus_CP_D": rec.get("choice_gap_estimate"), "thresholds": rec.get("thresholds"),
            "check6_work": v1.get("work"), "check6_gurobi_s": v1.get("runtime"), "check6_wall_s": v1.get("wall_s"),
            "check6_peak_mem_mb": v1.get("peak_mem_mb"), "synthesis_s": rec["timing_s"].get("synthesis"),
            "synthesis_peak_mem_mb": bdd.get("peak_mem_mb"), "guard_algorithm": g.get("guard_algorithm"),
            "guard_rows": g.get("rows"), "guard_seconds": attempt.get("wall_s"),
            "V2_excluded": excl.get("V2") if prep else "not prepared", "V3_excluded": excl.get("V3") if prep else "not prepared",
            "supervisors": s.get("supervisors"), "patterns": "; ".join(f"{p['pattern']} {p['name']}" for p in rec["patterns"]),
            "constraints": " / ".join(p["text"] for p in rec["patterns"])}


def _t(x, d=0) -> str:
    return "-" if x is None else f"{x:.{d}f}"


def _g(x) -> str:
    return "-" if x is None else f"{x:g}"


def base_family_table(recs: list[dict], bases: list[str]) -> list[str]:
    head = ("| grafo | famiglia | cand. | gen | c1 | c2 (sintesi non finita) | c3 | c4 | c6 =CP | c6 minGap | c6 minChoice | errori "
            "| accepted | hard | sintesi s (min / med / max) | picco MB (max) | V1 s (med) |")
    out = [head, "|" + "---|" * (head.count("|") - 1)]
    for base in bases:
        for fam in FAMILIES:
            rs = [r for r in recs if r["base"] == base and r["family"] == fam]
            if not rs:
                continue
            c = Counter(r["status"] if r["status"] != "rejected_check6" else f"c6_{r.get('check6_reason')}" for r in rs)
            fin = [r["timing_s"]["synthesis"] for r in rs if r["timing_s"].get("synthesis") is not None]
            peak = [(r.get("bdd") or {}).get("S_A", {}).get("peak_mem_mb") for r in rs if (r.get("bdd") or {}).get("S_A")]
            kinds = Counter(r["synthesis_failure"] for r in rs if r.get("synthesis_failure"))
            v1s = [r["v1"]["runtime"] for r in rs if r.get("v1") and r["v1"].get("runtime") is not None]
            out.append(f"| {base} | {fam} | {len(rs)} | {c['rejected_generation']} | {c['rejected_check1']} | {c['rejected_check2']}"
                       + (f" ({', '.join(f'{k} {n}' for k, n in kinds.items())})" if kinds else "")
                       + f" | {c['rejected_check3']} | {c['rejected_check4']} | {c['c6_trivial']} | {c['c6_min_gap']} | "
                         f"{c['c6_min_choice_gap']} | {c['error'] + c['error_check6']} | {c['accepted']} | {c['hard']} | "
                       + (f"{min(fin):.0f} / {statistics.median(fin):.0f} / {max(fin):.0f}" if fin else "-")
                       + f" | {_t(max(peak)) if peak else '-'} | {_t(statistics.median(v1s)) if v1s else '-'} |")
    return out


def instance_table(rows: list[dict]) -> list[str]:
    out = ["| istanza | CP | CP_D | V1: ottimo | V1: incumbent | V1: bound | incumbent − CP_D (mixed) | stato | stati non contr. | S_A |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['name']} | {_g(r['CP'])} | {_g(r['CP_D'])} | {_g(r['v1_optimum'])} | {_g(r['v1_incumbent'])} | "
                   f"{'-' if r['v1_bound'] is None else f'{r['v1_bound']:.1f}'} | {_g(r['choice_gap_estimate_incumbent_minus_CP_D'])} | "
                   f"{r['status']} | {_g(r['uncontrolled_states'])} | {_g(r['S_A'])} |")
    return out


def v2_v3_table(rows: list[dict]) -> list[str]:
    out = ["| istanza | algoritmo guardie | righe | s guardie | V2 | V3 |", "|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['name']} | {r['guard_algorithm'] or '-'} | {_g(r['guard_rows'])} | {_t(r['guard_seconds'])} | "
                   f"{'escluso: ' + r['V2_excluded'] if r['V2_excluded'] else 'ok'} | "
                   f"{'escluso: ' + r['V3_excluded'] if r['V3_excluded'] else 'ok'} |")
    return out


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="report of GEN_LARGE, estimate of the runs and batch files")
    ap.add_argument("--root", type=Path, default=paths.CAMPAIGN / "GEN_LARGE")
    ap.add_argument("--campaign", type=Path, default=paths.CAMPAIGN / "GEN_CAMPAIGN")
    ap.add_argument("--campaign-log", type=Path, default=paths.CAMPAIGN / "work" / "campaign_s04_progress.log")
    ap.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--work-limit", type=float, default=1500.0)
    ap.add_argument("--target-hours", type=float, default=9.0)
    a = ap.parse_args(argv)
    root = a.root
    pairs = sorted(load(root), key=lambda fr: (fr[1]["base"], fr[1]["family"], fr[1]["seed"]))
    recs = [r for _, r in pairs]
    bases = sorted({r["base"] for r in recs}, key=lambda b: (["KILBRID", "HAHN", "WARNECKE", "TONGE70"] + [b]).index(b))
    kept = [(f, r) for f, r in pairs if r["status"] in RUNNABLE]
    rows = [_instance_row(f, r) for f, r in kept]
    write_csv(root / "instances_large.csv", INSTANCE_COLUMNS, rows)
    lines = ["# GEN_LARGE", "", "CP_D è `derived_critical_path` dei record (CP_H nel codice della campagna).", "",
             "## Candidati, scarti per check e tempi di sintesi", ""] + base_family_table(recs, bases)
    failed = [r for r in recs if r.get("synthesis_failure")]
    if failed:
        lines += ["", "Sintesi non finite: " + "; ".join(f"{r['name']} ({r['synthesis_failure']})" for r in failed)]
    lines += ["", "## Istanze tenute", ""] + instance_table(rows) + ["", "## Guardie (V2) e supervisori (V3)", ""] + v2_v3_table(rows)

    model = campaign_model(a.campaign, a.campaign_log)
    instances = [(r, read_json(prep_path(f))) for f, r in kept]
    instances = [(r, p) for r, p in instances if p is not None and not p.get("layout_error")]
    report = {"model": model, "work_limit": a.work_limit, "seeds": a.seeds, "workers": a.workers,
              "instances": [r["name"] for r, _ in instances], "scenarios": {}}
    lines += ["", f"## Stima ({len(a.seeds)} seed, {a.workers} run in parallelo, WorkLimit {a.work_limit:g})", "",
              f"Dalla campagna: {model['n_runs']} run, concorrenza media {model['mean_concurrency']:.2f}. "
              "Metodo nel docstring di `campaign\\large_report.py`. `basso`: le hard come r × Work del check 6; "
              "`alto`: ogni run di una hard arriva al WorkLimit.", "",
              "| versione | run | ore basso | ore alto | lotti (file) |", "|---|---|---|---|---|"]
    full_high = None
    for name, (variants, presolve, desc) in SCENARIOS.items():
        est = estimate(instances, model, variants, presolve, len(a.seeds), a.work_limit, a.workers)
        full_high = est["wall_hours_high"] if name == "full" else full_high
        write = name == "full" or full_high > LIMIT_HOURS
        file, n_batches = "-", "-"
        if write and instances:
            unit = [{"instance": p["instance"], "seconds_8_runs": p["seconds_high"]} for p in est["per_instance"]]
            b = make_batches(unit, a.seeds, a.workers, a.target_hours, variants=variants,
                             presolve=[0 if p == "0" else p for p in presolve], efficiency=est["concurrency"] / a.workers)
            file = f"batches_large_{name}_{a.workers}workers.json"
            write_batch_file(root / file, b)
            n_batches = len(b)
            est["batches"] = [{k: x[k] for k in ("name", "n_units", "estimated_hours")} for x in b]
        report["scenarios"][name] = {"description": desc, **est}
        lines.append(f"| {desc} | {est['runs']} | {est['wall_hours_low']:.1f} | {est['wall_hours_high']:.1f} | "
                     + (f"`{file}` ({n_batches} lotti)" if file != "-" else "-") + " |")
    peaks = sorted((r["v1"].get("peak_mem_mb") or 0 for r, _ in instances), reverse=True)[:a.workers]
    if peaks:
        lines += ["", f"Memoria: i {a.workers} picchi più alti del check 6 (presolve on) sommano {sum(peaks):.0f} MB; nella campagna "
                      f"il picco con presolve off è {model['peak_ratio_presolve_0']:.2f} volte quello con presolve on."]
        report["top_peaks_mb"] = peaks
    write_json_atomic(root / "estimate_large.json", report)
    (root / "report_large.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
