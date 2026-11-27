"""@package campaign.summary
@brief ``GEN/candidates.csv`` (one row per candidate) and the rejection counts, rebuilt from the candidate records.

@details The CSV is an index derived from ``*/pipeline/candidate.json``: it is rewritten every time (it contains
nothing that is not in the records). Usage: ``python -m campaign.summary [--root GEN]``.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from . import paths
from .records import CHECKS, iter_candidate_folders, read_candidate, write_csv

COLUMNS = (["name", "base", "family", "seed", "status", "rejected_at", "rejection_detail", "patterns", "constraints"]
           + [f"check{k}" for k in CHECKS]
           + ["uncontrolled_states", "S_A", "critical_path", "derived_critical_path", "num_derived",
              "v1_status", "v1_objective", "v1_bound", "v1_work", "check6_runtime_s", "check6_wall_s",
              "check6_peak_mem_mb", "hard_v1_work", "gap", "choice_gap", "gap_closed_by_v4", "check6_reason",
              "hard_thresholds", "error"])


def candidate_row(rec: dict) -> dict:
    v1 = rec.get("v1") or {}
    at = rec.get("rejected_at")
    return {
        "name": rec["name"], "base": rec["base"], "family": rec["family"], "seed": rec["seed"],
        "status": rec["status"], "rejected_at": at,
        "rejection_detail": rec["checks"][at]["detail"] if at else None,
        "patterns": "; ".join(f"{p['pattern']} {p['name']}" + (f" (C={p['cyclic_task']}, D={p['cyclic_duration']})"
                                                               if p.get("cyclic_task") else "")
                              for p in rec["patterns"]),
        "constraints": " / ".join(p["text"] for p in rec["patterns"]),
        **{f"check{k}": rec["checks"][k]["result"] for k in CHECKS},
        "uncontrolled_states": rec["states"]["uncontrolled"], "S_A": rec["states"]["S_A"],
        "critical_path": rec["critical_path"], "derived_critical_path": rec["derived_critical_path"],
        "num_derived": rec["num_derived"],
        "v1_status": v1.get("status"), "v1_objective": v1.get("objective"), "v1_bound": v1.get("bound"),
        "v1_work": v1.get("work"), "check6_runtime_s": v1.get("runtime"), "check6_wall_s": v1.get("wall_s"),
        "check6_peak_mem_mb": v1.get("peak_mem_mb"),
        "hard_v1_work": v1.get("work") if v1.get("status") in ("TIME_LIMIT", "WORK_LIMIT") else None,
        "gap": rec.get("gap"), "choice_gap": rec.get("choice_gap"), "gap_closed_by_v4": rec.get("gap_closed_by_v4"),
        "check6_reason": rec.get("check6_reason"), "hard_thresholds": rec.get("thresholds"),
        "error": rec.get("error"),
    }


def load_records(root: Path) -> list[dict]:
    return [r for r in (read_candidate(f) for f in iter_candidate_folders(root)) if r is not None]


def write_summary(root: Path, echo=print) -> list[dict]:
    root = Path(root)
    records = sorted(load_records(root), key=lambda r: (r["family"], r["base"], r["seed"]))
    if not records:
        echo(f"no candidates under {root}")
        return records
    write_csv(root / "candidates.csv", COLUMNS, [candidate_row(r) for r in records])
    for line in rejection_table(records):
        echo(line)
    return records


def rejection_table(records: list[dict]) -> list[str]:
    families = sorted({r["family"] for r in records})
    lines = [f"{'family':<8} {'cand.':>5} {'gen':>4} " + " ".join(f"{'c' + k:>4}" for k in CHECKS)
             + f" {'error':>5} {'pending':>7} {'accepted':>8} {'hard':>4}"]
    for f in families:
        rs = [r for r in records if r["family"] == f]
        c = Counter(r["status"] for r in rs)
        lines.append(f"{f:<8} {len(rs):>5} {c['rejected_generation']:>4} "
                     + " ".join(f"{c['rejected_check' + k]:>4}" for k in CHECKS)
                     + f" {c['error'] + c['error_check6']:>5} {c['pending_milp']:>7} {c['accepted']:>8}"
                     + f" {c['hard'] + c['hard_extra']:>4}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rebuild GEN/candidates.csv and print the rejection counts")
    ap.add_argument("--root", type=Path, default=paths.DEFAULT_GEN)
    write_summary(ap.parse_args(argv).root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
