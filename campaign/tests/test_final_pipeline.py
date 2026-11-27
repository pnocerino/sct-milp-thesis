"""LINUX_KIT/final_pipeline.py and milp_scheduler.py (26/11/2026): decisions, concurrent MILP stage, STOP and
termination, shared LP relaxation, check 4 by the controllable arc leaving S_A, no forced candidate."""
import dataclasses
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from campaign import paths

sys.path.append(str(paths.CAMPAIGN / "LINUX_KIT"))

import final_pipeline as fp                                   # noqa: E402
import milp_scheduler as ms                                   # noqa: E402
from automationSupremica import generate_instance             # noqa: E402
from campaign import generate, milp, worker                   # noqa: E402
from campaign.records import (prep_path, read_candidate, read_csv, write_candidate,  # noqa: E402
                              write_json_atomic)
from sct_milp import procs                                    # noqa: E402
from sct_milp import supremica_bdd as sb                      # noqa: E402

# task 3 and 1 -> 4, 1 -> 2; with the two resources a blocking state exists (ESEMPIO_BLOCCO), without them none does
DATA = {"tau": {"1": 4, "2": 2, "3": 3, "4": 1}, "predecessors": {"1": [], "2": [1], "3": [], "4": [3, 1]},
        "task_type": {"1": "single", "2": "single", "3": "single", "4": "single"}}
BLOCKING = "RESOURCE Tool: holds { 2 -> 2, 3 -> 3 }\nRESOURCE Fix: holds { 1 -> 1, 3 -> 4 }\n"
NOT_BLOCKING = "RESOURCE Tool: holds { 2 -> 2, 3 -> 3 }\n"


@pytest.fixture(autouse=True)
def _clean_procs():
    procs.reset()
    yield
    procs.reset()


def make_instance(folder: Path, constraints: str = BLOCKING) -> Path:
    """NAME.json / NAME.constraints / NAME.wmod in ``folder`` (the framework only: no Supremica)."""
    folder.mkdir(parents=True, exist_ok=True)
    name = folder.name
    (folder / f"{name}.json").write_text(json.dumps(DATA), encoding="utf-8")
    (folder / f"{name}.constraints").write_text(constraints, encoding="utf-8")
    res = generate_instance(folder / f"{name}.json", folder / f"{name}.constraints", None)
    assert res.status == "GENERATED", res.message
    return folder


def prepared(root: Path, name: str, status: str = "accepted") -> tuple[Path, dict]:
    folder = make_instance(root / "forced" / name)
    rec = {"name": name, "base": name.split("_")[0], "family": "forced", "seed": 0, "status": status,
           "critical_path": 6.0, "derived_critical_path": 8.0, "v1": None, "checks": {}, "states": {}}
    write_candidate(folder, rec)
    write_json_atomic(prep_path(folder), {"name": name, "excluded": {"V2": None, "V3": None}, "layout_error": None,
                                          "guards": {}, "supervisors": {}})
    return folder, rec


def settings(variants=("V1",), presolve=(-1, 0), seeds=(0,)):
    return milp.Settings(variants=tuple(variants), presolve=tuple(presolve), seeds=tuple(seeds), work_limit=200.0,
                         time_limit=None)


def fake_run(folder, variant, seed, cfg, out_dir, lp_cache=None):
    return {"variant": variant, "seed": seed, "status": "OPTIMAL", "validation": {"ok": True},
            "solution": {"makespan": 9.0, "stats": {}}}


def fake_lp(folder, variant, cfg, lp_out):
    from sct_milp.supremica_bdd import sha256
    folder = Path(folder)
    write_json_atomic(lp_out, {"variant": variant, "strengthen": cfg.strengthen, "lp_status": "OPTIMAL", "lp_bound": 6.0,
                               "wmod_sha256": sha256(folder / f"{folder.name}.wmod")})
    return None


# --------------------------------------------------------------------------- decisions

