"""Final campaign pipeline on Linux (driver of LINUX_KIT/final_pipeline.sh). MODE = pilot | full | smoke.

Phases (each resumable: what is done is skipped, what was interrupted is redone):
  0  config      run_manifest.json: parameters, versions (Python, gurobipy, Java, Supremica sha256), sha256 of the code
                 and of the configuration files, host; every restart adds an entry to "resumes" with the same data.
  1-3 generation, synthesis, acceptance, per base (bases in parallel, ``synth_workers``), the loop of
     campaign.campaign_gen.generate_campaign (seeds in order, quotas per base and family). They are NOT strictly
     sequential: the quota of a base depends on check 6, so every candidate goes through
       1 generation: files + check 1 (framework);
       2 synthesis: export_guards_big.js --no-uncontrolled-reach (guards, exact counts), then the JVM of the guard check
         (bdd_check_guards.js): check 4 (a controllable arc leaves S_A) and V4; the uncontrolled states are NOT counted;
       3 acceptance: check 6 (V1) and classification (accepted / hard / hard_extra / rejected_check6);
       2b for accepted / hard only: supervisors (Waters CLI), V3 check, V2 reader, pipeline/prep.json, manifest.
     Markers: candidate.json (written last, atomically: stages 1-2; a folder without it is wiped and redone),
     checks["6"]["result"] (stage 3), pipeline/prep.json (2b), runs/*.json (stage 4).
  4  MILP        LINUX_KIT/milp_scheduler.py: the runs of an instance are queued as soon as its prep.json and its row of
                 guards_manifest.csv exist, while phases 1-3 go on; LP relaxation once per (instance, variant).
Checkpoints: <root>/stage_1..4_summary.csv; <root>/campaign_report.md (quota of every base, shortfalls);
LINUX_KIT/status.py prints the state and writes partial MILP tables. <root> = CAMPAIGN/pilot, CAMPAIGN/full or
CAMPAIGN/smoke.
MODE = pilot: one instance per base (the first accepted / hard candidate), one seed, pilot_report.md.
MODE = smoke: MERTENS and JACKSON, one instance per base, V1-V6, presolve default and 0, seed 0, WorkLimit 200.
STOP: create <root>/STOP (checked before every candidate and every MILP task; removed at the next start).
SIGTERM / SIGINT to the main process: the children (JVMs, MILP workers) are killed with their process groups, nothing
of the interrupted steps is recorded; the same command resumes.

usage: python LINUX_KIT/final_pipeline.py --mode pilot|full|smoke [--workers N] [--bases B ...] [--root DIR]
                                          [--retry-errors]
       python LINUX_KIT/final_pipeline.py --init-dest SRC DEST      (clean copy of the code, no artifact)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import itertools
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

KIT = Path(__file__).resolve().parent
CAMPAIGN = KIT.parent
for _p in (KIT, CAMPAIGN / "pythonCode"):
    if str(_p) not in sys.path:
        sys.path.append(str(_p))
from sct_milp import procs  # noqa: E402  (standard library only)
CONFIG_FILE = KIT / "final_config.json"
CODE_DIRS = ("campaign", "pythonCode", "frameworkConstr", "tools", "LINUX_KIT", "config", "instances")
TOP_FILES = ("run_milp.py", "run_generator.py", "run_generator_large.py", "requirements-milp.txt", "README.md",
             "Spec_generator_and_campaign_pipeline.md")
EXTRA_FILES = ("work/parse_logs.py",)
HASHED = ("campaign", "pythonCode/sct_milp", "frameworkConstr", "tools/guards_cli", "LINUX_KIT", "config")
HASHED_SUFFIXES = (".py", ".js", ".sh", ".cmd", ".json", ".cfg", ".txt", ".md")
PEAK_ALGORITHMS = ("MONOLITHICBDD", "PARTITIONBDD")


def now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def num(v):
    """Number of a CSV field written by campaign.records (decimal comma), or None."""
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- 0. clean destination
def init_dest(src: Path, dest: Path) -> int:
    src, dest = src.resolve(), dest.resolve()
    if dest.exists() and any(dest.iterdir()):
        sys.exit(f"{dest} is not empty: choose a new folder")
    ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "*.zip")
    dest.mkdir(parents=True, exist_ok=True)
    copied = []
    for d in CODE_DIRS:
        shutil.copytree(src / d, dest / d, ignore=ignore)
        copied.append(d + "/")
    for f in TOP_FILES + EXTRA_FILES:
        if (src / f).is_file():
            (dest / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / f, dest / f)
            copied.append(f)
    (dest / "INIT_COPIED.txt").write_text("copied from %s on %s:\n%s\n" % (src, now(), "\n".join(copied)), encoding="utf-8")
    print(f"{dest}: code only ({', '.join(copied)}); no GEN_*, no results, no work/")
    return 0


# --------------------------------------------------------------------------- configuration
def family_quota(total: int, families) -> dict[str, int]:
    """``total`` instances of a base split among the families, the first ones (forced) taking the remainder."""
    q, r = divmod(int(total), len(families))
    return {f: q + (1 if i < r else 0) for i, f in enumerate(families)}


def candidate_limit(max_candidates, base: str, tasks: int) -> int:
    """max_candidates of a base: an entry with its name, else the rule on its number of tasks, else "default"."""
    if not isinstance(max_candidates, dict):
        return int(max_candidates)
    if base in max_candidates:
        return int(max_candidates[base])
    if "up_to_70_tasks" in max_candidates:
        return int(max_candidates["up_to_70_tasks" if tasks <= 70 else "over_70_tasks"])
    return int(max_candidates.get("default", 60))


def load_config(mode: str, config_file: Path | None = None) -> dict:
    cfg = json.loads(Path(config_file or CONFIG_FILE).read_text(encoding="utf-8"))
    dec, milp = dict(cfg["decisions"]), dict(cfg["milp"])
    if mode in ("pilot", "smoke"):
        dec.update(cfg[mode]["decisions"])
        milp.update(cfg[mode]["milp"])
    missing = [k for k, v in dec.items() if v is None]
    if missing:
        sys.exit(f"MODE={mode} refuses to start: set in LINUX_KIT/final_config.json, section 'decisions', the keys "
                 + ", ".join(missing) + " (see the _doc of the file).")
    if dec["max_states"] not in ("none", "None"):
        sys.exit("max_states must be 'none': the uncontrolled states are not counted any more (check 4 is the "
                 "controllable arc leaving S_A), so a limit on them cannot be applied")
    quota = None
    if mode != "pilot":
        quota = {b: int(n) for b, n in dec["instances_per_base"].items()}
        if any(n < 1 for n in quota.values()):
            sys.exit("decisions.instances_per_base: every number must be at least 1")
        largest = max(max(family_quota(n, cfg["families"]).values()) for n in quota.values())
        if dec["hard_counts_in_quota"] and int(dec["hard_per_family"]) < largest:
            sys.exit(f"decisions: hard instances count in the quota, so hard_per_family must be at least the largest "
                     f"family quota ({largest}); otherwise a hard instance would be set aside (hard_extra)")
    cfg["effective"] = {
        "mode": mode, "max_states": None, "hard_per_family": int(dec["hard_per_family"]),
        "hard_counts_in_quota": bool(dec["hard_counts_in_quota"]), "bdd_timeout_s": float(dec["bdd_timeout_s"]),
        "max_candidates": dec["max_candidates"], "instances_per_base": quota,
        "milp_hard_policy": dec["milp_hard_policy"], "milp": milp,
        "java_options": os.environ.get("FINAL_JAVA_OPTIONS") or cfg["java_options"],
        "families": cfg["families"], "per_family": int(cfg["per_family"]),
        "synth_workers": int(os.environ.get("FINAL_SYNTH_WORKERS") or cfg["synth_workers"]),
    }
    return cfg


class Ctx:
    """Everything the stages share."""

    def __init__(self, mode: str, root: Path, workers: int | None, bases: list[str] | None, retry_errors: bool):
        sys.path[:0] = [str(CAMPAIGN)]
        from campaign import paths  # noqa: F401  (sys.path of sct_milp / framework)
        from campaign.config import GeneratorConfig
        self.cfg = load_config(mode)
        e = self.cfg["effective"]
        self.mode, self.root, self.retry_errors = mode, Path(root).resolve(), retry_errors
        self.e = e
        self.workers = int(workers or e["milp"]["workers"])
        self.scheduler = None                      # LINUX_KIT/milp_scheduler.MilpScheduler (stage 4)
        self.gcfg = GeneratorConfig.from_cfg()
        self.lock = threading.Lock()
        self.max_states, self.bdd_timeout = e["max_states"], e["bdd_timeout_s"]
        self.families, self.per_family = tuple(e["families"]), e["per_family"]
        self.salbp = sorted(p.stem for p in (CAMPAIGN / "instances" / "salbp").glob("*.json"))
        self.excluded = self.cfg["excluded_bases"]
        default = self.cfg["smoke"]["bases"] if mode == "smoke" else [b for b in self.salbp if b not in self.excluded]
        self.bases = bases if bases else default
        for b in self.bases:
            if b not in self.salbp:
                sys.exit(f"base '{b}' is not in instances/salbp")
        quota = e["instances_per_base"]
        if quota is not None:
            missing = [b for b in self.bases if b not in quota]
            if missing:
                sys.exit(f"decisions.instances_per_base has no entry for {', '.join(missing)}")
            unknown = [b for b in quota if b not in self.salbp or (mode == "full" and b in self.excluded)]
            if unknown:
                sys.exit(f"decisions.instances_per_base: {', '.join(unknown)} excluded or not in instances/salbp")
        (self.root / "logs" / "instances").mkdir(parents=True, exist_ok=True)
        self.tasks = {b: len(json.loads((CAMPAIGN / "instances" / "salbp" / f"{b}.json").read_text(encoding="utf-8"))["tau"])
                      for b in self.salbp}
        # JVM of the BDD scripts: -Xmx / -Xss on the command line (the launcher sizes the main thread from its own -Xss)
        from sct_milp import supremica_bdd as sb
        opts = e["java_options"].split()
        xmx = next((o[4:] for o in opts if o.startswith("-Xmx")), None)
        xss = next((o[4:] for o in opts if o.startswith("-Xss")), None)
        if xmx:
            sb.JVM_OVERRIDES.update(BDD_JAVA_XMX=xmx, BDD_JAVA_XMX_RETRY=xmx)
        if xss:
            sb.JVM_OVERRIDES.update(BDD_JAVA_XSS=xss)
        os.environ["_JAVA_OPTIONS"] = e["java_options"]          # also the Waters CLI JVM (export_supervisors)

    def log(self, text: str, name: str | None = None) -> None:
        line = f"{now()}  {text}"
        print(line, flush=True)
        with self.lock:
            with open(self.root / "logs" / "pipeline.log", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if name:
                with open(self.root / "logs" / "instances" / f"{name}.log", "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

    def algs_for(self, base: str) -> list[str]:
        a = self.cfg["algorithm_by_base"]
        primary = "PARTITIONBDD" if base in a.get("PARTITIONBDD", []) else a.get("default", "MONOLITHICBDD")
        other = [x for x in PEAK_ALGORITHMS if x != primary]
        if self.tasks[base] > self.cfg["no_monolithic_fallback_above_tasks"]:
            other = [x for x in other if x != "MONOLITHICBDD"]      # never as a fallback on the large bases
        return [primary] + (other if self.cfg.get("algorithm_fallback", True) else [])

    def limit_for(self, base: str) -> int:
        return candidate_limit(self.e["max_candidates"], base, self.tasks[base])

    def quota_for(self, base: str) -> dict[str, int]:
        quota = self.e["instances_per_base"]
        if quota is None:                                           # pilot: one instance per base
            return {f: 1 for f in self.families}
        return family_quota(quota[base], self.families)

    def stop_requested(self) -> bool:
        return (self.root / "STOP").is_file()


# --------------------------------------------------------------------------- phase 0: manifest
def collect_manifest(ctx: Ctx) -> dict:
    from campaign.config import read_cfg
    cfgfile = read_cfg()
    java = cfgfile.get("JAVA", "java")
    try:
        jv = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=60).stderr.strip().splitlines()[0]
    except Exception as exc:                                  # noqa: BLE001
        jv = f"not available: {exc}"
    try:
        import gurobipy as gp
        gv = ".".join(map(str, gp.gurobi.version()))
    except Exception as exc:                                  # noqa: BLE001
        gv = f"not available: {exc}"
    home = Path(cfgfile.get("SUPREMICA_HOME", ""))
    supremica = {n: sha256_file(home / n) for n in ("Supremica.jar", "SupremicaLib.jar") if (home / n).is_file()}
    code = {}
    for d in HASHED:
        for p in sorted((CAMPAIGN / d).rglob("*")):
            if p.is_file() and p.suffix in HASHED_SUFFIXES and "__pycache__" not in p.parts:
                code[p.relative_to(CAMPAIGN).as_posix()] = sha256_file(p)
    cpu, ram = platform.processor(), None
    try:
        cpu = next(l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name"))
        ram = int(next(l.split()[1] for l in open("/proc/meminfo") if l.startswith("MemTotal"))) / 1048576
    except Exception:                                         # noqa: BLE001
        pass
    config_files = {p.relative_to(CAMPAIGN).as_posix(): sha256_file(p)
                    for p in (CONFIG_FILE, CAMPAIGN / "config" / "campaign.cfg", KIT / "EXCLUDED_BASES.txt")}
    return {"started": now(), "mode": ctx.mode, "workers": ctx.workers, "root": str(ctx.root), "bases": ctx.bases,
            "excluded_bases": ctx.excluded, "parameters": ctx.cfg["effective"],
            "config_files_sha256": config_files,
            "final_config": json.loads(CONFIG_FILE.read_text(encoding="utf-8")),
            "check6": {"work_limit": ctx.gcfg.check6_work_limit, "time_limit": None, "threads": 1, "strengthen": True,
                       "presolve": "default", "seed": 0, "min_gap": ctx.gcfg.min_gap,
                       "min_choice_gap_mixed": ctx.gcfg.min_choice_gap},
            "quota_by_base": {b: ctx.quota_for(b) for b in ctx.bases},
            "max_candidates_by_base": {b: ctx.limit_for(b) for b in ctx.bases},
            "algorithm_by_base": {b: ctx.algs_for(b) for b in ctx.bases},
            "campaign_cfg_GEN": {k: v for k, v in cfgfile.items() if k.startswith(("GEN_", "LARGE_", "BDD_", "V2_"))},
            "pilot_decisions": ctx.cfg["pilot"] if ctx.mode == "pilot" else None,
            "versions": {"python": sys.version.split()[0], "gurobipy": gv, "java": jv, "supremica_sha256": supremica},
            "host": {"hostname": socket.gethostname(), "platform": platform.platform(), "cpu": cpu,
                     "cores": os.cpu_count(), "ram_gb": ram},
            "code_tree_sha256": hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest(),
            "code_file_sha256": code, "resumes": []}


def phase0(ctx: Ctx) -> None:
    from campaign.records import read_json, write_json_atomic
    path = ctx.root / "run_manifest.json"
    old = read_json(path)
    if old is None:
        write_json_atomic(path, collect_manifest(ctx))
    else:                       # resumed run: the first manifest stays, the restart is added with its own code and config
        new = collect_manifest(ctx)
        keys = ("workers", "bases", "excluded_bases", "parameters", "config_files_sha256", "final_config",
                "check6", "quota_by_base", "max_candidates_by_base", "algorithm_by_base", "campaign_cfg_GEN", "versions", "host",
                "code_tree_sha256", "code_file_sha256")
        old.setdefault("resumes", []).append({"at": now(), "pid": os.getpid(), **{k: new[k] for k in keys}})
        write_json_atomic(path, old)
    shutil.copyfile(KIT / "EXCLUDED_BASES.txt", ctx.root / "EXCLUDED_BASES.txt")
    ctx.log(f"phase 0: run_manifest.json written ({'resumed' if old else 'first start'}); {len(ctx.bases)} bases, "
            f"excluded {', '.join(ctx.excluded)}")


# --------------------------------------------------------------------------- phases 1-3
def run_algs(ctx: Ctx, name: str, step: str, algs: list[str], run, out_dir, console=None):
    """The first algorithm that finishes: -> (result, algorithm, attempts). Every attempt is recorded."""
    from campaign.large_gen import failure_kind
    from sct_milp import supremica_bdd as sb
    att = []
    for alg in algs:
        ta = time.perf_counter()
        out = out_dir(alg)
        try:
            res = run(alg, out)
        except sb.BddError as exc:
            kind = failure_kind(exc, console(out) if console else None)
            att.append({"step": step, "algorithm": alg, "finished": False, "wall_s": time.perf_counter() - ta,
                        "failure": kind, "detail": str(exc)[:500]})
            ctx.log(f"{step} {alg}: {kind}: {str(exc)[:200]}", name)
            continue
        att.append({"step": step, "algorithm": alg, "finished": True, "wall_s": time.perf_counter() - ta})
        return res, alg, att
    return None, None, att


def final_evaluate(cand, folder: Path, ctx: Ctx) -> dict:
    """Check 1, then synthesis and checks 2-4 (+ V4): the evaluator of campaign.generate.make_candidate."""
    from campaign.generate import _bdd_summary, _fail, _record, framework_check
    from campaign.records import ERROR, PENDING_MILP, PIPELINE_DIR
    from campaign.large_gen import failure_kind
    from sct_milp import supremica_bdd as sb
    from sct_milp.io_instance import load_task_data
    from sct_milp.preprocessing import build_system
    name = cand.name
    rec = _record(cand, cand.base, cand.family, cand.seed)
    res, automata = framework_check(cand, folder, rec)
    if res is None:
        ctx.log(f"{name}: stage 1: check 1 failed: {rec['checks']['1']['detail']}", name)
        return rec
    ctx.log(f"{name}: stage 1 done (check 1 passed)", name)
    wmod = res.wmod_path
    td = load_task_data(folder / f"{name}.json")
    system = build_system(automata, td.durations)
    bdd = folder / PIPELINE_DIR / "bdd"
    algs, to = ctx.algs_for(cand.base), ctx.bdd_timeout
    syn = rec["synthesis"] = {"attempts": [], "uncontrolled": "not computed"}
    rec["checks"]["4"]["check"] = "blocking exists: a controllable arc leaves S_A (BDD)"

    t0 = time.perf_counter()
    can, g_alg, att = run_algs(ctx, name, "guards", algs,
                               lambda alg, out: sb.canonical(wmod, out, to, alg, big=True, uncontrolled_reach=False),
                               lambda alg: bdd / f"{alg}_noreach", lambda out: out / f"{name}_cli_console.txt")
    syn["attempts"] += att
    if can is None:
        rec["status"], rec["error"] = ERROR, "BDD synthesis: " + "; ".join(
            f"{a['algorithm']} {a.get('failure')}" for a in att if not a["finished"])
        return rec
    n_a = int(can["closed_loop_states"])
    rec["states"]["S_A"] = n_a
    rec["bdd"] = {"algorithm": g_alg, "invocation": "export_guards_big.js --no-uncontrolled-reach",
                  "S_A": _bdd_summary(can)}
    rec["timing_s"]["states"] = time.perf_counter() - t0
    rec["checks"]["2"].update(result="passed", detail="synthesis finished (no limit on the states)")
    if n_a == 0:
        return _fail(rec, "3", "S_A is empty (BDD synthesis)")
    rec["checks"]["3"].update(result="passed", detail=f"|S_A| = {n_a} (BDD, exact)")
    if can["guards"] is None:
        rec["status"], rec["error"] = ERROR, "no guard file written although |S_A| > 0"
        return rec

    # V4 and the guard check: the JVM of the check (bdd_check_guards.js), without the uncontrolled reachability
    t0 = time.perf_counter()
    gd = can["guards"]
    chk, c_alg, att = run_algs(
        ctx, name, "check", algs,
        lambda alg, out: sb.check_guards(wmod, Path(gd["xls"]), out / f"{name}_guard_check_bdd.json", alg, to,
                                         tasks=sb.v4_tasks(automata, system, td), uncontrolled_reach=False),
        lambda alg: bdd / f"check_{alg}_noreach")
    syn["attempts"] += att
    try:
        if chk is None:
            raise sb.BddError("guard check / V4: " + "; ".join(f"{a['algorithm']} {a.get('failure')}" for a in att))
        blocking = sb.blocking_exists(chk)          # check 4, in the JVM of this synthesis of S_A
    except sb.BddError as exc:
        rec["status"], rec["error"] = ERROR, f"check 4: {exc}"
        return rec
    exits = chk["blocking_exit"]["controllable"]
    syn["blocking_exit_events"] = len(exits)
    if not blocking:
        return _fail(rec, "4", f"no controllable arc leaves S_A (|S_A| = {n_a}): no blocking state (BDD)")
    rec["checks"]["4"].update(result="passed", detail=f"controllable arcs leave S_A on {len(exits)} events (BDD)")
    rec["checks"]["6"].update(result="pending_milp", detail="V1 (strengthen 1, presolve default, seed 0) to be run")
    try:
        d = sb.derivation(chk, automata, system)
        sb.write_derived(folder, name, d, PIPELINE_DIR)
    except Exception as exc:                                  # noqa: BLE001
        rec["status"], rec["error"] = ERROR, f"derivation: {type(exc).__name__}: {exc}"
        return rec
    rec["timing_s"]["derivation"] = time.perf_counter() - t0
    if abs(d.critical_path - cand.critical_path) > 1e-9:
        rec["status"] = ERROR
        rec["error"] = f"critical path of sct_milp {d.critical_path} != generator {cand.critical_path}"
        return rec
    chk_file = bdd / f"check_{c_alg}_noreach" / f"{name}_guard_check_bdd.json"
    rec["guards"] = {"file": Path(gd["xls"]).relative_to(folder).as_posix(), "sha256": gd["sha256"], "rows": gd["rows"],
                     "args": gd["args"], "algorithm": g_alg, "check_algorithm": c_alg, "process": can["process"],
                     "check_file": chk_file.relative_to(folder).as_posix(),
                     "bdd_check": {k: chk["guard_check"].get(k) for k in ("ok", "closed_loop", "S_A", "blocking")}}
    rec["bdd"]["guard_check_and_v4"] = {"wall_s": chk["process"]["wall_s"], "peak_mem_mb": chk["process"]["peak_mem_mb"],
                                        "jvm_heap_peak_mb": chk.get("jvm_heap_peak_mb"),
                                        "closed_loop_states": chk["closed_loop_states"]}
    rec.update(derived_critical_path=d.derived_critical_path, num_derived=len(d.inequalities))
    rec["status"] = PENDING_MILP
    ctx.log(f"{name}: stage 2 done: S_A {n_a}, check 4 passed, V4 {len(d.inequalities)} "
            f"inequalities, guards {g_alg}, check {c_alg} ({rec['timing_s']['states']:.0f} + "
            f"{rec['timing_s']['derivation']:.0f} s)", name)
    return rec


def acceptance(ctx: Ctx, folder: Path, rec: dict, hard_full: bool) -> dict:
    """Stage 3: check 6 and the classification of campaign.campaign_gen._one."""
    from campaign.campaign_gen import _v1_text, run_check6, write_lists
    from campaign.generate import report_text
    from campaign.records import HARD, HARD_EXTRA, write_candidate
    name = rec["name"]
    rec = run_check6(ctx.root, rec, ctx.gcfg)
    if rec["status"] == HARD and hard_full:
        rec["status"] = HARD_EXTRA
        rec["checks"]["6"]["detail"] += " (hard_extra: hard instances of this base and family already kept)"
        write_candidate(folder, rec)
    (folder / f"{name}_candidate_report.txt").write_text(report_text(rec), encoding="utf-8")
    ctx.log(f"{name}: stage 3: check 6 {rec['status']}: {_v1_text(rec)}; {rec['checks']['6']['detail']}", name)
    with ctx.lock:
        write_lists(ctx.root)
    return rec


def prepare_final(ctx: Ctx, folder: Path, rec: dict) -> None:
    """Stage 2b (accepted / hard): V2 reader and manifest of the guards, supervisors (CLI) and V3 check, prep.json."""
    from campaign.guards_manifest import write_manifest
    from campaign.prepare import guards_step, supervisors_step
    from campaign.records import PIPELINE_DIR, prep_path, write_json_atomic
    from sct_milp import supremica_bdd as sb
    from sct_milp.io_instance import _instance_files
    name, g, to = rec["name"], rec["guards"], ctx.bdd_timeout
    cli = folder / PIPELINE_DIR / "cli"
    cli.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    chk = sb.exact_counts(json.loads((folder / g["check_file"]).read_text(encoding="utf-8")))
    gen = {"xls": str(folder / g["file"]), "sha256": g["sha256"], "rows": g["rows"], "args": g["args"],
           "process": g.get("process"), "source": f"canonical arguments with {g['algorithm']}, export_guards_big.js "
                                                  f"--no-uncontrolled-reach (final_pipeline.py)"}
    grd = guards_step(folder, name, cli, to, g["check_algorithm"], generated=gen, checked=chk)
    grd["guard_algorithm"] = g["algorithm"]
    s_a = int(rec["states"]["S_A"])
    sup = supervisors_step(folder, name, cli, to, s_a, g["check_algorithm"])
    write_json_atomic(folder / PIPELINE_DIR / f"{name}_states.json", {
        "source": f"Supremica BDD synthesis ({g['check_algorithm']}), exact counts of tools/guards_cli/bdd_exact.js (final_pipeline.py)",
        "uncontrolled_states": rec["states"]["uncontrolled"], "supervisor_states": s_a,
        "comp_closed_loop_states": sup.get("closed_loop"), "comp_blocking_states": sup.get("blocking")})
    prep = {"name": name, "algorithm": g["check_algorithm"], "guards_algorithm": g["algorithm"], "supervisors": sup,
            "guards": grd,
            "excluded": {"V2": None if grd["ok"] else f"guard check failed: {grd['detail']}",
                         "V3": None if sup["ok"] else f"supervisor check failed: {sup['detail']}"},
            "layout_error": _instance_files(folder).error, "seconds": time.perf_counter() - t0,
            "finished": time.strftime("%Y-%m-%dT%H:%M:%S"), "final": {"java_options": ctx.e["java_options"]}}
    write_json_atomic(prep_path(folder), prep)
    with ctx.lock:
        write_manifest(ctx.root)
    ctx.log(f"{name}: stage 2b: guards {'PASS' if grd['ok'] else 'FAIL'}, supervisors {'PASS' if sup['ok'] else 'FAIL'} "
            f"({sup['detail']}){'; LAYOUT ERROR ' + prep['layout_error'] if prep['layout_error'] else ''}", name)


def process_candidate(ctx: Ctx, base: str, family: str, seed: int, hard_full: bool) -> dict:
    """Stages 1, 2, 3 and 2b of one candidate; resumable; an error is recorded and does not stop the others."""
    from campaign.generate import make_candidate
    from campaign.patterns import candidate_name
    from campaign.records import ACCEPTED, ERROR, HARD, PENDING_MILP, RUNNABLE, prep_path, read_candidate
    procs.check()
    name = candidate_name(base, family, seed)
    folder = ctx.root / family / name
    old = read_candidate(folder)
    if old is not None and old["status"] == ERROR and ctx.retry_errors:
        ctx.log(f"{name}: previous record is an error: removed (--retry-errors)", name)
        shutil.rmtree(folder)
    try:
        rec = make_candidate(base, family, seed, ctx.root, ctx.max_states, mixed_policy=ctx.gcfg.mixed_policy(),
                             acceptance=ctx.gcfg.acceptance(family), evaluator=partial(final_evaluate, ctx=ctx))
        if rec["status"] == PENDING_MILP and not ctx.stop_requested():     # check 6 is a MILP run: STOP first
            rec = acceptance(ctx, folder, rec, hard_full)
        if rec["status"] in RUNNABLE and not prep_path(folder).is_file():
            prepare_final(ctx, folder, rec)
        if rec["status"] in RUNNABLE and ctx.scheduler is not None and milp_wanted(ctx, rec) \
                and prep_path(folder).is_file():
            ctx.scheduler.add(folder, rec)                       # prep.json and the manifest row are written
    except KeyboardInterrupt:
        raise
    except Exception as exc:                                  # noqa: BLE001
        ctx.log(f"{name}: ERROR {type(exc).__name__}: {exc}\n{traceback.format_exc()}", name)
        rec = read_candidate(folder) or {"status": ERROR}
    write_stage_summaries(ctx)
    return rec


def run_base(ctx: Ctx, base: str) -> dict:
    """The loop of campaign_gen.generate_campaign for one base, with the quota of the base split by family
    (hard instances: see hard_counts_in_quota). At most limit_for(base) candidates, both families together."""
    from campaign.records import ACCEPTED, HARD
    quota = ctx.quota_for(base)
    kept = {f: 0 for f in ctx.families}
    hard = {f: 0 for f in ctx.families}
    n, seed, limit = 0, 0, ctx.limit_for(base)
    stopped = False
    while n < limit and any(kept[f] < quota[f] for f in ctx.families) and not stopped:
        for family in ctx.families:
            if kept[family] >= quota[family] or n >= limit:
                continue
            if ctx.stop_requested():
                stopped = True
                break
            n += 1
            rec = process_candidate(ctx, base, family, seed, hard[family] >= ctx.e["hard_per_family"])
            kept[family] += rec["status"] == ACCEPTED
            if rec["status"] == HARD:
                hard[family] += 1
                kept[family] += int(ctx.e["hard_counts_in_quota"])
        seed += 1
    missing = sum(max(0, quota[f] - kept[f]) for f in ctx.families)
    stopped = stopped or (bool(missing) and ctx.stop_requested())
    ctx.log(f"BASE {base} {'STOPPED' if stopped else 'done'}: {n} candidates; kept {kept} of {quota}; hard {hard}"
            + ("" if not missing or stopped else f"; quota NOT reached within {limit} candidates: {missing} missing"))
    return {"base": base, "candidates": n, "limit": limit, "quota": quota, "kept": kept, "hard": hard,
            "missing": missing, "quota_reached": missing == 0, "stopped": stopped}


def pilot_base(ctx: Ctx, base: str) -> dict:
    """One instance per base: the first candidate that is accepted / hard. No candidate is forced: if none is within
    the limit, the base has no instance and the report says so."""
    from campaign.records import RUNNABLE
    n, limit, chosen, stopped = 0, ctx.limit_for(base), None, False
    for seed in itertools.count():
        for family in ctx.families:
            if n >= limit or chosen is not None or stopped:
                break
            if ctx.stop_requested():
                stopped = True
                break
            n += 1
            rec = process_candidate(ctx, base, family, seed, False)
            if rec["status"] in RUNNABLE:
                chosen = rec
        if chosen is not None or n >= limit or stopped:
            break
    ctx.log(f"PILOT base {base}: {n} candidates tried, instance {chosen['name'] if chosen else None}"
            + (" (STOPPED)" if stopped else ""))
    return {"base": base, "candidates": n, "limit": limit, "quota": {"any family": 1},
            "kept": {"any family": int(chosen is not None)}, "missing": int(chosen is None),
            "quota_reached": chosen is not None, "stopped": stopped,
            "instance": chosen["name"] if chosen else None}


def campaign_report(ctx: Ctx, outcome: list[dict]) -> None:
    """<root>/campaign_report.md: instances asked and obtained per base; the shortfalls are listed first."""
    def asked_of(o):
        return 1 if ctx.mode == "pilot" else sum(ctx.quota_for(o["base"]).values())

    short = [o for o in outcome if o.get("missing") or o.get("error")]
    asked = sum(map(asked_of, outcome))
    got = asked - sum(o.get("missing", asked_of(o)) for o in short)
    lines = ["# Campaign report: instances per base", "", f"Written {now()}; mode {ctx.mode}.", "",
             f"Instances obtained: **{got}** of {asked} asked ({len(outcome)} bases).", ""]
    if short:
        lines.append("**Bases with fewer instances than asked** (no candidate is forced to fill a quota):")
        lines.append("")
        for o in short:
            why = (f"error: {o['error']}" if o.get("error") else
                   "stopped before the end" if o.get("stopped") else
                   f"limit of {o.get('limit')} candidates reached")
            lines.append(f"- {o['base']}: {o.get('missing', 'all')} missing ({why})")
    else:
        lines.append("Every base has the instances asked.")
    lines += ["", "| base | tasks | asked | obtained | candidates tried / limit |", "|---|---|---|---|---|"]

    def fam(d):
        return ", ".join(f"{k} {v}" for k, v in d.items())

    for o in outcome:
        if o.get("error"):
            lines.append(f"| {o['base']} | {ctx.tasks.get(o['base'])} | - | - | error |")
            continue
        lines.append(f"| {o['base']} | {ctx.tasks.get(o['base'])} | {fam(o['quota'])} | {fam(o['kept'])} | "
                     f"{o['candidates']} / {o['limit']} |")
    (ctx.root / "campaign_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    ctx.log(f"campaign_report.md written: {got}/{asked} instances, {len(short)} bases short")


def phase123(ctx: Ctx) -> list[dict]:
    from campaign.campaign_gen import write_lists
    from campaign.milp import OutputLock
    from campaign.records import write_json_atomic
    order = sorted(ctx.bases, key=lambda b: (ctx.tasks[b], b))        # small bases first
    fn = pilot_base if ctx.mode == "pilot" else run_base
    ctx.log(f"phases 1-3: {len(order)} bases, {ctx.e['synth_workers']} at a time, algorithms "
            f"{ {b: ctx.algs_for(b)[0] for b in order} }, JVM {ctx.e['java_options']}")
    (ctx.root / "generation_done.json").unlink(missing_ok=True)
    with OutputLock(ctx.root):
        with ThreadPoolExecutor(ctx.e["synth_workers"]) as ex:
            out = list(ex.map(lambda b: _safe(ctx, fn, b), order))
        write_lists(ctx.root)
        write_stage_summaries(ctx)
        procs.check()
        campaign_report(ctx, out)
        if not ctx.stop_requested():
            write_json_atomic(ctx.root / "generation_done.json", {"finished": now(), "bases": order, "outcome": out})
    return out


def _safe(ctx, fn, base):
    try:
        return fn(ctx, base)
    except Exception as exc:                                  # noqa: BLE001
        ctx.log(f"BASE {base}: ERROR {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        return {"base": base, "error": str(exc)}


# --------------------------------------------------------------------------- checkpoints
S1 = ["name", "base", "family", "seed", "tasks", "stage1", "detail", "framework_s"]
S2 = ["name", "base", "family", "seed", "check2", "check3", "check4", "S_A", "blocking_exit_events",
      "guards_algorithm", "check_algorithm", "attempts", "num_derived", "critical_path", "derived_critical_path",
      "synthesis_s", "derivation_s", "guards_jvm_heap_mb", "check_jvm_heap_mb", "error"]
S3 = ["name", "base", "family", "seed", "status", "v1_status", "v1_objective", "v1_bound", "v1_work", "gap",
      "check6_wall_s", "check6_peak_mem_mb", "prep", "guards", "supervisors", "V2_excluded", "V3_excluded", "prep_s"]
S4 = ["instance", "family", "variant", "presolve", "seed", "status", "objective", "work_units", "wall_s", "peak_mem_mb",
      "num_vars", "num_bin_vars", "num_constrs", "validation_ok", "error_type", "error_message",
      "prepare_s", "build_s", "lp_s", "mip_s", "validation_s", "lp_source", "lp_once_s"]


def write_stage_summaries(ctx: Ctx) -> None:
    from campaign.records import iter_candidate_folders, read_candidate, read_json, write_csv
    with ctx.lock:
        s1, s2, s3 = [], [], []
        known = set()
        for f in iter_candidate_folders(ctx.root):
            r = read_candidate(f)
            if r is None:
                continue
            known.add(f)
            base = {"name": r["name"], "base": r["base"], "family": r["family"], "seed": r["seed"]}
            c1 = r["checks"]["1"]
            s1.append({**base, "tasks": ctx.tasks.get(r["base"]),
                       "stage1": "rejected_generation" if r["status"] == "rejected_generation" else c1["result"],
                       "detail": r.get("error") if r["status"] == "rejected_generation" else c1["detail"],
                       "framework_s": r["timing_s"].get("framework")})
            if c1["result"] != "passed":
                continue
            syn, g, b = r.get("synthesis") or {}, r.get("guards") or {}, r.get("bdd") or {}
            att = syn.get("attempts") or []
            s2.append({**base, **{f"check{k}": r["checks"][k]["result"] for k in ("2", "3", "4")},
                       "S_A": r["states"]["S_A"], "blocking_exit_events": syn.get("blocking_exit_events"),
                       "guards_algorithm": g.get("algorithm"),
                       "check_algorithm": g.get("check_algorithm"),
                       "attempts": " ".join(f"{a['step']}:{a['algorithm']}:{'ok' if a['finished'] else a.get('failure')}" for a in att),
                       "num_derived": r["num_derived"], "critical_path": r["critical_path"],
                       "derived_critical_path": r["derived_critical_path"], "synthesis_s": r["timing_s"].get("states"),
                       "derivation_s": r["timing_s"].get("derivation"),
                       "guards_jvm_heap_mb": (b.get("S_A") or {}).get("jvm_heap_peak_mb"),
                       "check_jvm_heap_mb": (b.get("guard_check_and_v4") or {}).get("jvm_heap_peak_mb"),
                       "error": r.get("error")})
            if r["checks"]["6"]["result"] in ("not_run", "pending_milp"):
                continue
            v1 = r.get("v1") or {}
            prep = read_json(f / "pipeline" / "prep.json")
            ex = (prep or {}).get("excluded") or {}
            s3.append({**base, "status": r["status"], "v1_status": v1.get("status"), "v1_objective": v1.get("objective"),
                       "v1_bound": v1.get("bound"), "v1_work": v1.get("work"), "gap": r.get("gap"),
                       "check6_wall_s": v1.get("wall_s"), "check6_peak_mem_mb": v1.get("peak_mem_mb"),
                       "prep": "done" if prep else ("pending" if r["status"] in ("accepted", "hard") else "-"),
                       "guards": None if not prep else ("PASS" if prep["guards"]["ok"] else "FAIL"),
                       "supervisors": None if not prep else ("PASS" if prep["supervisors"]["ok"] else "FAIL"),
                       "V2_excluded": ex.get("V2"), "V3_excluded": ex.get("V3"),
                       "prep_s": (prep or {}).get("seconds")})
        for fam in ctx.families:                                    # interrupted candidates: a folder without candidate.json
            d = ctx.root / fam
            for f in sorted(d.iterdir()) if d.is_dir() else []:
                if f.is_dir() and f not in known:
                    s1.append({"name": f.name, "base": f.name.split("_")[0], "family": fam, "stage1": "in progress / interrupted"})
        for i, (cols, rows) in enumerate(((S1, s1), (S2, s2), (S3, s3)), start=1):
            write_csv(ctx.root / f"stage_{i}_summary.csv", cols, rows)
        write_stage4_summary(ctx)


def milp_rows(root: Path) -> list[dict]:
    from campaign.records import read_csv
    out = []
    for f in sorted((Path(root) / "results").glob("results_*.csv")):
        out += read_csv(f)
    return out


def write_stage4_summary(ctx_or_root) -> list[dict]:
    from campaign.records import write_csv
    root = Path(getattr(ctx_or_root, "root", ctx_or_root))
    rows = milp_rows(root)
    write_csv(root / "stage_4_summary.csv", S4, rows)
    return rows


# --------------------------------------------------------------------------- phase 4
def milp_wanted(ctx: Ctx, rec: dict) -> bool:
    from campaign.records import ACCEPTED, HARD
    return rec["status"] == ACCEPTED or (rec["status"] == HARD and ctx.e["milp_hard_policy"] == "keep")


def prepared_instances(ctx: Ctx) -> list[tuple[Path, dict]]:
    from campaign.records import iter_candidate_folders, prep_path, read_candidate
    out = []
    for f in iter_candidate_folders(ctx.root):
        r = read_candidate(f)
        if r is not None and prep_path(f).is_file() and milp_wanted(ctx, r) and r["base"] in ctx.bases:
            out.append((f, r))
    return out


def instances_for_milp(ctx: Ctx) -> list[str]:
    return sorted(r["name"] for _, r in prepared_instances(ctx))


def milp_settings(ctx: Ctx):
    from campaign.milp import Settings
    m = ctx.e["milp"]
    t = m["time_limit_s"]
    return Settings(variants=tuple(m["variants"]),
                    presolve=tuple(-1 if str(p) == "default" else int(p) for p in m["presolve"]),
                    seeds=tuple(m["seeds"]), strengthen=True, work_limit=float(m["work_limit"]),
                    time_limit=None if t is None else float(t), threads=int(m["threads"]))


def make_scheduler(ctx: Ctx, **kw):
    """The MILP scheduler of this root, with every instance already prepared in its queue (not yet started)."""
    from campaign.guards_manifest import write_manifest
    from campaign.milp import check_out_config
    from milp_scheduler import MilpScheduler
    out = ctx.root / "results"
    out.mkdir(parents=True, exist_ok=True)
    s = milp_settings(ctx)
    check_out_config(out, s.solver_config())
    (out / "STOP").unlink(missing_ok=True)
    for m in (out / "running").glob("*.json"):
        m.unlink(missing_ok=True)
    with ctx.lock:
        write_manifest(ctx.root)                # a stop between prep.json and the manifest leaves a missing row
    blocks = ctx.e["milp"]["seed_blocks"] or [list(s.seeds)]
    scheduler = MilpScheduler(ctx.root, out, s, blocks, ctx.workers, ctx.log, **kw)
    for folder, rec in prepared_instances(ctx):
        scheduler.add(folder, rec)
    ctx.log(f"phase 4: {ctx.workers} workers, variants {len(s.variants)} x presolve {len(s.presolve)} x seeds "
            f"{len(s.seeds)} (blocks {blocks}), WorkLimit {s.work_limit:g}, TimeLimit "
            f"{'none' if s.time_limit is None else s.time_limit}, Threads {s.threads}; {scheduler.pending()} tasks queued")
    return scheduler


# --------------------------------------------------------------------------- pilot report
def pilot_report(ctx: Ctx) -> None:
    from campaign.records import read_candidate, read_json
    cfg = ctx.cfg["estimate"]
    chosen = (read_json(ctx.root / "generation_done.json") or {}).get("outcome") or []
    rows = milp_rows(ctx.root)
    man = read_json(ctx.root / "run_manifest.json") or {}
    ram_gb = (man.get("host") or {}).get("ram_gb") or cfg["ram_gb_machine"]
    cores = (man.get("host") or {}).get("cores") or 1
    wl_pilot, wl_full = ctx.e["milp"]["work_limit"], ctx.cfg["milp"]["work_limit"]
    seeds_full, nvar, npre = len(ctx.cfg["milp"]["seeds"]), len(ctx.e["milp"]["variants"]), len(ctx.e["milp"]["presolve"])
    full_quota = ctx.cfg["decisions"]["instances_per_base"]
    lines = ["# Pilot report", "", f"Written {now()} on {man.get('host', {}).get('hostname')}; criterion = the pipeline WORKS, "
             "not the results: generation and synthesis OK, every model V1-V6 built (both presolve), the solver ends "
             "without errors, the solutions found are validated on the automata.", "",
             f"MILP of the pilot: WorkLimit {wl_pilot}, seeds {ctx.e['milp']['seeds']}, presolve {ctx.e['milp']['presolve']}.", "",
             "| base | tasks | instance | stages 1-3 | S_A | uncontrolled | V4 | guards | supervisors | runs | built V1-V6 | errors | "
             "peak MB | vars | constrs | synth s | verdict |", "|" + "---|" * 17]
    est_runs_s, est_peak, est_base, verdicts = {}, {}, {}, {}
    for o in chosen:
        base, name = o.get("base"), o.get("instance")
        if not name:
            lines.append(f"| {base} | {ctx.tasks.get(base)} | - | no accepted / hard candidate within {o.get('candidates')} | "
                         "| | | | | | | | | | | | **FAIL** |")
            verdicts[base] = "FAIL"
            continue
        rec = read_candidate(ctx.root / next(f for f in ctx.families if (ctx.root / f / name).is_dir()) / name)
        prep = read_json(ctx.root / rec["family"] / name / "pipeline" / "prep.json") or {}
        mine = [r for r in rows if r.get("instance") == name]
        ok_rows = [r for r in mine if r.get("status") not in ("ERROR", "EXCLUDED", "REFUSED", "INTERRUPTED")]
        built = {(r["variant"], r["presolve"]) for r in ok_rows}
        want = nvar * npre
        errs = [f"{r['variant']}/{r['presolve']}:{r.get('status')}" for r in mine if r not in ok_rows]
        bad_val = [r for r in ok_rows if r.get("validation_ok") not in ("True", "true", "") and num(r.get("objective")) is not None]
        peak = max([num(r.get("peak_mem_mb")) or 0 for r in mine] or [0])
        syn_s = sum((rec["timing_s"].get(k) or 0) for k in ("framework", "states", "derivation")) + (prep.get("seconds") or 0)
        v1 = rec.get("v1") or {}
        syn_s += v1.get("wall_s") or 0
        verdict = "OK" if (len(built) == want and not errs and not bad_val and prep.get("guards", {}).get("ok")
                           and prep.get("supervisors", {}).get("ok")) else "CHECK"
        verdicts[base] = verdict
        lines.append(f"| {base} | {ctx.tasks.get(base)} | {name} | {rec['status']} | "
                     f"{rec['states']['S_A']} | {rec['states']['uncontrolled'] if rec['states']['uncontrolled'] is not None else 'n/a'} | "
                     f"{rec['num_derived']} | {'PASS' if prep.get('guards', {}).get('ok') else 'FAIL'} | "
                     f"{'PASS' if prep.get('supervisors', {}).get('ok') else 'FAIL'} | {len(mine)}/{want} | {len(built)}/{want} | "
                     f"{'; '.join(errs) or '-'}{' validation: ' + str(len(bad_val)) if bad_val else ''} | {peak:.0f} | "
                     f"{max([num(r.get('num_vars')) or 0 for r in mine] or [0]):.0f} | "
                     f"{max([num(r.get('num_constrs')) or 0 for r in mine] or [0]):.0f} | {syn_s:.0f} | {verdict} |")
        total = 0.0
        for r in ok_rows:
            wu, w = num(r.get("work_units")), num(r.get("wall_s"))
            if w is None:
                continue
            est = w if (r.get("status") == "OPTIMAL" or not wu) else w * wl_full / wu
            est_runs_s.setdefault(base, []).append(est)
            total += est
        est_base[base] = (total * seeds_full, syn_s)                       # one instance: 10 seeds x (variants x presolve)
        est_peak[base] = peak
    # estimate of the full campaign
    n_of = {b: int(full_quota.get(b, 1)) for b in est_base}
    runs_total = sum(n_of.values()) * nvar * npre * seeds_full
    seq_s = sum(t * n_of[b] for b, (t, _) in est_base.items())
    gen_s = sum(s * n_of[b] / 0.5 for b, (_, s) in est_base.items())            # candidates per instance ~ 2 (rough)
    peak_max = max(est_peak.values() or [0])
    peak_p = sorted(est_peak.values())[int(0.9 * (len(est_peak) - 1))] if est_peak else 0
    w_ram = max(1, int(cfg["ram_fraction"] * ram_gb * 1024 / peak_max)) if peak_max else cores
    w_ram90 = max(1, int(cfg["ram_fraction"] * ram_gb * 1024 / peak_p)) if peak_p else cores
    lines += ["", "## Estimate of the full campaign", "",
              f"Assumptions: {len(est_base)} bases with a pilot instance, instances per base of decisions.instances_per_base "
              f"({sum(n_of.values())} in all), {nvar} variants x {npre} presolve x "
              f"{seeds_full} seeds, WorkLimit {wl_full}; the time of a run is scaled from its measured seconds per work unit "
              f"(an OPTIMAL run keeps its time); the pilot has ONE instance per base, so the figures are rough.", "",
              f"- runs: **{runs_total}**; sequential MILP time **{seq_s / 3600:.0f} core-hours** ({seq_s / 86400:.1f} core-days);",
              f"- peak memory of one run: max {peak_max:.0f} MB, 90th percentile of the bases {peak_p:.0f} MB; RAM {ram_gb:.0f} GB x "
              f"{cfg['ram_fraction']}: sustainable workers {w_ram} (max-based), {w_ram90} (p90-based), cores {cores};"]
    for w in sorted({min(w_ram, cores), min(w_ram90, cores), ctx.workers}):
        lines.append(f"- {w} workers (efficiency {cfg['efficiency']}): **{seq_s / 3600 / w / cfg['efficiency'] / 24:.1f} days**;")
    lines += [f"- generation + synthesis + check 6 + supervisors: about {gen_s / 3600:.0f} hours of sequential work "
              f"({gen_s / 3600 / max(1, ctx.e['synth_workers']):.0f} h with {ctx.e['synth_workers']} bases in parallel; memory per BDD JVM "
              f"{ctx.e['java_options']}), assuming ~2 candidates per kept instance.", "",
              "| base | est. MILP core-hours per instance | pilot peak MB |", "|---|---|---|"]
    for b, (t, _) in sorted(est_base.items(), key=lambda kv: -kv[1][0]):
        lines.append(f"| {b} | {t / 3600:.2f} | {est_peak[b]:.0f} |")
    nok = sum(v == "OK" for v in verdicts.values())
    lines += ["", f"## Outcome: {nok}/{len(verdicts)} bases OK, {sum(v == 'CHECK' for v in verdicts.values())} to look at, "
              f"{sum(v == 'FAIL' for v in verdicts.values())} failed."]
    (ctx.root / "pilot_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    ctx.log(f"pilot_report.md written: {nok}/{len(verdicts)} bases OK")


# --------------------------------------------------------------------------- main
def install_signal_handlers(received: list) -> None:
    """SIGTERM / SIGINT: kill the children with their process groups and let the stages unwind (procs.Interrupted).
    The handler only sets the flag and sends signals: no lock of the pipeline is taken in it."""
    def handler(signum, frame):
        received.append(signum)
        procs.terminate()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


def run_phases(ctx: Ctx, phases: list[str]) -> int:
    """Phases 0123 and 4; the MILP scheduler runs while the instances are generated. Returns the exit code
    (0 done, 1 no instance for the MILP or errors of the scheduler, 3 stopped by the STOP file)."""
    from campaign.milp import OutputLock
    generate, run_milp = "0123" in phases, "4" in phases
    if generate:
        phase0(ctx)
    out = ctx.root / "results"
    lock = OutputLock(out) if run_milp else None
    if lock is not None:
        out.mkdir(parents=True, exist_ok=True)
        lock.__enter__()
    code = 0
    try:
        if run_milp:
            ctx.scheduler = make_scheduler(ctx)
            ctx.scheduler.start()
        try:
            if generate:
                phase123(ctx)
        finally:
            if ctx.scheduler is not None:
                ctx.scheduler.close()
                ctx.scheduler.join(60.0, lambda: write_stage4_summary(ctx))
        procs.check()
        if run_milp:
            rows = write_stage4_summary(ctx)
            ctx.log(f"phase 4 finished: {len(rows)} runs recorded, {ctx.scheduler.pending()} tasks left in the queue")
            if not instances_for_milp(ctx):
                ctx.log("phase 4: no instance to run")
                code = 1
            if ctx.scheduler.errors:
                code = 1
    finally:
        if lock is not None:
            lock.__exit__(None, None, None)
    return 3 if ctx.stop_requested() else code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("pilot", "full", "smoke"))
    ap.add_argument("--workers", type=int, help="MILP processes in parallel (Gurobi, Threads = 1); default: "
                                                "milp.workers of final_config.json")
    ap.add_argument("--bases", nargs="+", help="only these bases (default: all of instances/salbp but the excluded ones)")
    ap.add_argument("--root", type=Path, help="default CAMPAIGN/<mode>")
    ap.add_argument("--retry-errors", action="store_true", help="redo the candidates whose record is an error")
    ap.add_argument("--phases", default="0123,4", help="comma-separated: 0123 = config, generation, synthesis, acceptance; 4 = MILP")
    ap.add_argument("--init-dest", nargs=2, type=Path, metavar=("SRC", "DEST"))
    a = ap.parse_args(argv)
    if a.init_dest:
        return init_dest(*a.init_dest)
    if not a.mode:
        ap.error("--mode or --init-dest")
    procs.manage()                                       # every child in its own process group
    received: list = []
    install_signal_handlers(received)
    ctx = Ctx(a.mode, a.root or CAMPAIGN / a.mode, a.workers, a.bases, a.retry_errors)
    pid_file = ctx.root / "final_pipeline.pid"
    (ctx.root / "STOP").unlink(missing_ok=True)          # a STOP file of the previous stop
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    try:
        code = run_phases(ctx, a.phases.split(","))
        if a.mode == "pilot" and code != 3:
            pilot_report(ctx)
        write_stage_summaries(ctx)
    except procs.Interrupted:
        code = 128 + int(received[0] if received else signal.SIGTERM)
        cause = (f"signal {int(received[0])}" if received else
                 f"a child was stopped from outside, exit status {procs.external_stop}")
        ctx.log(f"terminated ({cause}): the children were killed, nothing of the "
                f"interrupted steps is recorded; run the same command again to resume")
    finally:
        pid_file.unlink(missing_ok=True)
    ctx.log(f"final_pipeline {a.mode} finished (exit {code})"
            + (" - stopped by the STOP file: run the same command again to resume" if code == 3 else ""))
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
