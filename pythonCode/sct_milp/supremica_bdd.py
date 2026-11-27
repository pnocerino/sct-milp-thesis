"""@package sct_milp.supremica_bdd
@brief Supervisors, checks and V4 precedences from the BDD synthesis of Supremica 2.7.1 (no explicit supervisor).

@details Calls the Nashorn scripts of ``CAMPAIGN/tools/guards_cli`` with ``jjs`` (paths in
``CAMPAIGN/config/campaign.cfg``: SUPREMICA_HOME, JJS; optional BDD_JAVA_XMX, default 2g):
The pipeline uses only the synthesis NONBLOCKING_CONTROLLABLE (S_A):
- ``canonical`` / ``generate_guards``: canonical invocation of export_guards.js (``CANONICAL_GUARD_ARGS``,
  MONOLITHICBDD): counts and guards of V2 (one per edge); export_guards.js is left unchanged, because any change to
  the script changes the text of these guards;
- ``check_guards``: in another JVM (``bdd_check_guards.js``) the same synthesis, the check of the guard file as written
  and, with ``tasks``, the V4 check SD / SS on the BDDs of the supervisor;
- ``bdd_explore.js`` (``explore``): closed loop of NAME_comp.wmod projected on NAME.wmod (V3 check);
- ``synthesis``: any other invocation of export_guards.js (counts only, PARTITIONBDD, scalability); the synthesis type
  NONBLOCKING (S_B, every event controllable) is kept only as a manual tool, the pipeline does not use it.
Every count is computed by ``tools/guards_cli/bdd_lib.js`` (supervisor intersected with the reachable states, closed
loop, blocking states). The runs return the JSON written by the script plus ``process`` (wall seconds and peak
working set of the JVM, exit code).

V4 (``derivation``): the SD / SS pairs of the script on the closed loop of the supervisor (a: start_a enabled in a
reachable state of the supervisor; SD: b completed in every such state; SS: otherwise b started in every such state),
without the pairs where b is an ancestor of a in the precedence graph (``precedence_arcs``), sorted as before; CP_H =
longest path of the graph with the derived arcs (``derive.longest_path``). ``write_derived`` writes
``pipeline/NAME_derived.json`` (the format read by V4 in ``sct_milp.batch``) and ``NAME_derived_auto.txt``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import procs

CAMPAIGN = Path(__file__).resolve().parents[2]
TOOLS = CAMPAIGN / "tools" / "guards_cli"
CONFIG = CAMPAIGN / "config" / "campaign.cfg"
S_A, S_B = "NONBLOCKING_CONTROLLABLE", "NONBLOCKING"       # S_B: manual tool only
ALGORITHMS = ("MONOLITHICBDD", "PARTITIONBDD")
TAG = {S_A: "", S_B: "_SB"}
DERIVED_JSON = "{name}_derived.json"
# State counts of the BDD scripts (bdd_exact.js: exact, BigInteger walk of the BDD): decimal strings in their JSON, int here
COUNT_KEYS = ("uncontrolled_reachable_states", "supervisor_and_reachable_states", "closed_loop_states",
              "closed_loop_blocking_states", "reachable_states", "blocking_states", "projected_states",
              "supervisor_states_exact")
GUARD_CHECK_COUNT_KEYS = ("closed_loop", "S_A", "xor", "blocking")
EXPORT_SCRIPT, EXPORT_SCRIPT_BIG = "export_guards.js", "export_guards_big.js"
PROCESS_KEYS = ("exit_code", "wall_s", "peak_mem_mb", "xmx", "xss", "retried_after_out_of_memory_with")
# Keys that replace the ones of campaign.cfg in this process (BDD_JAVA_XMX, BDD_JAVA_XSS, BDD_JAVA_XMX_RETRY): the large
# graphs (campaign.large_gen) need another JVM than the campaign. Empty: campaign.cfg alone.
JVM_OVERRIDES: dict[str, str] = {}
# Outside Windows the JVM gets the line separator and the charset of Windows: export_guards.js writes the guard file
# with BufferedWriter.newLine / FileWriter, so the file (and its SHA-256 in guards_manifest.csv) is byte-identical to
# the one written on the PC. Nothing changes on Windows.
POSIX_JVM_FLAGS = () if sys.platform == "win32" else ("-J-Dline.separator=\r\n", "-J-Dfile.encoding=Cp1252")


class BddError(RuntimeError):
    """The script failed, timed out or wrote no result."""


def exact_counts(res: dict) -> dict:
    """Converts in place the state counts of a BDD script result (decimal strings, exact beyond 2^63; None when the
    count was not computed, e.g. with --no-uncontrolled-reach) to int; numbers of older files are accepted too."""
    for k in COUNT_KEYS:
        if res.get(k) is not None:
            res[k] = int(res[k])
    gc = res.get("guard_check")
    if gc:
        for k in GUARD_CHECK_COUNT_KEYS:
            if gc.get(k) is not None:
                gc[k] = int(gc[k])
    if res.get("derive"):
        res["derive"]["e_sizes"] = {k: int(v) for k, v in res["derive"]["e_sizes"].items()}
    return res


def config() -> dict[str, str]:
    cfg = {}
    for raw in CONFIG.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip()
    return cfg


def _peak_working_set_mb(handle) -> float | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32")
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    if not k32.K32GetProcessMemoryInfo(wintypes.HANDLE(int(handle)), ctypes.byref(pmc), pmc.cb):
        return None
    return pmc.PeakWorkingSetSize / 2**20


def run_jjs(script: str, args: list[str], timeout: float | None = None, xmx: str | None = None) -> dict:
    """Run one Nashorn script of tools/guards_cli; returns {exit_code, wall_s, peak_mem_mb, output, timeout, xmx}.
    A run that ends with java.lang.OutOfMemoryError is run once more with the heap BDD_JAVA_XMX_RETRY (default 6g)."""
    cfg = {**config(), **JVM_OVERRIDES}
    first = xmx or cfg.get("BDD_JAVA_XMX", "2g")
    res = _run_jjs_once(cfg, script, args, timeout, first)
    retry = cfg.get("BDD_JAVA_XMX_RETRY", "6g")
    if res["exit_code"] != 0 and "OutOfMemoryError" in res["output"] and retry != first:
        res = _run_jjs_once(cfg, script, args, timeout, retry)
        res["retried_after_out_of_memory_with"] = first
    return res


def _run_jjs_once(cfg: dict, script: str, args: list[str], timeout: float | None, xmx: str) -> dict:
    home = cfg["SUPREMICA_HOME"]
    xss = cfg.get("BDD_JAVA_XSS")
    cmd = [cfg["JJS"], f"-J-Xmx{xmx}", *([f"-J-Xss{xss}"] if xss else []), f"-J-Djava.library.path={home}",
           *POSIX_JVM_FLAGS, "-cp", str(Path(home) / "Supremica.jar"), str(TOOLS / script), "--", *map(str, args)]
    t0 = time.perf_counter()
    p = procs.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                    errors="replace")
    timed_out = False
    try:
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            out, _ = p.communicate()
            timed_out = True
    finally:
        procs.done(p)
    if not timed_out:
        procs.check_child(p.returncode)          # stopped by the pipeline: not a failed synthesis
    procs.check()
    wall = time.perf_counter() - t0
    peak = _peak_working_set_mb(p._handle) if sys.platform == "win32" else None
    return {"exit_code": p.returncode, "wall_s": wall, "peak_mem_mb": peak, "output": out or "", "timeout": timed_out,
            "xmx": xmx, "xss": xss}


def synthesis(wmod: Path, out_dir: Path, synth_type: str = S_A, algorithm: str = "MONOLITHICBDD",
              guards: bool | None = None, check_guards: bool | None = None, tasks: list[dict] | None = None,
              supremica_reach: bool = False, timeout: float | None = None, xmx: str | None = None,
              big: bool = False, uncontrolled_reach: bool = True) -> dict:
    """One run of export_guards.js; returns its ``<NAME>_cli<TAG>_bdd.json`` with ``process`` (raises BddError).
    ``big``: export_guards_big.js instead, for modules too big for export_guards.js: exact counts (the double of JavaBDD
    overflows beyond about 1100 BDD variables) and cheaper BDD operations after the synthesis. Its guards are NOT the
    text of export_guards.js (any change of the source changes it, work/bdd_exact_notes.md): never for guards that are
    frozen or recorded. ``uncontrolled_reach`` False (implies ``big``): option --no-uncontrolled-reach, the reachable
    states of the uncontrolled system (only used to count them) and check 4 are skipped:
    ``uncontrolled_reachable_states`` and ``supervisor_and_reachable_states`` are None, ``check4`` "skipped"."""
    wmod, out_dir = Path(wmod), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = wmod.stem
    args = [wmod, out_dir, "--algorithm", algorithm, "--synth-type", synth_type,
            "--supremica-reach", str(supremica_reach).lower()]
    if guards is not None:
        args += ["--guards", str(guards).lower()]
    if check_guards is not None:
        args += ["--check-guards", str(check_guards).lower()]
    if tasks is not None:
        args += ["--derive", _tasks_file(out_dir / f"{name}_cli{TAG[synth_type]}_v4_tasks.json", tasks)]
    if not uncontrolled_reach:
        args.append("--no-uncontrolled-reach")
    return _export(wmod, out_dir, synth_type, algorithm, args, timeout, xmx,
                   EXPORT_SCRIPT_BIG if big or not uncontrolled_reach else EXPORT_SCRIPT)


def _tasks_file(path: Path, tasks: list[dict]) -> Path:
    """The V4 tasks ([{task, start, plant, initial, completed}]) as the JSON file of the option --derive."""
    path.write_text(json.dumps(tasks), encoding="utf-8")
    return path


def _export(wmod: Path, out_dir: Path, synth_type: str, algorithm: str, args: list, timeout: float | None,
            xmx: str | None = None, script: str = EXPORT_SCRIPT) -> dict:
    name = wmod.stem
    result_file = out_dir / f"{name}_cli{TAG[synth_type]}_bdd.json"
    result_file.unlink(missing_ok=True)
    proc = run_jjs(script, args, timeout, xmx)
    (out_dir / f"{name}_cli{TAG[synth_type]}_console.txt").write_text(proc["output"], encoding="utf-8")
    if proc["timeout"]:
        raise BddError(f"{synth_type} {algorithm}: timeout after {timeout} s")
    if proc["exit_code"] != 0 or not result_file.is_file():
        lines = [l for l in proc["output"].splitlines() if l.strip()]
        raise BddError(f"{synth_type} {algorithm}: {script} exit {proc['exit_code']}: "
                       + (" | ".join(lines[-3:]) if lines else "no output"))
    res = exact_counts(json.loads(result_file.read_text(encoding="utf-8")))
    res["process"] = {k: proc.get(k) for k in PROCESS_KEYS}
    result_file.write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


# --------------------------------------------------------------------------- guards of V2 (canonical invocation)

# The text of the guards depends on how the run of export_guards.js unfolds, even on options that act after the
# generation (work/bdd_migration/guard_text_variability.md). The guards of V2 are therefore always generated by one
# JVM with exactly these arguments after <NAME.wmod> <out_dir>, and the SHA-256 of the file is recorded; they are
# checked by another JVM (bdd_check_guards.js), which does not write them. The text also changes with the source of
# export_guards.js (28/10/2026: a block added after the guards changed the canonical file of 38 of 52 instances), so
# the script is not changed and V4 is computed in the JVM of the check (check_guards with tasks).
CANONICAL_GUARD_ARGS = ("--mode", "per-edge", "--algorithm", "MONOLITHICBDD", "--synth-type", "NONBLOCKING_CONTROLLABLE",
                        "--guards", "true", "--check-guards", "false")
CANONICAL_ARGS_TEXT = ["export_guards.js", "<NAME.wmod>", "<out_dir>", *CANONICAL_GUARD_ARGS]


def sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def guard_rows(xls: Path) -> int:
    return sum(1 for l in Path(xls).read_text(encoding="utf-8", errors="replace").splitlines()[2:] if l.strip())


def canonical(wmod: Path, out_dir: Path, timeout: float | None = None, algorithm: str = "MONOLITHICBDD",
              big: bool = False, uncontrolled_reach: bool = True) -> dict:
    """
    Canonical invocation of export_guards.js (S_A, MONOLITHICBDD): counts and guards of V2. Returns the JSON of the run
    (counts, ``process``) with ``guards`` = {xls, sha256, rows, args}, or ``guards`` None when no guard file was
    written (empty supervisor). ``algorithm`` PARTITIONBDD: the same arguments with that algorithm, only when the
    canonical run does not finish on a large graph (``campaign.large_gen``, which records it). ``big``: export_guards_big.js
    (exact counts; its guards are not the text of export_guards.js, see ``synthesis``); ``uncontrolled_reach`` False
    (implies ``big``): the same with --no-uncontrolled-reach.
    """
    wmod, out_dir = Path(wmod), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    xls = out_dir / f"{wmod.stem}_cli.xls"
    xls.unlink(missing_ok=True)
    guard_args = tuple(algorithm if a == "MONOLITHICBDD" else a for a in CANONICAL_GUARD_ARGS)
    if not uncontrolled_reach:
        guard_args += ("--no-uncontrolled-reach",)
    script = EXPORT_SCRIPT_BIG if big or not uncontrolled_reach else EXPORT_SCRIPT
    res = _export(wmod, out_dir, S_A, algorithm, [wmod, out_dir, *guard_args], timeout, None, script)
    res["guards"] = ({"xls": str(xls), "sha256": sha256(xls), "rows": guard_rows(xls),
                      "args": [script, "<NAME.wmod>", "<out_dir>", *guard_args]}
                     if xls.is_file() else None)
    return res


def generate_guards(wmod: Path, out_dir: Path, timeout: float | None = None, algorithm: str = "MONOLITHICBDD",
                    big: bool = False, uncontrolled_reach: bool = True) -> dict:
    """Guards of V2 with the canonical invocation; returns {xls, sha256, rows, args, process, result} (raises BddError,
    also when no guard file is written). ``result``: the JSON of the run (counts)."""
    try:
        res = canonical(wmod, out_dir, timeout, algorithm, big, uncontrolled_reach)
    except BddError as exc:
        raise BddError(f"canonical guard generation: {exc}") from None
    if res["guards"] is None:
        raise BddError(f"canonical guard generation: no guard file (supervisor states {res.get('supremica_supervisor_states')})")
    return {**res["guards"], "process": res["process"], "result": res}


def check_guards(wmod: Path, xls: Path, out_json: Path, algorithm: str = "MONOLITHICBDD",
                 timeout: float | None = None, tasks: list[dict] | None = None,
                 uncontrolled_reach: bool = True) -> dict:
    """Guard check on the BDDs of an existing guard file (bdd_check_guards.js); the file is not changed. With
    ``tasks`` the same JVM makes the V4 check on the BDDs of S_A (``derive`` in the result, read by ``derivation``).
    ``uncontrolled_reach`` False: --no-uncontrolled-reach, ``uncontrolled_reachable_states`` None, ``check4`` "skipped".
    The counts are exact (bdd_exact.js); the file ``out_json`` is rewritten with them as int."""
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.unlink(missing_ok=True)
    args = [wmod, xls, out_json, "--algorithm", algorithm]
    if tasks is not None:
        args += ["--derive", _tasks_file(out_json.with_name(out_json.stem + "_v4_tasks.json"), tasks)]
    if not uncontrolled_reach:
        args.append("--no-uncontrolled-reach")
    proc = run_jjs("bdd_check_guards.js", args, timeout)
    if proc["timeout"] or proc["exit_code"] != 0 or not out_json.is_file():
        lines = [l for l in proc["output"].splitlines() if l.strip()]
        raise BddError(f"bdd_check_guards.js exit {proc['exit_code']}{' (timeout)' if proc['timeout'] else ''}: "
                       + (" | ".join(lines[-3:]) if lines else "no output"))
    res = exact_counts(json.loads(out_json.read_text(encoding="utf-8")))
    out_json.write_text(json.dumps(res, indent=1), encoding="utf-8")
    res["process"] = {k: proc.get(k) for k in PROCESS_KEYS}
    return res


def explore(wmod: Path, out_json: Path, project: Path | None = None, algorithm: str = "MONOLITHICBDD",
            timeout: float | None = None) -> dict:
    """Closed loop of a module on the BDDs (bdd_explore.js), optionally projected on the components of ``project``."""
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.unlink(missing_ok=True)
    args = [wmod, out_json, "--algorithm", algorithm] + (["--project", project] if project is not None else [])
    proc = run_jjs("bdd_explore.js", args, timeout)
    if proc["timeout"] or proc["exit_code"] != 0 or not out_json.is_file():
        lines = [l for l in proc["output"].splitlines() if l.strip()]
        raise BddError(f"bdd_explore.js exit {proc['exit_code']}{' (timeout)' if proc['timeout'] else ''}: "
                       + (" | ".join(lines[-3:]) if lines else "no output"))
    res = exact_counts(json.loads(out_json.read_text(encoding="utf-8")))
    res["process"] = {k: proc.get(k) for k in PROCESS_KEYS}
    return res


def blocking_exists(check: dict) -> bool:
    """Check 4 from a ``check_guards`` result (``blocking_exit`` of bdd_check_guards.js): True iff a controllable arc
    leaves the closed loop of S_A, i.e. a blocking state is reachable. An uncontrollable arc that leaves it contradicts
    the controllability of S_A and is an error."""
    exits = check.get("blocking_exit")
    if exits is None:
        raise BddError("the BDD run has no blocking_exit result (bdd_check_guards.js older than 26/11/2026)")
    if exits["uncontrollable"]:
        raise BddError(f"S_A is not controllable: uncontrollable events {exits['uncontrollable'][:10]} leave it")
    return bool(exits["controllable"])


# --------------------------------------------------------------------------- V4

def v4_tasks(automata, system, task_data) -> list[dict]:
    """Single-execution tasks (task_type single, simple form) with their plant, initial and completed location."""
    from .derive import single_tasks
    out = []
    for j in single_tasks(system, task_data):
        t = system.tasks[j]
        plant = automata[t.plant]
        [completed] = {e.dst for e in plant.edges if e.event == t.done}
        out.append({"task": j, "start": t.start, "plant": t.plant, "initial": plant.initial, "completed": completed})
    return out


@dataclass
class Derivation:
    inequalities: list[tuple[str, str, str]]
    supervisor_states: int
    seconds: float
    derived_critical_path: float
    critical_path: float
    e_sizes: dict[str, int] = field(default_factory=dict)
    discarded_ancestor: int = 0
    algorithm: str | None = None
    synthesis_type: str | None = None
    script: str | None = None


def derivation(run: dict, automata, system) -> Derivation:
    """V4 inequalities from a run with the V4 check (``run['derive']``; in the pipeline the guard check of
    ``check_guards`` with tasks, synthesis S_A): ancestor filter, order and CP_H."""
    from .derive import ancestors_of, longest_path, task_key
    from .preprocessing import precedence_arcs
    raw = run.get("derive")
    if raw is None:
        raise BddError("the BDD run has no V4 result (run it with tasks)")
    for a, n in raw["e_sizes"].items():
        if int(n) == 0:
            raise ValueError(f"task {a}: start_{a} is never enabled in the supervisor")
    arcs = precedence_arcs(automata)
    anc = ancestors_of(arcs)
    ineq, discarded = [], 0
    for a, kind, b in raw["pairs"]:
        if b in anc.get(a, set()):
            discarded += 1
            continue
        ineq.append((a, kind, b))
    ineq.sort(key=lambda x: (x[1] != "done", task_key(x[0]), task_key(x[2])))
    return Derivation(inequalities=ineq, supervisor_states=int(run["closed_loop_states"]),
                      seconds=run.get("process", {}).get("wall_s") or 0.0,
                      derived_critical_path=longest_path(system, arcs, ineq),
                      critical_path=longest_path(system, arcs, []),
                      e_sizes={k: int(v) for k, v in raw["e_sizes"].items()}, discarded_ancestor=discarded,
                      algorithm=run.get("algorithm"), synthesis_type=run.get("synthesis_type"),
                      script="export_guards.js" if "mode" in run else "bdd_check_guards.js")


def write_derived(folder: Path, name: str, d: Derivation, pipeline_dir: str = "pipeline") -> Path:
    """``<folder>/pipeline/NAME_derived.json`` (read by V4) and ``<folder>/NAME_derived_auto.txt``."""
    from .derive import format_inequalities
    folder = Path(folder)
    lines = format_inequalities(d.inequalities)
    path = folder / pipeline_dir / DERIVED_JSON.format(name=name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"instance": name, "critical_path": d.critical_path, "derived_critical_path": d.derived_critical_path,
            "supervisor_states": d.supervisor_states, "seconds": d.seconds, "discarded_ancestor": d.discarded_ancestor,
            "inequalities": [list(x) for x in d.inequalities], "text": lines,
            "source": f"Supremica BDD synthesis {d.synthesis_type} ({d.algorithm}), SD/SS on the BDDs of the "
                      f"supervisor ({d.script})",
            "e_sizes": d.e_sizes}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    (folder / f"{name}_derived_auto.txt").write_text(
        f"# Derived time inequalities for {name} (SD/SS on the BDDs of the supervisor {d.synthesis_type}, "
        f"Supremica {d.algorithm}).\n" + "".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def read_derived(folder: Path, name: str, pipeline_dir: str = "pipeline") -> dict | None:
    path = Path(folder) / pipeline_dir / DERIVED_JSON.format(name=name)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
