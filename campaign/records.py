"""@package campaign.records
@brief Candidate records (``NAME/pipeline/candidate.json``) and small file helpers shared by the modules.

@details A candidate folder ``GEN/<family>/NAME/`` is an sct_milp instance folder (NAME.json, NAME.wmod and, after
the pipeline, NAME.xls / NAME_comp.wmod). Everything else that is not an input of sct_milp lives in the
sub-folder ``pipeline/`` (sct_milp ignores sub-folders): ``candidate.json`` (generation, checks 1-6),
``NAME_derived.json`` (V4 derivation), ``prep.json`` (CLI steps) and ``cli/`` (raw CLI outputs).
``candidate.json`` is written last and atomically: a folder without it is an interrupted candidate.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
from typing import Iterator

PIPELINE_DIR = "pipeline"
CANDIDATE_FILE = "candidate.json"
PREP_FILE = "prep.json"

# statuses of a candidate
REJECTED_GENERATION = "rejected_generation"     # no valid pattern placement
PENDING_MILP = "pending_milp"                   # checks 1-4 passed, check 6 not run yet
ACCEPTED = "accepted"                           # checks 1-4 and 6 passed (V1 optimum > CP)
HARD = "hard"                                   # checks 1-4 passed, V1 not optimal within the time limit (kept)
HARD_EXTRA = "hard_extra"                       # hard, beyond the hard instances kept per base and family
ERROR = "error"
PASSED_1_TO_4 = (PENDING_MILP, ACCEPTED, HARD, "rejected_check6", "error_check6")
RUNNABLE = (ACCEPTED, HARD)                     # instances of the campaign runs (spec §2)

# check 5 (comparability S_A = S_B, BDD synthesis NONBLOCKING) was removed on 28/10/2026: S_A = S_B holds by
# construction under the restrictions of the framework (theoretical note, Theorem 1). The records written before keep
# their check "5"; the numbering of the other checks is unchanged.
CHECKS = ("1", "2", "3", "4", "6")
CHECK_NAMES = {
    "1": "framework (default mode, MILP rules) + check 4.4 of every automaton",
    "2": "size: uncontrolled states <= limit",
    "3": "non-empty supervisor",
    "4": "blocking exists: uncontrolled > |S_A|",
    "6": "non-trivial: V1 optimum > CP",
}


def write_json_atomic(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, default=str)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    path = Path(path)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def candidate_path(folder: Path) -> Path:
    return Path(folder) / PIPELINE_DIR / CANDIDATE_FILE


def prep_path(folder: Path) -> Path:
    return Path(folder) / PIPELINE_DIR / PREP_FILE


def read_candidate(folder: Path) -> dict | None:
    return read_json(candidate_path(folder))


def write_candidate(folder: Path, record: dict) -> None:
    write_json_atomic(candidate_path(folder), record)


def iter_candidate_folders(root: Path) -> Iterator[Path]:
    """Folders with a candidate record under ``root`` (a GEN folder, a family folder or one candidate folder)."""
    root = Path(root)
    if candidate_path(root).is_file():
        yield root
        return
    for p in sorted(root.rglob(f"{PIPELINE_DIR}/{CANDIDATE_FILE}")):
        yield p.parent.parent


# --------------------------------------------------------------------------- CSV (same format as sct_milp.batch)

CSV_DELIMITER = ";"
CSV_DECIMAL = ","


def fmt(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        text = f"{value:.3f}".rstrip("0").rstrip(".")
        return ("0" if text in ("-0", "") else text).replace(".", CSV_DECIMAL)
    if isinstance(value, str):
        return " | ".join(line.strip() for line in value.splitlines() if line.strip())
    return str(value)


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, delimiter=CSV_DELIMITER)
        w.writeheader()
        for r in rows:
            w.writerow({c: fmt(r.get(c)) for c in columns})
    os.replace(tmp, path)


def read_csv(path: Path) -> list[dict]:
    path = Path(path)
    if not path.is_file():
        return []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh, delimiter=CSV_DELIMITER))


def append_csv_row(path: Path, columns: list[str], row: dict) -> None:
    """Append one row (header first if the file is new); flushed to disk before returning. An existing file keeps its
    own columns, so a file written with fewer columns stays aligned (the other values are not written)."""
    path = Path(path)
    new = not path.is_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not new:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            columns = next(csv.reader(fh, delimiter=CSV_DELIMITER))
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, delimiter=CSV_DELIMITER)
        if new:
            w.writeheader()
        w.writerow({c: fmt(row.get(c)) for c in columns})
        fh.flush()
        os.fsync(fh.fileno())