def test_decisions_full_mode(tmp_path):
    ctx = fp.Ctx("full", tmp_path / "root", None, None, False)
    quota = {b: ctx.quota_for(b) for b in ctx.bases}
    assert len(quota) == 18 and sum(sum(q.values()) for q in quota.values()) == 56
    assert quota["TONGE70"] == {"forced": 2, "mixed": 1} and quota["HESKIA"] == {"forced": 2, "mixed": 2}
    assert quota["JACKSON"] == {"forced": 1, "mixed": 1}
    assert not {"MUKHERJE", "ARC111", "SCHOLL", "BARTHOLD", "BARTHOL2", "WEE-MAG", "LUTZ3"} & set(quota)
    assert {b for b in ctx.bases if ctx.limit_for(b) == 10} == {"ARC83", "LUTZ2"}
    assert ctx.limit_for("TONGE70") == 60                                    # 70 tasks: "up to 70"
    assert ctx.workers == 14 and ctx.bdd_timeout == 43200
    s = fp.milp_settings(ctx)
    assert s.variants == ("V1", "V2", "V3", "V4", "V5", "V6") and s.presolve == (-1, 0) and s.seeds == tuple(range(10))
    assert s.time_limit is None and s.work_limit == 10000 and s.threads == 1
    assert s.solver_config().time_limit is None
    cfg = json.loads(fp.CONFIG_FILE.read_text(encoding="utf-8"))
    assert all(v is not None for v in cfg["decisions"].values()) and len(cfg["excluded_bases"]) == 7


def test_decisions_that_would_set_hard_instances_aside_are_refused(tmp_path):
    cfg = json.loads(fp.CONFIG_FILE.read_text(encoding="utf-8"))
    cfg["decisions"]["hard_per_family"] = 1
    (tmp_path / "c.json").write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(SystemExit, match="hard_per_family"):
        fp.load_config("full", tmp_path / "c.json")


def test_no_monolithic_fallback_above_100_tasks(tmp_path):
    ctx = fp.Ctx("pilot", tmp_path / "root", 1, None, False)
    assert ctx.algs_for("BARTHOLD") == ["PARTITIONBDD"] and ctx.algs_for("WEE-MAG") == ["PARTITIONBDD", "MONOLITHICBDD"]
    ctx.tasks["WEE-MAG"] = 101
    assert ctx.algs_for("WEE-MAG") == ["PARTITIONBDD"]


# --------------------------------------------------------------------------- item 9: no forced candidate

def _rejected(ctx, base, family, seed, hard_full):
    return {"name": f"{base}_{family}_s{seed}", "status": "rejected_check6", "guards": {"file": "x"},
            "checks": {"6": {"result": "failed"}}}


def test_pilot_does_not_force_a_candidate(tmp_path, monkeypatch):
    ctx = fp.Ctx("pilot", tmp_path / "root", 1, ["JACKSON"], False)
    monkeypatch.setattr(fp, "process_candidate", _rejected)
    out = fp.pilot_base(ctx, "JACKSON")
    assert out["instance"] is None and out["missing"] == 1 and out["candidates"] == ctx.limit_for("JACKSON")


def test_quota_shortfall_is_kept_and_reported(tmp_path, monkeypatch):
    ctx = fp.Ctx("full", tmp_path / "root", 1, ["ARC83"], False)

    def one_forced(ctx_, base, family, seed, hard_full):
        ok = family == "forced" and seed in (0, 1)
        return {"name": "x", "status": "accepted" if ok else "rejected_check6"}

    monkeypatch.setattr(fp, "process_candidate", one_forced)
    out = fp.run_base(ctx, "ARC83")
    assert out["kept"] == {"forced": 2, "mixed": 0} and out["missing"] == 1
    assert out["candidates"] == out["limit"] == 10 and not out["quota_reached"]
    fp.campaign_report(ctx, [out])
    text = (ctx.root / "campaign_report.md").read_text(encoding="utf-8")
    assert "**2** of 3 asked" in text and "ARC83: 1 missing (limit of 10 candidates reached)" in text
    pilot = fp.Ctx("pilot", tmp_path / "pilot", 1, ["ARC83"], False)
    fp.campaign_report(pilot, [{"base": "ARC83", "error": "boom"}])
    assert "**0** of 1 asked" in (pilot.root / "campaign_report.md").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- item 6: STOP and termination

