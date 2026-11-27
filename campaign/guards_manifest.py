"""@package campaign.guards_manifest
@brief Manifest of the guard files of V2 (``<root>/guards_manifest.csv``): SHA-256 recorded when the guards are made.

@details One row per candidate with a guard file (accepted / hard): the file (relative to the root), its SHA-256
recorded at generation or freezing time (``pipeline/prep.json``, ``guards.sha256``), how it was made, the result of
the guard check on the BDDs and of the V2 reader. The manifest is rebuilt from the prep records, never from the
current files, so a guard file changed afterwards no longer matches. ``campaign.milp`` refuses the V2 runs of an
instance whose ``NAME.xls`` has another hash than its manifest row (``check``).
"""

from __future__ import annotations

from pathlib import Path

from . import paths  # noqa: F401  (sys.path for sct_milp)
from .records import RUNNABLE, iter_candidate_folders, prep_path, read_candidate, read_csv, read_json, write_csv

MANIFEST = "guards_manifest.csv"
COLUMNS = ["instance", "family", "status", "guards_file", "sha256", "rows", "source", "generated_with",
           "recorded", "bdd_check", "bdd_check_algorithm", "closed_loop_with_guards", "S_A", "blocking",
           "v2_reader", "max_dnf_terms", "v2_excluded"]


def manifest_rows(root: Path) -> list[dict]:
    root = Path(root)
    rows = []
    for folder in iter_candidate_folders(root):
        rec = read_candidate(folder)
        prep = read_json(prep_path(folder))
        if rec is None or prep is None or rec["status"] not in RUNNABLE:
            continue
        g = prep.get("guards") or {}
        if not g.get("sha256"):
            continue
        gc = g.get("bdd_check") or {}
        rows.append({
            "instance": rec["name"], "family": rec["family"], "status": rec["status"],
            "guards_file": g.get("file"), "sha256": g["sha256"], "rows": g.get("rows"), "source": g.get("source"),
            "generated_with": " ".join(g.get("args") or []), "recorded": g.get("recorded"),
            "bdd_check": "PASS" if gc.get("ok") else "FAIL", "bdd_check_algorithm": g.get("check_algorithm"),
            "closed_loop_with_guards": gc.get("closed_loop"), "S_A": gc.get("S_A"), "blocking": gc.get("blocking"),
            "v2_reader": g.get("reader") or "readable", "max_dnf_terms": g.get("max_dnf_terms"),
            "v2_excluded": (prep.get("excluded") or {}).get("V2")})
    return sorted(rows, key=lambda r: (r["family"], r["instance"]))


def write_manifest(root: Path) -> Path:
    path = Path(root) / MANIFEST
    write_csv(path, COLUMNS, manifest_rows(root))
    return path


def load(root: Path) -> dict[str, dict] | None:
    """Manifest rows by instance, None if the root has no manifest (then nothing is checked)."""
    path = Path(root) / MANIFEST
    if not path.is_file():
        return None
    return {r["instance"]: r for r in read_csv(path)}


def check(manifest: dict[str, dict] | None, folder: Path, name: str) -> str | None:
    """None if V2 may run; otherwise why it is refused (NAME.xls changed, or not in the manifest)."""
    if manifest is None:
        return None
    from sct_milp.supremica_bdd import sha256
    xls = Path(folder) / f"{name}.xls"
    if not xls.is_file():
        return None                                   # no guard file: V2 is EXCLUDED or NOT_AVAILABLE anyway
    row = manifest.get(name)
    if row is None:
        return f"{xls.name} is not in {MANIFEST}"
    actual = sha256(xls)
    if actual != row["sha256"]:
        return f"SHA-256 of {xls.name} {actual[:12]}... differs from {MANIFEST} {row['sha256'][:12]}..."
    return None
