"""Stage 4 of the final pipeline: the MILP runs of an instance start as soon as its prep.json is ready (and its row
is in guards_manifest.csv), while the generation of the other bases goes on.

One priority queue, served by ``workers`` threads, one process per task (campaign.worker, Threads = 1):
- task "lp": the LP relaxation of one (instance, variant), default presolve, computed ONCE and stored in
  <out>/<family>/NAME/lp/; the runs of that pair are queued only after it, and read it;
- task "run": one (instance, variant, presolve, seed).
Order (smallest key first): (seed block, -size, instance, LP before runs, variant, presolve, seed). So among the tasks
that are READY, those of an earlier seed block come first and, inside a block, the larger instances come first. While
the generation is still running the order cannot be global: a worker never waits for an instance that does not exist
yet. size = L x (events + states and edges of all automata) of NAME.wmod (the order of the number of variables of V1).

STOP (ROOT/STOP or <out>/STOP) is checked before every task: no new task is started, the running ones finish.
On SIGTERM the pipeline calls sct_milp.procs.terminate(): the workers are killed, nothing of them is recorded.
Resume: rows in results_<family>.csv and run JSONs are reused (campaign.milp.plan_instance), LP files too.
"""

from __future__ import annotations

import dataclasses
import heapq
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent
if str(KIT.parent) not in sys.path:
    sys.path.insert(0, str(KIT.parent))

from campaign import paths  # noqa: E402,F401  (sys.path of sct_milp)
from campaign import guards_manifest, milp, worker  # noqa: E402
from campaign.records import prep_path, read_json, write_json_atomic  # noqa: E402
from sct_milp import procs  # noqa: E402

LP, RUN = 0, 1


def instance_size(folder: Path) -> int:
    from sct_milp.io_instance import load_task_data
    from sct_milp.io_wmod import parse_wmod
    from sct_milp.preprocessing import build_system
    folder = Path(folder)
    automata = parse_wmod(str(folder / f"{folder.name}.wmod"))
    system = build_system(automata, load_task_data(folder / f"{folder.name}.json").durations)
    events = set()
    for a in automata.values():
        events |= set(a.alphabet)
    return system.L * (len(events) + sum(len(a.states) + len(a.edges) for a in automata.values()))


def lp_is_valid(path: Path, folder: Path, variant: str, strengthen: bool) -> bool:
    """A stored relaxation is reused only if the model and guard files still have the hashes it was computed from."""
    from sct_milp.supremica_bdd import sha256
    data = read_json(path) if Path(path).is_file() else None
    if not data or data.get("variant") != variant or data.get("strengthen") != strengthen:
        return False
    folder = Path(folder)
    wmod = folder / (f"{folder.name}_comp.wmod" if variant in ("V3", "V6") else f"{folder.name}.wmod")
    if not wmod.is_file() or sha256(wmod) != data.get("wmod_sha256"):
        return False
    if variant in ("V2", "V5"):
        xls = folder / f"{folder.name}.xls"
        return xls.is_file() and sha256(xls) == data.get("guards_sha256")
    return True


def subprocess_lp(folder: Path, variant: str, cfg, lp_out: Path) -> str | None:
    """One LP task in its own worker process; None if it succeeded, else why not."""
    spec = {"task": "lp", "folder": str(folder), "variant": variant, "config": dataclasses.asdict(cfg),
            "lp_out": str(lp_out)}
    p = milp.run_worker(spec)
    if p.returncode == 0 and Path(lp_out).is_file():
        return None
    if p.returncode in milp.INTERRUPTED_CODES:
        raise procs.Interrupted(f"LP worker interrupted (exit {p.returncode})")
    return f"exit {p.returncode}: " + " | ".join((p.stderr or "").strip().splitlines()[-3:])


@dataclasses.dataclass
class Task:
    kind: int
    folder: Path
    rec: dict
    variant: str
    size: int
    job: object = None            # campaign.milp.Job of a run
    lp_out: Path | None = None

    @property
    def label(self) -> str:
        if self.kind == LP:
            return f"lp_{self.rec['name']}_{self.variant}"
        return self.job.key