def test_stop_is_checked_before_every_candidate(tmp_path, monkeypatch):
    for mode, fn in (("full", fp.run_base), ("pilot", fp.pilot_base), ("smoke", fp.run_base)):
        ctx = fp.Ctx(mode, tmp_path / mode, 1, ["JACKSON"], False)
        seen = []

        def stop_after_the_first(ctx_, base, family, seed, hard_full):
            seen.append((family, seed))
            (ctx_.root / "STOP").write_text("")
            return {"name": "x", "status": "rejected_check6"}

        monkeypatch.setattr(fp, "process_candidate", stop_after_the_first)
        out = fn(ctx, "JACKSON")
        assert len(seen) == 1 and out["stopped"], mode


def test_stop_prevents_check_6(tmp_path, monkeypatch):
    ctx = fp.Ctx("full", tmp_path / "root", 1, ["JACKSON"], False)
    (ctx.root / "STOP").write_text("")
    monkeypatch.setattr("campaign.generate.make_candidate", lambda *a, **k: {"status": "pending_milp"})
    monkeypatch.setattr(fp, "acceptance", lambda *a: pytest.fail("check 6 is a MILP run: not after STOP"))
    assert fp.process_candidate(ctx, "JACKSON", "forced", 0, False)["status"] == "pending_milp"


@pytest.mark.parametrize("raises", [True, False])
def test_an_interrupted_candidate_leaves_no_record(tmp_path, raises):
    def evaluator(cand, folder):
        folder.mkdir(parents=True, exist_ok=True)
        procs.terminate()
        if raises:
            procs.check()
        return generate._record(cand, cand.base, cand.family, cand.seed)     # even if the step "ends normally"

    with pytest.raises(procs.Interrupted):
        generate.make_candidate("JACKSON", "forced", 0, tmp_path, evaluator=evaluator)
    assert not list(tmp_path.rglob("candidate.json"))


def test_terminate_kills_the_children_and_no_new_one_starts():
    procs.manage()
    p = procs.popen([sys.executable, "-c", "import time; time.sleep(60)"])
    t0 = time.perf_counter()
    assert procs.terminate() == 1
    p.wait(timeout=20)
    assert time.perf_counter() - t0 < 20
    with pytest.raises(procs.Interrupted):
        procs.check_child(p.returncode)
    with pytest.raises(procs.Interrupted):
        procs.popen([sys.executable, "-c", "pass"])
    assert not issubclass(procs.Interrupted, Exception)          # no "except Exception" may record it


def test_a_child_stopped_from_outside_terminates_the_pipeline(tmp_path):
    folder, rec = prepared(tmp_path, "A_forced_s0")
    procs.manage()
    log = []

    def killed_from_outside(*a, **k):
        p = procs.popen([sys.executable, "-c", "raise SystemExit(143)"])       # a JVM that got SIGTERM
        p.wait()
        procs.done(p)
        procs.check_child(p.returncode)
        pytest.fail("not seen as an interruption")

    sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(seeds=(0, 1)), [[0, 1]], 2, log.append,
                           runner=killed_from_outside, lp_runner=fake_lp)
    sch.add(folder, rec)
    sch.start()
    sch.close()
    sch.join()
    assert procs.terminating() and procs.external_stop == 143 and sch.pending() > 0
    assert any("interrupted, not recorded" in line for line in log)
    assert not list((tmp_path / "results").glob("results_*.csv"))


def test_unmanaged_children_behave_as_before():
    p = procs.popen([sys.executable, "-c", "raise SystemExit(143)"])
    p.wait()
    procs.done(p)
    procs.check_child(p.returncode)                              # not an interruption outside the pipeline


def test_stop_file_starts_no_milp_task(tmp_path):
    folder, rec = prepared(tmp_path, "A_forced_s0")
    (tmp_path / "STOP").write_text("")
    sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(), [[0]], 2, lambda *_: None,
                           runner=lambda *a, **k: pytest.fail("run after STOP"),
                           lp_runner=lambda *a: pytest.fail("LP after STOP"))
    sch.add(folder, rec)
    sch.start()
    sch.close()
    sch.join()
    assert sch.stopped and sch.pending() > 0 and not list((tmp_path / "results").glob("results_*.csv"))


