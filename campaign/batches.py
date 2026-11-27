"""@package campaign.batches
@brief Selection of the campaign instances, duration estimate and batch files for ``run_milp.py --batch``.

@details
**Selection.** ``main``: the ``accepted`` instances (not hard). ``with_hard``: plus the ``hard`` instances if
GEN_HARD_POLICY = keep, at most so many that hard / selected <= GEN_MAX_HARD_FRACTION (taken in the order base,
family, seed). ``hard_extra`` instances are never selected.

**Estimate** (from the pilot, ``--pilot GEN``): for every accepted pilot instance, W6 = Work of the check 6 run and
W8 = total Work of its 8 runs (V1-V4 x presolve default / 0, seed 0). The ratio r = sum W8 / sum W6 (all accepted
pilot instances together) gives the Work of 8 runs of a campaign instance from its own check 6:
W8 = min(r x W6, 8 x WorkLimit). Seconds of 8 runs = a x W8 + 8 x b, with a = Gurobi seconds per Work unit and
b = mean (wall - Gurobi) seconds per run, both from the pilot runs (one run at a time). One seed = 8 runs per
instance; 10 seeds = 10 x that. With N runs in parallel the wall time is divided by N x e, where the efficiency e
is an assumption (not measured): 2 runs 0.85-0.95, 4 runs 0.75-0.90 (the middle value sizes the batches).

**Batches** of about ``--target-hours`` (9, window 8-10) wall hours with N runs in parallel: units (instance, seed)
of 8 runs, seed by seed, accumulated in order (``make_batches``); a batch is a list of ``parts`` (instances x seeds,
see ``campaign.milp.instance_settings``). Files ``<root>/batches_<N>workers[_with_hard].json`` and
``<root>/campaign_estimate.json``.

Usage: python -m campaign.batches --root GEN_CAMPAIGN [--pilot GEN] [--seeds 0 ... 9] [--target-hours 9]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from . import paths
from .config import GeneratorConfig
from .records import ACCEPTED, HARD, iter_candidate_folders, read_candidate, read_csv, write_json_atomic

EFFICIENCY = {1: (1.0, 1.0), 2: (0.85, 0.95), 4: (0.75, 0.90)}
VARIANTS = ["V1", "V2", "V3", "V4"]
PRESOLVE = ["default", 0]


def _num(x):
    return None if x in (None, "") else float(str(x).replace(",", "."))


def pilot_model(pilot: Path) -> dict:
    """Ratio r, a (s per Work) and b (s per run) from the pilot folder (candidates + results/*.csv)."""
    pilot = Path(pilot)
    rows = []
    for csv_path in sorted((pilot / "results").glob("results_*.csv")):
        rows += read_csv(csv_path)
    per = []
    for folder in iter_candidate_folders(pilot):
        rec = read_candidate(folder)
        mine = [r for r in rows if r["instance"] == rec["name"] and r["seed"] == "0"]
        if len(mine) != 8:
            continue
        w8 = sum(_num(r["work_units"]) for r in mine)
        per.append({"instance": rec["name"], "status": rec["status"], "check6_work": rec["v1"]["work"],
                    "work_8_runs": w8, "ratio": w8 / rec["v1"]["work"],
                    "wall_8_runs": sum(_num(r["wall_s"]) for r in mine)})
    acc = [p for p in per if p["status"] == ACCEPTED]
    work = sum(_num(r["work_units"]) for r in rows)
    gurobi = sum(_num(r["runtime_s"]) for r in rows)
    wall = sum(_num(r["wall_s"]) for r in rows)
    return {"ratio": sum(p["work_8_runs"] for p in acc) / sum(p["check6_work"] for p in acc),
            "ratio_min": min(p["ratio"] for p in acc), "ratio_max": max(p["ratio"] for p in acc),
            "s_per_work": gurobi / work, "s_overhead_per_run": (wall - gurobi) / len(rows),
            "n_runs": len(rows), "instances": per}


def select(root: Path, cfg: GeneratorConfig, with_hard: bool) -> tuple[list[dict], list[str]]:
    recs = sorted((r for f in iter_candidate_folders(root) if (r := read_candidate(f)) is not None),
                  key=lambda r: (r["base"], r["family"], r["seed"]))
    acc = [r for r in recs if r["status"] == ACCEPTED]
    hard = [r for r in recs if r["status"] == HARD]
    notes = []
    chosen = list(acc)
    if with_hard:
        if cfg.hard_policy == "exclude":
            notes.append("GEN_HARD_POLICY = exclude: no hard instance selected")
        else:
            f = cfg.max_hard_fraction
            n_max = len(hard) if f >= 1 else math.floor(f * len(acc) / (1 - f) + 1e-9)
            chosen += hard[:n_max]
            if len(hard) > n_max:
                notes.append(f"{len(hard) - n_max} hard instances left out by GEN_MAX_HARD_FRACTION = {f:g}: "
                             + ", ".join(r["name"] for r in hard[n_max:]))
    return chosen, notes


def estimate(recs: list[dict], model: dict, work_limit: float, ratio: float | None = None) -> list[dict]:
    r = model["ratio"] if ratio is None else ratio
    out = []
    for rec in recs:
        w6 = rec["v1"]["work"]
        w8 = min(r * w6, 8 * work_limit)
        out.append({"instance": rec["name"], "status": rec["status"], "check6_work": w6, "work_8_runs": w8,
                    "seconds_8_runs": model["s_per_work"] * w8 + 8 * model["s_overhead_per_run"]})
    return out


def make_batches(est: list[dict], seeds: list[int], workers: int, target_hours: float,
                 window: tuple[float, float] = (8.0, 10.0), variants: list[str] = VARIANTS, presolve: list = PRESOLVE,
                 efficiency: float | None = None) -> list[dict]:
    """
    @brief Units (instance, seed) = 8 runs, in the order seed by seed, accumulated into a batch until its estimated
           wall time reaches ``target_hours``; a unit that would pass ``window[1]`` starts the next batch if the
           current one already has ``window[0]`` hours. A batch is written as ``parts`` (instances x seeds blocks).
           ``variants`` / ``presolve``: the runs of a unit (``seconds_8_runs`` is then the time of those runs);
           ``efficiency``: measured, instead of the assumption of ``EFFICIENCY``.
    """
    lo, hi = EFFICIENCY.get(workers, (0.8, 0.9))
    e = efficiency if efficiency is not None else (lo + hi) / 2
    runs_per_unit = len(variants) * len(presolve)
    cap = lambda h: h * 3600 * workers * e                  # wall hours -> sequential seconds of the batch
    units = [(x["instance"], s, x["seconds_8_runs"]) for s in seeds for x in est]
    groups, cur, total = [], [], 0.0
    for u in units:
        if cur and total + u[2] > cap(window[1]) and total >= cap(window[0]):
            groups.append((cur, total))
            cur, total = [], 0.0
        cur.append(u)
        total += u[2]
        if total >= cap(target_hours):
            groups.append((cur, total))
            cur, total = [], 0.0
    if cur:
        groups.append((cur, total))
    out = []
    width = len(str(len(groups)))
    for n, (g, seq) in enumerate(groups, start=1):
        by_seed: dict[int, list[str]] = {}
        for inst, s, _ in g:
            by_seed.setdefault(s, []).append(inst)
        parts = []
        for s, insts in by_seed.items():                    # consecutive seeds with the same instances: one part
            if parts and parts[-1]["instances"] == insts:
                parts[-1]["seeds"].append(s)
            else:
                parts.append({"instances": insts, "seeds": [s]})
        hours = seq / (workers * e) / 3600
        out.append({"name": f"b{n:0{width}d}", "parts": parts, "presolve": presolve, "variants": variants,
                    "n_units": len(g), "estimated_hours": hours,
                    "description": f"{len(g)} instance-seed units = {len(g) * runs_per_unit} runs, estimated {hours:.1f} h "
                                   f"with --workers {workers} (efficiency {e:.3f} "
                                   f"{'assumed' if efficiency is None else 'measured'}); seeds "
                                   + ", ".join(f"{s} ({len(i)} instances)" for s, i in by_seed.items())})
    return out


def write_batch_file(path: Path, batches: list[dict]) -> None:
    write_json_atomic(path, {"batches": {b["name"]: {k: b[k] for k in ("description", "parts", "presolve", "variants")}
                                         for b in batches}})


def durations(est: list[dict], n_seeds: int) -> dict:
    t1 = sum(x["seconds_8_runs"] for x in est) * n_seeds
    out = {"runs": len(est) * 8 * n_seeds, "sequential_h": t1 / 3600}
    for w, (lo, hi) in EFFICIENCY.items():
        out[f"{w}_workers_h"] = (t1 / (w * hi) / 3600, t1 / (w * lo) / 3600)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="campaign selection, duration estimate and batch files")
    ap.add_argument("--root", type=Path, default=paths.CAMPAIGN / "GEN_CAMPAIGN")
    ap.add_argument("--pilot", type=Path, default=paths.DEFAULT_GEN)
    ap.add_argument("--seeds", nargs="+", type=int, default=list(range(10)))
    ap.add_argument("--work-limit", type=float, default=1500.0)
    ap.add_argument("--target-hours", type=float, default=9.0)
    ap.add_argument("--name", help="tag of the files: batches_<name>_<N>workers.json, campaign_estimate_<name>.json")
    ap.add_argument("--only-accepted", action="store_true", help="only the scenario without hard instances")
    a = ap.parse_args(argv)
    cfg = GeneratorConfig.from_cfg()
    model = pilot_model(a.pilot)
    report = {"pilot_model": model, "work_limit": a.work_limit, "seeds": a.seeds, "config": cfg.__dict__,
              "scenarios": {}}
    scenarios = (("without_hard", False),) if a.only_accepted else (("without_hard", False), ("with_hard", True))
    tag = f"_{a.name}" if a.name else ""
    for label, with_hard in scenarios:
        recs, notes = select(a.root, cfg, with_hard)
        est = estimate(recs, model, a.work_limit)
        sc = {"instances": [r["name"] for r in recs], "notes": notes, "per_instance": est,
              "durations": durations(est, len(a.seeds)),
              "durations_ratio_min": durations(estimate(recs, model, a.work_limit, model["ratio_min"]), len(a.seeds)),
              "durations_ratio_max": durations(estimate(recs, model, a.work_limit, model["ratio_max"]), len(a.seeds)),
              "batches": {}}
        for w in (4, 2):
            b = make_batches(est, a.seeds, w, a.target_hours)
            suffix = "" if not with_hard else "_with_hard"
            write_batch_file(a.root / f"batches{tag}_{w}workers{suffix}.json", b)
            sc["batches"][w] = [{k: x[k] for k in ("name", "n_units", "estimated_hours", "description")} for x in b]
        report["scenarios"][label] = sc
    write_json_atomic(a.root / f"campaign_estimate{tag}.json", report)
    print(json.dumps({k: {kk: v[kk] for kk in ("durations", "durations_ratio_min", "durations_ratio_max", "batches",
                                                "notes")} | {"n": len(v["instances"])}
                      for k, v in report["scenarios"].items()}, indent=1))
    print(json.dumps({k: model[k] for k in ("ratio", "ratio_min", "ratio_max", "s_per_work", "s_overhead_per_run")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