class MilpScheduler:
    def __init__(self, root: Path, out: Path, settings, seed_blocks: list[list[int]], workers: int, log,
                 runner=None, lp_runner=None):
        self.root, self.out, self.s = Path(root), Path(out), settings
        self.blocks = [set(b) for b in seed_blocks]
        self.workers, self.log = max(1, int(workers)), log
        self.runner = runner or milp.subprocess_runner
        self.lp_runner = lp_runner or subprocess_lp
        self.cond = threading.Condition()
        self.write_lock = threading.Lock()          # CSV rows, progress log, reading of the done keys
        self.heap: list = []
        self.counter = itertools.count()
        self.held: dict[tuple[str, str], list[Task]] = {}       # runs waiting for the LP of (instance, variant)
        self.submitted: set[str] = set()
        self.inflight = 0
        self.closed = False
        self.stopped = False
        self.errors: list[str] = []
        self.threads: list[threading.Thread] = []
        self.writer = milp.RunWriter(self.out, lambda text: None, self.out / "progress.log")

    # ------------------------------------------------------------------ queue
    def block_of(self, seed: int) -> int:
        return next((i for i, b in enumerate(self.blocks) if seed in b), len(self.blocks))

    def key(self, t: Task) -> tuple:
        v = self.s.variants.index(t.variant)
        if t.kind == LP:
            return (0, -t.size, t.rec["name"], LP, v, 0, 0)
        return (self.block_of(t.job.seed), -t.size, t.rec["name"], RUN, v,
                self.s.presolve.index(t.job.cfg.presolve), t.job.seed)

    def _push(self, t: Task) -> None:               # caller holds self.cond
        heapq.heappush(self.heap, (self.key(t), next(self.counter), t))
        self.cond.notify_all()

    def stop_requested(self) -> bool:
        return (self.root / milp.STOP_FILE).is_file() or (self.out / milp.STOP_FILE).is_file()

    def add(self, folder: Path, rec: dict) -> int:
        """Queue the missing runs of one prepared instance (idempotent); rows of excluded or recovered runs are
        written at once. Returns the number of runs queued."""
        folder = Path(folder)
        with self.cond:
            if rec["name"] in self.submitted:
                return 0
        prep = read_json(prep_path(folder))
        if prep is None or prep.get("layout_error"):
            self.log(f"MILP: {rec['name']} skipped: " + ("no prep.json" if prep is None else prep["layout_error"]))
            return 0
        size = instance_size(folder)
        refusal = guards_manifest.check(guards_manifest.load(self.root), folder, rec["name"])
        with self.write_lock:
            plan = milp.plan_instance(folder, rec, self.s, self.out, milp.done_keys(self.out))
            runs: dict[str, list[Task]] = {}
            refused = 0
            for what, job in plan:
                if job.variant in milp.GUARD_VARIANTS and refusal and what in ("run", "recover"):
                    refused += 1
                elif what == "excluded":
                    self.writer(job, {"variant": job.variant, "seed": job.seed, "status": "EXCLUDED",
                                      "error_type": "Excluded",
                                      "error_message": milp.excluded_reason(prep["excluded"], job.variant)})
                elif what == "recover":
                    path = worker.run_file(job.out_dir, rec["name"], job.variant, job.seed)
                    self.writer(job, json.loads(path.read_text(encoding="utf-8")), recovered=True)
                else:
                    runs.setdefault(job.variant, []).append(Task(RUN, folder, rec, job.variant, size, job=job))
        if refused:
            self.log(f"MILP: {rec['name']}: {refused} V2/V5 runs REFUSED (not recorded): {refusal}")
        n = 0
        with self.cond:
            if rec["name"] in self.submitted:
                return 0
            self.submitted.add(rec["name"])
            for variant, tasks in runs.items():
                lp = worker.lp_file(self.out, rec["family"], rec["name"], variant, self.s.strengthen)
                for t in tasks:
                    t.lp_out = lp
                n += len(tasks)
                if lp_is_valid(lp, folder, variant, self.s.strengthen):
                    for t in tasks:
                        self._push(t)
                else:
                    self.held[(rec["name"], variant)] = tasks
                    self._push(Task(LP, folder, rec, variant, size, lp_out=lp))
        self.log(f"MILP: {rec['name']} queued: {n} runs, {len(runs)} variants (size {size})")
        return n

    def _take(self) -> Task | None:
        with self.cond:
            while True:
                if procs.terminating():
                    return None
                if self.stop_requested():
                    if not self.stopped:
                        self.stopped = True
                        self.log("MILP: STOP file found: no new LP or run is started, the running ones finish")
                    self.cond.notify_all()
                    return None
                if self.heap:
                    self.inflight += 1
                    return heapq.heappop(self.heap)[2]
                if self.closed and self.inflight == 0:
                    self.cond.notify_all()
                    return None
                self.cond.wait(0.5)

    # ------------------------------------------------------------------ execution
    def _execute(self, t: Task) -> None:
        marker = self.out / milp.RUNNING_DIR / f"{t.label}.json"
        write_json_atomic(marker, {"pid": os.getpid(), "started": milp._now(), "instance": t.rec["name"],
                                   "variant": t.variant, "kind": "lp" if t.kind == LP else "run",
                                   "presolve": None if t.kind == LP else t.job.presolve,
                                   "seed": None if t.kind == LP else t.job.seed})
        try:
            if t.kind == LP:
                self._execute_lp(t)
            else:
                self._execute_run(t)
        finally:
            marker.unlink(missing_ok=True)

    def _execute_lp(self, t: Task) -> None:
        cfg = dataclasses.replace(self.s.solver_config(), presolve=-1)
        why = None
        try:
            t.lp_out.unlink(missing_ok=True)
            why = self.lp_runner(t.folder, t.variant, cfg, t.lp_out)
        except Exception as exc:                                  # noqa: BLE001
            why = f"{type(exc).__name__}: {exc}"
        if why is not None:
            self.log(f"MILP: LP of {t.rec['name']} {t.variant} failed ({why}); its runs compute it themselves")
        with self.cond:
            for run in self.held.pop((t.rec["name"], t.variant), []):
                self._push(run)

    def _execute_run(self, t: Task) -> None:
        job = t.job
        t0 = time.perf_counter()
        r = self.runner(job.folder, job.variant, job.seed, job.cfg, job.out_dir, lp_cache=t.lp_out)
        if r is None:
            self.log(f"MILP: {job.key}: interrupted, not recorded")
            return
        if r.get("status") == milp.REFUSED:
            self.log(f"MILP: {job.key}: REFUSED, not recorded: {r.get('error_message')}")
            return
        r.setdefault("process", {})["wall_s"] = time.perf_counter() - t0
        with self.write_lock:
            self.writer(job, r)

    def _loop(self) -> None:
        while True:
            t = self._take()
            if t is None:
                return
            try:
                self._execute(t)
            except procs.Interrupted as exc:
                self.log(f"MILP: {t.label} interrupted, not recorded: {exc}")
                return
            except Exception as exc:                              # noqa: BLE001
                self.errors.append(f"{t.label}: {type(exc).__name__}: {exc}")
                self.log(f"MILP: ERROR in the scheduler on {t.label}: {type(exc).__name__}: {exc}")
            finally:
                with self.cond:
                    self.inflight -= 1
                    self.cond.notify_all()

    def start(self) -> None:
        os.environ["SCT_PARALLEL_RUNS"] = str(self.workers)       # recorded by every worker
        self.threads = [threading.Thread(target=self._loop, name=f"milp-{i}", daemon=True) for i in range(self.workers)]
        for th in self.threads:
            th.start()

    def close(self) -> None:
        """No more instances will be added: the threads end when the queue is empty."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def join(self, every: float = 60.0, tick=None) -> None:
        """Wait for the threads (the sleeps let the main thread receive the signals)."""
        last = time.monotonic()
        while any(th.is_alive() for th in self.threads):
            time.sleep(0.2)
            if tick is not None and time.monotonic() - last >= every:
                last = time.monotonic()
                tick()

    def pending(self) -> int:
        with self.cond:
            return len(self.heap) + sum(len(v) for v in self.held.values())