def test_stop_during_the_runs_then_resume(tmp_path):
    folder, rec = prepared(tmp_path, "A_forced_s0")
    done = []

    def stop_after_the_first(*a, **k):
        done.append(a[1:3])
        (tmp_path / "STOP").write_text("")
        return fake_run(*a, **k)

    for runner in (stop_after_the_first, fake_run):
        sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(seeds=(0, 1)), [[0, 1]], 1, lambda *_: None,
                               runner=runner, lp_runner=fake_lp)
        sch.add(folder, rec)
        sch.start()
        sch.close()
        sch.join()
        rows = read_csv(tmp_path / "results" / "results_forced.csv")
        if runner is stop_after_the_first:
            assert len(rows) == 1
            (tmp_path / "STOP").unlink()
    assert len(rows) == 4 and len({(r["presolve"], r["seed"]) for r in rows}) == 4          # no run twice


def test_sigterm_kills_the_running_milp_and_records_nothing(tmp_path):
    folder, rec = prepared(tmp_path, "A_forced_s0")
    procs.manage()
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    received, started = [], threading.Event()
    fp.install_signal_handlers(received)

    def long_run(*a, **k):
        p = procs.popen([sys.executable, "-c", "import time; time.sleep(60)"])
        started.set()
        p.wait()
        procs.done(p)
        procs.check_child(p.returncode)
        return fake_run(*a)

    try:
        sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(), [[0]], 2, lambda *_: None,
                               runner=long_run, lp_runner=fake_lp)
        sch.add(folder, rec)
        sch.start()
        sch.close()
        assert started.wait(30)
        t0 = time.perf_counter()
        signal.raise_signal(signal.SIGTERM)                     # as `kill -TERM <pid>` on Linux
        sch.join()
        assert time.perf_counter() - t0 < 30 and received == [signal.SIGTERM]
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    assert not list((tmp_path / "results").glob("results_*.csv")) and not sch.errors


# --------------------------------------------------------------------------- item 5: MILP while generating

def test_order_seed_blocks_then_size_and_lp_first(tmp_path):
    small, rs = prepared(tmp_path, "A_forced_s0")
    big, rb = prepared(tmp_path, "B_forced_s0")
    order = []

    def runner(folder, variant, seed, cfg, out_dir, lp_cache=None):
        order.append((Path(folder).name[0], seed, "run", cfg.presolve))
        assert lp_cache.is_file(), "a run started before the LP of its (instance, variant)"
        return fake_run(folder, variant, seed, cfg, out_dir)

    def lp(folder, variant, cfg, lp_out):
        order.append((Path(folder).name[0], None, "lp", cfg.presolve))
        return fake_lp(folder, variant, cfg, lp_out)

    sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(seeds=(0, 5)), [[0, 1, 2, 3, 4], [5, 6, 7, 8, 9]],
                           1, lambda *_: None, runner=runner, lp_runner=lp)
    sizes = {"A_forced_s0": 10, "B_forced_s0": 20}
    ms_size, ms.instance_size = ms.instance_size, lambda f: sizes[Path(f).name]
    try:
        sch.add(small, rs)
        sch.add(big, rb)
    finally:
        ms.instance_size = ms_size
    sch.start()
    sch.close()
    sch.join()
    assert [o[:3] for o in order if o[2] == "lp"] == [("B", None, "lp"), ("A", None, "lp")]
    assert all(o[3] == -1 for o in order if o[2] == "lp")                       # LP with the default presolve
    assert len([o for o in order if o[2] == "lp"]) == 2                        # once per (instance, variant)
    runs = [(o[0], o[1]) for o in order if o[2] == "run"]
    assert runs == [("B", 0)] * 2 + [("A", 0)] * 2 + [("B", 5)] * 2 + [("A", 5)] * 2


