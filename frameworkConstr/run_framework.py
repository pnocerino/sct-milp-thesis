"""@package run_framework
@brief Entry point of the constraint framework, to be run with the Run button of the IDE.

@details Set the PARAMETERS below and run this file. For every instance:
1. the constraint file is looked up (explicit path, then the constraint folders, then next to the JSON);
2. ``automationSupremica.py`` writes one ``.wmod`` with the task plants, the precedences and the SPEC
   automata of the constraints (checks of spec §4 and §4.4 in the generation report);
   an instance without a constraint file gets plants and precedences only, as with the original script;
3. the generated module is verified (``verification.py``): one event per edge, non-empty supervisor,
   blocking exists, S_A = S_B, and, if a reference module exists, same behaviour as the reference.

Output:
- ``OUT_DIR = None``: NAME.wmod and NAME_generation_report.txt in the folder of each instance JSON;
- otherwise ``OUT_DIR/NAME/`` with NAME.json, NAME.constraints, NAME.wmod, NAME_generation_report.txt;
- the summary of the run in SUMMARY_FILE.
Relative paths are relative to the folder of this file. An existing NAME.wmod not written by the
framework is replaced only with BACKUP_EXISTING_WMOD = True, and then kept as NAME.wmod.orig.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from automationSupremica import generate_instance  # noqa: E402
from constraints.framework import mode_name  # noqa: E402

# ============================================================================ PARAMETERS

# --- Instances
# Folder searched (with its sub-folders) for the instance JSON files (keys "tau" and "predecessors").
INSTANCES_ROOT = r"..\instances\extended"

# Instances to process. Each entry is one of:
#   - an instance name, e.g. "MERTENS_1": the file MERTENS_1.json under INSTANCES_ROOT;
#   - the path of a JSON file, e.g. r"C:\...\MERTENS_1.json";
#   - the path of an instance folder, e.g. r"..\instances\extended\JACKSON" (it must contain MERTENS_1.json).
# None: every instance JSON under INSTANCES_ROOT.
INSTANCES = ["MANSOOR"]

# --- Constraint files: for the instance NAME the first one that exists is used
# 1. explicit path of the constraint file of an instance
CONSTRAINT_FILES = {
    # "MERTENS_1": r"C:\...\my_rules.constraints",
}
# 2. NAME.constraints in one of these folders, in this order
CONSTRAINT_DIRS = [r"..\instances\constraints"]
# 3. NAME.constraints next to the instance JSON
# No constraint file found: plants and precedences only.

# --- Output
# None: NAME.wmod is written in the folder of the instance (JACKSON\JACKSON.wmod, ...).
# A folder: everything is written in OUT_DIR\NAME\ (copies of the JSON and of the constraint file).
OUT_DIR = r"..\work\framework"
# An existing NAME.wmod not written by the framework (e.g. by the original script):
# True: it is kept as NAME.wmod.orig and replaced; False: the instance is skipped (REFUSED).
BACKUP_EXISTING_WMOD = False
# Summary of the run.
SUMMARY_FILE = r"..\work\framework\generation_summary.txt"
# False: framework for the MILP. The rules needed by the MILP are applied: constraints failing the admissibility
#        checks (spec §4.2, §4.3) or the check of §4.4 are rejected, and the verification requires S_A = S_B.
# True:  pure framework, without the MILP rules. Only syntax and semantic errors (unknown task, atom not allowed on
#        a cyclic task, ...) reject a constraint; admissibility violations and §4.4 failures are notes of the report,
#        S_A = S_B and "blocking exists" are reported but not checked. The .wmod is fine for Supremica, not
#        necessarily for the MILP.
PURE_FRAMEWORK = False
# Only with PURE_FRAMEWORK = False. True: constraints failing the admissibility checks are generated anyway and
# labelled ROBUSTNESS (test of robustness of the MILP).
ROBUSTNESS = False

# --- Verification of the generated modules
VERIFY = True
# Reference modules: REFERENCE_ROOT\NAME\NAME.wmod (e.g. the hand-written ones). None: no reference.
REFERENCE_ROOT = None
# Expected (uncontrolled states, supervisor states); instances not listed are not compared.
EXPECTED = {
    "MERTENS_1": (131, 53),
    "BOWMAN8": (61, 53),
    "JAESCHKE": (68, 50),
}
# The verification enumerates the state space: it stops beyond this number of states.
MAX_STATES = 2_000_000

# ============================================================================ RUN


@dataclass
class Config:
    instances_root: Path | None
    instances: list[str] | None
    constraint_files: dict[str, str] = field(default_factory=dict)
    constraint_dirs: list[str] = field(default_factory=list)
    out_dir: Path | None = None
    summary_file: Path = BASE_DIR / "generation_summary.txt"
    backup_existing: bool = False
    robustness: bool = False
    pure: bool = False
    verify: bool = True
    reference_root: Path | None = None
    expected: dict[str, tuple[int, int]] = field(default_factory=dict)
    max_states: int = MAX_STATES


def _path(p) -> Path | None:
    if p is None:
        return None
    p = Path(p)
    return (p if p.is_absolute() else BASE_DIR / p).resolve()


def config_from_parameters() -> Config:
    return Config(instances_root=_path(INSTANCES_ROOT), instances=INSTANCES,
                  constraint_files=dict(CONSTRAINT_FILES), constraint_dirs=list(CONSTRAINT_DIRS),
                  out_dir=_path(OUT_DIR), summary_file=_path(SUMMARY_FILE),
                  backup_existing=BACKUP_EXISTING_WMOD, robustness=ROBUSTNESS, pure=PURE_FRAMEWORK, verify=VERIFY,
                  reference_root=_path(REFERENCE_ROOT), expected=dict(EXPECTED), max_states=MAX_STATES)


def _is_instance_json(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and {"tau", "predecessors"} <= set(data)


def find_instances(cfg: Config) -> list[Path]:
    """Instance JSON files selected by ``cfg.instances``; ``ValueError`` if one is missing or ambiguous."""
    by_name: dict[str, list[Path]] | None = None

    def index() -> dict[str, list[Path]]:
        nonlocal by_name
        if by_name is None:
            if cfg.instances_root is None or not cfg.instances_root.is_dir():
                raise ValueError(f"INSTANCES_ROOT '{cfg.instances_root}' is not a folder")
            by_name = {}
            for p in sorted(cfg.instances_root.rglob("*.json")):
                if (cfg.out_dir is not None and cfg.out_dir in p.parents) or not _is_instance_json(p):
                    continue
                by_name.setdefault(p.stem, []).append(p)
        return by_name

    if cfg.instances is None:
        found = []
        for name, paths in index().items():
            if len(paths) > 1:
                raise ValueError(f"instance '{name}' found twice: {[str(p) for p in paths]}")
            found.append(paths[0])
        return found

    found = []
    for entry in cfg.instances:
        p = _path(entry)
        if p.is_file():
            json_path = p
        elif p.is_dir():
            json_path = p / f"{p.name}.json"
            if not json_path.is_file():
                raise ValueError(f"instance folder '{p}' has no {p.name}.json")
        else:
            paths = index().get(str(entry), [])
            if len(paths) != 1:
                raise ValueError(f"instance '{entry}': " + (f"found twice: {[str(x) for x in paths]}" if paths
                                 else f"no {entry}.json under INSTANCES_ROOT '{cfg.instances_root}'"))
            json_path = paths[0]
        if not _is_instance_json(json_path):
            raise ValueError(f"'{json_path}' is not an instance JSON (keys 'tau' and 'predecessors')")
        found.append(json_path)
    names = [p.stem for p in found]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError(f"instances with the same name: {duplicates}")
    return found


def find_constraints(name: str, json_path: Path, cfg: Config) -> Path | None:
    if name in cfg.constraint_files:
        p = _path(cfg.constraint_files[name])
        if not p.is_file():
            raise ValueError(f"CONSTRAINT_FILES['{name}']: '{p}' does not exist")
        return p
    for folder in cfg.constraint_dirs:
        p = _path(folder) / f"{name}.constraints"
        if p.is_file():
            return p
    p = json_path.parent / f"{name}.constraints"
    return p if p.is_file() else None


def run(cfg: Config) -> tuple[bool, str]:
    """Generate and verify every selected instance; return (all fine, summary text)."""
    lines = ["Constraint framework: generation and verification", "",
             f"instances root : {cfg.instances_root}",
             f"output folder  : {cfg.out_dir or 'folder of each instance JSON'}",
             f"mode           : {mode_name(cfg.robustness, cfg.pure)}",
             f"reference root : {cfg.reference_root}", ""]
    table, details = [], []
    all_ok = True
    if cfg.out_dir is not None:
        cfg.out_dir.mkdir(parents=True, exist_ok=True)
    for json_path in find_instances(cfg):
        name = json_path.stem
        constraints = find_constraints(name, json_path, cfg)
        res = generate_instance(json_path, constraints, cfg.out_dir, cfg.robustness,
                                backup_existing=cfg.backup_existing, pure=cfg.pure)
        details += [f"== {name}", f"  JSON        : {json_path}", f"  constraints : {constraints or 'none'}"]
        if res.status == "GENERATED":
            details.append(f"  .wmod       : {res.wmod_path}")
            if res.message:
                details.append(f"  note        : {res.message}")
        if res.status != "GENERATED":
            all_ok = False
            table.append((name, res.status, "-"))
            details += [f"  {res.status}: {res.message}"]
            if res.report is not None:
                details += ["  " + line for line in res.report.text().splitlines()]
            details.append("")
            continue

        names = [a.name for a in res.report.automata] if res.report else []
        if res.report is not None:
            details += [f"  {e.constraint.kind} {e.constraint.name}: {e.status}, "
                        + (f"{len(e.automaton.states)} states, {len(e.automaton.edges)} edges, check 4.4 "
                           f"{'PASSED' if e.done_check.ok else 'FAILED'}" if e.automaton else "not generated")
                        for e in res.report.entries]
        verdict = "-"
        if cfg.verify:
            from verification import verify
            ref = None
            if cfg.reference_root is not None:
                cand = cfg.reference_root / name / f"{name}.wmod"
                ref = cand if cand.is_file() and cand.resolve() != res.wmod_path.resolve() else None
            try:
                v = verify(res.wmod_path, names, ref, cfg.expected.get(name), cfg.max_states, milp=not cfg.pure)
                details += v.lines()
                verdict = "PASS" if v.ok else "FAIL"
                all_ok &= v.ok
            except Exception as exc:
                details.append(f"  verification ERROR {type(exc).__name__}: {exc}")
                verdict, all_ok = "ERROR", False
        table.append((name, "GENERATED" + ("" if constraints else " (no constraints)"), verdict))
        details.append("")

    width = max([len(n) for n, _, _ in table] + [8])
    lines += [f"{'instance':<{width}}  {'generation':<28}  verification"]
    lines += [f"{n:<{width}}  {s:<28}  {v}" for n, s, v in table]
    lines += ["", *details]
    text = "\n".join(lines) + "\n"
    cfg.summary_file.write_text(text, encoding="utf-8")
    return all_ok, text


if __name__ == "__main__":
    ok, summary = run(config_from_parameters())
    print(summary)
    sys.exit(0 if ok else 1)
