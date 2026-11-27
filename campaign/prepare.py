"""@package campaign.prepare
@brief Pipeline steps without Gurobi (spec §2.1-§2.4) for the candidates that passed checks 1-4.

@details For every candidate folder ``NAME/`` (status pending_milp, accepted or hard). Every supervisor comes from
Supremica; nothing is synthesized in Python:
1. module ``NAME.wmod``: already written by the generator;
2. the synthesis NONBLOCKING_CONTROLLABLE of the candidate (``canonical_step``; no synthesis NONBLOCKING, S_B):
   canonical invocation of the guards (``supremica_bdd.canonical``: MONOLITHICBDD, one guard per edge, fixed
   arguments ``CANONICAL_GUARD_ARGS``, own JVM), then the JVM of the guard check (``bdd_check_guards.js``), which also
   makes the V4 check on the BDDs of S_A (``pipeline/NAME_derived.json``). The files of the generator
   (``pipeline/bdd/``) are reused when the guard file has the hash of the record; otherwise both runs are made here;
3. guards (V2): SHA-256 of the canonical guard file recorded; the
   guard check on the BDDs in the other JVM (``bdd_check_guards.js``): the closed loop with the guard rows as written has
   the same states as S_A, the same enabled events in every state and no blocking state. Then the reader of V2
   (``sct_milp.io_guards.load_guards``) must read the rows (a DNF of more than V2_MAX_DNF_TERMS terms,
   config/campaign.cfg, is not readable). PASS: ``NAME.xls`` and ``NAME_synthesis_log.txt`` are copied into the folder;
   FAIL: V2 is excluded with the error. ``<root>/guards_manifest.csv`` (``campaign.guards_manifest``) is rebuilt from
   the recorded hashes; the runner refuses V2 when ``NAME.xls`` does not match it;
4. compositional supervisors (V3): ``tools/guards_cli/export_supervisors.cmd`` (Waters CLI, MustL / MinSync), merged
   with NAME.wmod by ``merge_cli_supervisors.py`` (V3 reader check), then on the BDDs (``bdd_explore.js``): closed loop
   of NAME_comp.wmod projected on the components of NAME.wmod = |S_A| states, no blocking state. PASS:
   ``NAME_comp.wmod`` and ``NAME_comp_synthesis_log.txt`` are copied into the folder; FAIL: V3 is excluded.
Raw outputs are in ``pipeline/cli/``; the state counts in ``pipeline/NAME_states.json``; the outcome in
``pipeline/prep.json``, written last: a candidate with ``prep.json`` is skipped (resumable). The CLI supervisors are
called through the .cmd script (Windows) or the .sh script (Linux), which read ``config/campaign.cfg``.

Usage: python -m campaign.prepare [--root GEN] [--instances NAME ...] [--algorithm MONOLITHICBDD|PARTITIONBDD]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import paths
from .config import GeneratorConfig
from .records import (ACCEPTED, HARD, PENDING_MILP, PIPELINE_DIR, iter_candidate_folders, prep_path, read_candidate,
                      read_json, write_json_atomic)

from sct_milp import procs  # noqa: E402
from sct_milp import supremica_bdd as sb  # noqa: E402
from sct_milp.io_instance import _instance_files, load_comp_automata, load_task_data  # noqa: E402
from sct_milp.io_wmod import parse_wmod  # noqa: E402
from sct_milp.preprocessing import build_system  # noqa: E402

PREPARABLE = (PENDING_MILP, ACCEPTED, HARD)
SUP_LINE = re.compile(r"V3 reader: OK, supervisors (.*)")


SUPERVISORS_SCRIPT = "export_supervisors.cmd" if sys.platform == "win32" else "export_supervisors.sh"


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    """Run a script of tools/guards_cli (.cmd on Windows, .sh with bash elsewhere); a timeout kills the whole tree."""
    posix = sys.platform != "win32"
    if posix and str(cmd[0]).endswith(".sh"):
        cmd = ["bash", *map(str, cmd)]
    env = {**os.environ, "PYTHON": sys.executable}          # the .sh script runs merge_cli_supervisors.py with it
    # own process group on POSIX (as before), so that a timeout or the pipeline's SIGTERM reaches the java child
    p = procs.popen(cmd, own_group=posix, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                    errors="replace", env=env)
    try:
        out, err = p.communicate(timeout=timeout)
        procs.check_child(p.returncode)
    except subprocess.TimeoutExpired:
        # the whole tree: killing the shell alone leaves its java child alive, holding the pipes open
        if posix:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        out, err = p.communicate()
        procs.check()
        return -1, f"{out or ''}{err or ''}\ntimeout after {timeout} s"
    finally:
        procs.done(p)
    return p.returncode, (out or "") + (err or "")


def supervisors_step(folder: Path, name: str, cli: Path, timeout: float, s_a: int, algorithm: str) -> dict:
    """CLI supervisors, merge + V3 reader (merge_cli_supervisors.py), closed loop on the BDDs = |S_A|."""
    t0 = time.perf_counter()
    code, out = _run([str(paths.TOOLS / SUPERVISORS_SCRIPT), str(folder / f"{name}.wmod"), str(cli),
                      "--no-check"], timeout)
    res = {"ok": False, "exit_code": code, "seconds": None, "detail": None, "closed_loop": None, "S_A": s_a,
           "blocking": None, "supervisors": None}
    comp = cli / f"{name}_comp.wmod"
    if code == 0 and comp.is_file():
        try:
            base = parse_wmod(str(folder / f"{name}.wmod"))
            cm = load_comp_automata(comp, base)                      # V3 reader
            res["supervisors"] = str([(a["name"], a["num_states"]) for a in cm.additional])
            out += f"\nV3 reader: OK, supervisors {res['supervisors']}\n"
            e = sb.explore(comp, cli / f"{name}_comp_bdd.json", project=folder / f"{name}.wmod", algorithm=algorithm,
                           timeout=timeout)
            res.update(closed_loop=int(e["projected_states"]), blocking=int(e["blocking_states"]),
                       comp_reachable=int(e["reachable_states"]), bdd=e["process"])
            ok = res["closed_loop"] == s_a and res["blocking"] == 0
            line = (f"closed loop (BDD) {res['closed_loop']}, |S_A| {s_a}, blocking {res['blocking']} -> "
                    f"{'PASS' if ok else 'FAIL'}")
            out += line + "\n"
            res["ok"] = ok
            res["detail"] = f"closed loop {res['closed_loop']} = |S_A| {s_a}, blocking 0 (BDD)" if ok else line
        except Exception as exc:
            res["detail"] = f"V3 check failed: {type(exc).__name__}: {exc}"[:500]
    else:
        lines = [l for l in out.splitlines() if l.strip()]
        res["detail"] = (f"{SUPERVISORS_SCRIPT} exit {code}: " + (lines[-1] if lines else "no output"))[:500]
    (cli / "supervisors_check.txt").write_text(out, encoding="utf-8")
    if res["ok"]:
        shutil.copyfile(comp, folder / f"{name}_comp.wmod")
        log = cli / f"{name}_comp_cli_synthesis_log.txt"
        if log.is_file():
            shutil.copyfile(log, folder / f"{name}_comp_synthesis_log.txt")
    res["seconds"] = time.perf_counter() - t0
    return res


def canonical_step(folder: Path, name: str, rec: dict, timeout: float, algorithm: str) -> tuple[dict, dict]:
    """
    @brief The synthesis NONBLOCKING_CONTROLLABLE of the candidate: canonical invocation of the guards and the JVM of
           the guard check with the V4 check (``supremica_bdd.check_guards`` with tasks). The files of the generator
           (``pipeline/bdd/``, hash in ``rec['guards']``) are reused when the guard file still has the recorded hash,
           the check was made with ``algorithm`` and ``pipeline/NAME_derived.json`` exists; otherwise both runs are
           made here (same folder) and ``NAME_derived.json`` is written if missing. Returns (generated, check):
           generated = {xls, sha256, rows, args, process, source}, check = the JSON of the check JVM.
    """
    bdd = folder / PIPELINE_DIR / "bdd"
    wmod = folder / f"{name}.wmod"
    g = rec.get("guards") or {}
    xls = folder / g["file"] if g.get("file") else None
    chk = read_json(folder / g["check_file"]) if g.get("check_file") else None
    if xls is not None and xls.is_file() and sb.sha256(xls) == g.get("sha256") and chk is not None and \
            chk.get("algorithm") == algorithm and sb.read_derived(folder, name, PIPELINE_DIR) is not None:
        return ({"xls": str(xls), "sha256": g["sha256"], "rows": g["rows"], "args": g["args"], "process": None,
                 "source": "canonical generation of the generator (pipeline/bdd)"}, chk | {"process": None})
    automata = parse_wmod(str(wmod))
    task_data = load_task_data(folder / f"{name}.json")
    system = build_system(automata, task_data.durations)
    out = sb.generate_guards(wmod, bdd, timeout)
    check = sb.check_guards(wmod, Path(out["xls"]), bdd / f"{name}_guard_check_bdd.json", algorithm, timeout,
                            tasks=sb.v4_tasks(automata, system, task_data))
    if sb.read_derived(folder, name, PIPELINE_DIR) is None or not (folder / f"{name}_derived_auto.txt").is_file():
        sb.write_derived(folder, name, sb.derivation(check, automata, system), PIPELINE_DIR)
    return {k: out[k] for k in ("xls", "sha256", "rows", "args", "process")} | {"source": "canonical generation"}, check


def guards_step(folder: Path, name: str, cli: Path, timeout: float, algorithm: str,
                frozen: Path | None = None, generated: dict | None = None, checked: dict | None = None) -> dict:
    """
    @brief Guards of V2: canonical generation (``generated``, from ``canonical_step``, or ``supremica_bdd.generate_guards``
           here: MONOLITHICBDD, NONBLOCKING_CONTROLLABLE, fixed arguments, own JVM) or, with ``frozen``, an existing
           guard file that is not regenerated; then the guard check on the BDDs in another JVM (``check_guards``,
           ``algorithm``; ``checked``: its result, already made by ``canonical_step``) and the V2 reader. The SHA-256
           of the file is recorded (``sha256``, for the manifest).
    """
    from sct_milp.io_guards import configured_max_dnf_terms, load_guards
    t0 = time.perf_counter()
    wmod = folder / f"{name}.wmod"
    res = {"ok": False, "detail": None, "check_algorithm": algorithm, "max_dnf_terms": configured_max_dnf_terms(),
           "recorded": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        if frozen is None:
            g = generated or sb.generate_guards(wmod, cli, timeout)
            xls = Path(g["xls"])
            res.update(source=f"{g.get('source', 'canonical generation')} (export_guards.js, MONOLITHICBDD, "
                              f"NONBLOCKING_CONTROLLABLE)",
                       args=g["args"], sha256=g["sha256"], rows=g["rows"], generation=g["process"])
        else:
            xls = Path(frozen)
            res.update(source="frozen (generated by the original export_guards.js, MONOLITHICBDD, per-edge)",
                       args=[], sha256=sb.sha256(xls),
                       rows=sum(1 for l in xls.read_text(encoding="utf-8", errors="replace").splitlines()[2:] if l.strip()))
        res["file_generated"] = str(xls)
        c = checked or sb.check_guards(wmod, xls, cli / f"{name}_guard_check_bdd.json", algorithm, timeout)
    except sb.BddError as exc:
        res["detail"] = f"guards: {exc}"[:500]
        res["seconds_export"] = time.perf_counter() - t0
        return res
    res["seconds_export"] = time.perf_counter() - t0
    gc = c["guard_check"]
    res["bdd_check"] = gc
    res["synthesis"] = {"uncontrolled_reachable_states": c["uncontrolled_reachable_states"],
                        "closed_loop_states": c["closed_loop_states"]}
    res.update(closed_loop=gc.get("closed_loop"), S_A=gc.get("S_A"), xor=gc.get("xor"), blocking=gc.get("blocking"),
               events_with_different_enabling=gc.get("events_with_different_enabling"))
    res["file"] = f"{folder.parent.name}/{name}/{name}.xls"
    if not gc.get("ok"):
        res["detail"] = (f"guard check (BDD) failed: closed loop with guards {gc.get('closed_loop')}, |S_A| "
                         f"{gc.get('S_A')}, |CL^S_A| {gc.get('xor')}, blocking {gc.get('blocking')}, events with "
                         f"different enabling {gc.get('events_with_different_enabling') or 'none'}")
        return res
    try:
        _, counts = load_guards(str(xls), parse_wmod(str(wmod)))
    except Exception as exc:
        res["reader"] = f"not readable: {type(exc).__name__}: {exc}"
        res["detail"] = f"guards not readable: {type(exc).__name__}: {exc}"
        return res
    res["ambiguous_rows"] = counts["ambiguous_rows"]
    res["ok"] = True
    res["detail"] = f"closed loop with guards {gc['closed_loop']} = |S_A| {gc['S_A']}, blocking 0, {res['rows']} rows (BDD)"
    if xls.resolve() != (folder / f"{name}.xls").resolve():
        shutil.copyfile(xls, folder / f"{name}.xls")
    log = xls.parent / f"{name}_cli_synthesis_log.txt"
    if frozen is None and log.is_file():
        shutil.copyfile(log, folder / f"{name}_synthesis_log.txt")
    return res


def prepare_candidate(folder: Path, timeout: float = 3600.0, algorithm: str | None = None) -> dict | None:
    """CLI steps of one candidate; returns the prep record (existing one if already done, None if not preparable)."""
    rec = read_candidate(folder)
    if rec is None or rec["status"] not in PREPARABLE:
        return None
    done = read_json(prep_path(folder))
    if done is not None:
        return done
    algorithm = algorithm or GeneratorConfig.from_cfg().bdd_algorithm
    name = rec["name"]
    cli = folder / PIPELINE_DIR / "cli"
    cli.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    prep: dict = {"name": name, "algorithm": algorithm}
    try:
        generated, checked = canonical_step(folder, name, rec, timeout, algorithm)
    except sb.BddError as exc:
        generated = None
        grd = {"ok": False, "detail": f"guards: {exc}"[:500]}
    if generated is not None:
        grd = guards_step(folder, name, cli, timeout, algorithm, generated=generated, checked=checked)
    s_a = (grd.get("synthesis") or {}).get("closed_loop_states", rec["states"].get("S_A"))
    sup = supervisors_step(folder, name, cli, timeout, int(s_a), algorithm)
    write_json_atomic(folder / PIPELINE_DIR / f"{name}_states.json", {
        "source": f"Supremica BDD synthesis ({algorithm}), counts of tools/guards_cli/bdd_lib.js",
        "uncontrolled_states": (grd.get("synthesis") or {}).get("uncontrolled_reachable_states"),
        "supervisor_states": s_a, "comp_closed_loop_states": sup.get("closed_loop"),
        "comp_blocking_states": sup.get("blocking")})
    layout = _instance_files(folder)
    procs.check()
    prep.update(supervisors=sup, guards=grd,
                excluded={"V2": None if grd["ok"] else f"guard check failed: {grd['detail']}",
                          "V3": None if sup["ok"] else f"supervisor check failed: {sup['detail']}"},
                layout_error=layout.error, seconds=time.perf_counter() - t0,
                finished=time.strftime("%Y-%m-%dT%H:%M:%S"))
    write_json_atomic(prep_path(folder), prep)
    from .guards_manifest import write_manifest
    write_manifest(folder.parent.parent)
    return prep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pipeline steps without Gurobi: guards, supervisors, checks (spec §2.1-§2.4)")
    ap.add_argument("--root", type=Path, default=paths.DEFAULT_GEN)
    ap.add_argument("--instances", nargs="+")
    ap.add_argument("--timeout", type=float, default=3600.0, help="seconds per CLI / BDD call")
    ap.add_argument("--algorithm", choices=sb.ALGORITHMS, help="default GEN_BDD_ALGORITHM of config/campaign.cfg")
    a = ap.parse_args(argv)
    failed = 0
    for folder in iter_candidate_folders(a.root):
        if a.instances and folder.name not in a.instances:
            continue
        prep = prepare_candidate(folder, a.timeout, a.algorithm)
        if prep is None:
            continue
        s, g = prep["supervisors"], prep["guards"]
        failed += bool(prep["layout_error"]) or not (s["ok"] and g["ok"])
        print(f"{folder.name:<28} supervisors {'PASS' if s['ok'] else 'FAIL'} ({s['detail']}); "
              f"guards {'PASS' if g['ok'] else 'FAIL'} ({g['detail']})"
              + (f"; LAYOUT ERROR {prep['layout_error']}" if prep["layout_error"] else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