def test_milp_runs_while_the_generation_goes_on(tmp_path, monkeypatch):
    ctx = fp.Ctx("smoke", tmp_path / "root", 2, ["JACKSON"], False)
    ran = threading.Event()
    make = fp.make_scheduler

    def runner(*a, **k):
        ran.set()
        return fake_run(*a)

    monkeypatch.setattr(fp, "make_scheduler", lambda c: make(c, runner=runner, lp_runner=fake_lp))
    monkeypatch.setattr(fp, "phase0", lambda c: None)

    def generation(c):
        folder, rec = prepared(c.root, "JACKSON_forced_s0")
        c.scheduler.add(folder, rec)
        assert ran.wait(30), "no MILP run before the end of the generation"
        return []

    monkeypatch.setattr(fp, "phase123", generation)
    assert fp.run_phases(ctx, ["0123", "4"]) == 0
    rows = read_csv(ctx.root / "results" / "results_forced.csv")
    assert len(rows) == 6 * 2                                                   # V1-V6 x presolve default, 0
    assert not (ctx.root / "results" / "run.lock").exists()


def test_resume_queues_only_the_missing_runs(tmp_path):
    folder, rec = prepared(tmp_path, "A_forced_s0")
    for expected in (2, 0):
        sch = ms.MilpScheduler(tmp_path, tmp_path / "results", settings(), [[0]], 1, lambda *_: None,
                               runner=fake_run, lp_runner=fake_lp)
        assert sch.add(folder, rec) == expected and sch.add(folder, rec) == 0
        sch.start()
        sch.close()
        sch.join()


# --------------------------------------------------------------------------- item 7: LP once, phases timed

def test_the_lp_is_solved_once_and_the_phases_are_timed(tmp_path):
    folder = make_instance(tmp_path / "gen" / "T_forced_s0")
    cfg = milp._config(strengthen=True, work_limit=200.0, time_limit=None, presolve=0, output_flag=0)
    lp_out = worker.lp_file(tmp_path / "out", "forced", folder.name, "V1", True)
    res = worker.execute_lp({"task": "lp", "folder": str(folder), "variant": "V1",
                             "config": dataclasses.asdict(cfg), "lp_out": str(lp_out)})
    assert res["status"] == "OK" and res["lp_bound"] == pytest.approx(6.0) and res["lp_s"] > 0
    assert res["presolve"] == "default"
    out = []
    for i, (presolve, seed, cache) in enumerate([(0, 0, lp_out), (-1, 1, lp_out), (0, 0, None)]):
        spec = worker.spec_for(folder, "V1", seed, dataclasses.replace(cfg, presolve=presolve), tmp_path / f"r{i}")
        if cache:
            spec["lp_cache"] = str(cache)
        out.append(worker.execute(spec))
    for r in out[:2]:
        st = r["solution"]["stats"]
        assert st["lp_source"] == "shared" and st["lp_s"] == 0 and st["lp_once_s"] == res["lp_s"]
        assert st["lp_bound"] == res["lp_bound"] and r["status"] == "OPTIMAL" and r["solution"]["makespan"] == 9
    own = out[2]["solution"]["stats"]
    assert own["lp_source"] == "this run" and own["lp_s"] > 0 and own["lp_bound"] == pytest.approx(res["lp_bound"])
    for r in out:
        assert all(r["timing"][k] is not None and r["timing"][k] >= 0
                   for k in ("prepare_s", "build_s", "lp_s", "mip_s", "validation_s"))
        assert r["solution"]["stats"]["trajectory"]                             # trajectories still saved
    rec = {"name": folder.name, "family": "forced", "base": "T", "critical_path": 6.0, "derived_critical_path": 8.0}
    row = milp.run_row(out[0], rec, cfg, None)
    assert {"prepare_s", "build_s", "lp_s", "mip_s", "validation_s", "lp_source", "lp_once_s"} <= set(milp.RUN_COLUMNS)
    assert row["lp_source"] == "shared" and row["mip_s"] > 0 and row["time_limit"] is None
    # a cache computed from another model file is not used
    stale = json.loads(lp_out.read_text(encoding="utf-8")) | {"wmod_sha256": "0" * 64}
    lp_out.write_text(json.dumps(stale), encoding="utf-8")
    assert not ms.lp_is_valid(lp_out, folder, "V1", True)
    spec = worker.spec_for(folder, "V1", 2, cfg, tmp_path / "r3") | {"lp_cache": str(lp_out)}
    assert worker.execute(spec)["solution"]["stats"]["lp_source"] == "this run"


# --------------------------------------------------------------------------- check 6: WorkLimit instead of wall time

def test_check6_has_a_work_limit_and_no_time_limit(tmp_path):
    from campaign.config import GeneratorConfig, read_cfg
    cfg_file = read_cfg()
    assert cfg_file["GEN_CHECK6_WORK_LIMIT"] == "800" and "GEN_CHECK6_TIME_LIMIT" not in cfg_file
    assert GeneratorConfig.from_cfg().check6_work_limit == 800
    assert GeneratorConfig.from_cfg(tmp_path / "missing.cfg").check6_work_limit == 800
    (tmp_path / "c.cfg").write_text("GEN_CHECK6_WORK_LIMIT=1234\n", encoding="utf-8")
    assert GeneratorConfig.from_cfg(tmp_path / "c.cfg").check6_work_limit == 1234
    job = milp.check6_job(tmp_path / "forced" / "X", {"name": "X"}, GeneratorConfig.from_cfg().check6_work_limit)
    assert (job.cfg.work_limit, job.cfg.time_limit, job.cfg.threads, job.cfg.seed, job.cfg.presolve,
            job.cfg.strengthen) == (800, None, 1, 0, -1, True)
    ctx = fp.Ctx("full", tmp_path / "root", None, None, False)
    check6 = fp.collect_manifest(ctx)["check6"]
    assert check6["work_limit"] == 800 and check6["time_limit"] is None and check6["threads"] == 1


def test_check6_sets_the_work_limit_on_the_solver_and_a_reached_limit_is_work_limit(tmp_path):
    """A real V1 run: with a WorkLimit too small the status is WORK_LIMIT (classified hard or rejected, never by time)."""
    folder = make_instance(tmp_path / "gen" / "T_forced_s0")
    for limit, expected in ((800.0, "OPTIMAL"), (1e-6, "WORK_LIMIT")):
        job = milp.check6_job(folder, {"name": folder.name}, limit)
        spec = worker.spec_for(folder, "V1", 0, job.cfg, tmp_path / f"c6_{expected}")
        r = worker.execute(spec)
        assert r["status"] == expected and r["config"]["time_limit"] is None and r["config"]["work_limit"] == limit
        prm = (tmp_path / f"c6_{expected}" / "logs" / r["gurobi_final"]["params_file"]).read_text()
        set_params = dict(line.split()[:2] for line in prm.splitlines() if len(line.split()) >= 2)
        assert "WorkLimit" in set_params and "TimeLimit" not in set_params and set_params["Threads"] == "1"
    assert milp.classify_check6(r, 6.0, 8.0)["status"] in ("hard", "rejected_check6")


# --------------------------------------------------------------------------- item 8: check 4 (needs Supremica)

@pytest.mark.parametrize("constraints,blocking", [(BLOCKING, True), (NOT_BLOCKING, False), ("", False)])
def test_check4_agrees_with_the_count_of_the_uncontrolled_states(tmp_path, constraints, blocking):
    folder = make_instance(tmp_path / "X", constraints)
    wmod = folder / "X.wmod"
    guards = sb.canonical(wmod, tmp_path / "bdd", 600, big=True, uncontrolled_reach=False)
    chk = sb.check_guards(wmod, Path(guards["guards"]["xls"]), tmp_path / "bdd" / "check.json", timeout=600,
                          uncontrolled_reach=False)
    old = int(sb.explore(wmod, tmp_path / "bdd" / "unc.json", timeout=600)["reachable_states"])
    assert chk["blocking_exit"]["uncontrollable"] == []
    assert sb.blocking_exists(chk) == (old > chk["closed_loop_states"]) == blocking


def test_check4_refuses_an_uncontrollable_exit_and_old_results():
    with pytest.raises(sb.BddError, match="not controllable"):
        sb.blocking_exists({"blocking_exit": {"controllable": [], "uncontrollable": ["done_1"]}})
    with pytest.raises(sb.BddError, match="blocking_exit"):
        sb.blocking_exists({})
