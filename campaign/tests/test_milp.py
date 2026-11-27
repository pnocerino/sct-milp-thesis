"""campaign.milp without Gurobi: check 6 classification, resume, exclusions, optimum check, settings guard.

The runner of sct_milp.batch is replaced by a fake that writes the run JSON like ``_run_one`` does.
"""

import json

import pytest

from campaign.generate import make_candidate
from campaign.milp import RUN_COLUMNS, Settings, campaign_status, classify_check6, load_batches, run_campaign
from campaign.records import prep_path, read_candidate, read_csv, write_csv, write_json_atomic


def _run(status="OPTIMAL", obj=33.0, bound=33.0, ok=True):
    sol = None if obj is None and status != "OPTIMAL" else {
        "status": status, "makespan": obj, "stats": {"obj_bound": bound, "work_units": 1.5, "runtime": 0.1,
                                                      "node_count": 10, "num_vars": 5, "num_constrs": 7}}
    return {"status": status, "solution": sol, "validation": {"ok": ok if sol else None, "errors": []}}


def test_classify_check6():
    r = classify_check6(_run(obj=33.0), 25.0, 29.0)
    assert r["status"] == "accepted" and r["gap"] == 8.0 and r["gap_closed_by_v4"] == 0.5
    assert classify_check6(_run(obj=25.0), 25.0, 25.0)["status"] == "rejected_check6"
    h = classify_check6(_run("TIME_LIMIT", obj=40.0, bound=30.0), 25.0, 28.0)
    assert h["status"] == "hard" and h["gap"] is None and h["gap_upper"] == 15.0 and h["gap_lower"] == 5.0
    assert classify_check6(_run(ok=False), 25.0, 25.0)["status"] == "error_check6"
    assert classify_check6({"status": "ERROR", "error_message": "x"}, 25.0, 25.0)["status"] == "error_check6"


class FakeRunner:
    def __init__(self, objective=lambda variant: 33.0):
        self.calls = []
        self.objective = objective

    def __call__(self, folder, variant, seed, cfg, out_dir):
        self.calls.append((variant, seed, cfg.presolve, cfg.time_limit, cfg.work_limit))
        r = {"variant": variant, "seed": seed, **_run(obj=self.objective(variant)),
             "process": {"prepare_s": 0.5, "solve_wall_s": 1.0, "peak_working_set_mb": 123.0}}
        path = out_dir / "runs" / f"{folder.name}_{variant}_seed{seed}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(r), encoding="utf-8")
        return r


@pytest.fixture
def candidate(tmp_path):
    gen = tmp_path / "GEN"
    rec = make_candidate("JACKSON", "forced", 0, gen)
    folder = gen / "forced" / rec["name"]
    write_json_atomic(prep_path(folder), {"name": rec["name"], "layout_error": None,
                                          "excluded": {"V2": "guard check failed: test", "V3": None}})
    return gen, folder, rec


def test_campaign_resume_and_checks(candidate, tmp_path):
    gen, folder, rec = candidate
    out = tmp_path / "out"
    s = Settings(seeds=(0, 1), presolve=(-1, 0))
    fake = FakeRunner(objective=lambda v: 34.0 if v == "V3" else 33.0)
    stats = run_campaign(gen, out, s, runner=fake, echo=lambda *_: None)

    rec = read_candidate(folder)
    assert rec["status"] == "accepted" and rec["checks"]["6"]["result"] == "passed"
    assert rec["gap"] == 33.0 - 25.0
    assert fake.calls[0] == ("V1", 0, -1, None, 800.0)                     # check 6 run: WorkLimit, no TimeLimit
    assert stats["check6_run"] == 1 and stats["runs"] == 4 * 2 * 2
    rows = read_csv(out / "results_forced.csv")
    assert list(rows[0]) == RUN_COLUMNS and len(rows) == 16
    assert {r["status"] for r in rows if r["variant"] == "V2"} == {"EXCLUDED"}
    assert all("guard check failed" in r["error_message"] for r in rows if r["variant"] == "V2")
    assert {r["optimum_check"] for r in rows if r["variant"] in ("V1", "V4")} == {"equal"}
    assert {r["optimum_check"] for r in rows if r["variant"] == "V3"} == {"DIFFERENT"}
    assert all(c[3] == 86400.0 and c[4] == 1500.0 for c in fake.calls[1:])
    assert len(fake.calls) == 1 + 3 * 2 * 2                                 # V2 excluded: never solved

    n = len(fake.calls)
    assert run_campaign(gen, out, s, runner=fake, echo=lambda *_: None)["runs"] == 0
    assert len(fake.calls) == n                                             # nothing run again

    write_csv(out / "results_forced.csv", RUN_COLUMNS, rows[:-1])           # row lost, run JSON kept
    assert run_campaign(gen, out, s, runner=fake, echo=lambda *_: None)["runs"] == 1
    assert len(fake.calls) == n and len(read_csv(out / "results_forced.csv")) == 16

    with pytest.raises(SystemExit, match="Refused"):
        run_campaign(gen, out, Settings(seeds=(0,), work_limit=10.0), runner=fake, echo=lambda *_: None)


def test_trivial_instance_is_not_run(candidate, tmp_path):
    gen, folder, rec = candidate
    fake = FakeRunner(objective=lambda v: 25.0)
    stats = run_campaign(gen, tmp_path / "out", Settings(seeds=(0,)), runner=fake, echo=lambda *_: None)
    assert read_candidate(folder)["status"] == "rejected_check6" and stats["runs"] == 0 and len(fake.calls) == 1


def test_dry_run_calls_nothing(candidate, tmp_path):
    gen, folder, rec = candidate
    lines = []
    stats = run_campaign(gen, tmp_path / "out", Settings(seeds=(0,)), dry_run=True, echo=lines.append)
    assert read_candidate(folder)["status"] == "pending_milp"
    assert stats["runs"] == 8 and any("EXCLUDED" in l for l in lines)
    assert not (tmp_path / "out").exists()


def test_unprepared_instance_is_skipped(candidate, tmp_path):
    gen, folder, rec = candidate
    prep_path(folder).unlink()
    fake = FakeRunner()
    stats = run_campaign(gen, tmp_path / "out", Settings(seeds=(0,)), runner=fake, echo=lambda *_: None)
    assert stats["not_prepared"] == [rec["name"]] and len(fake.calls) == 1   # check 6 only


def test_wall_memory_and_progress_log(candidate, tmp_path):
    gen, folder, rec = candidate
    out, log = tmp_path / "out", tmp_path / "progress.log"
    run_campaign(gen, out, Settings(seeds=(0,), presolve=(-1,)), runner=FakeRunner(), echo=lambda *_: None,
                 progress_log=log)
    rows = read_csv(out / "results_forced.csv")
    solved = [r for r in rows if r["status"] == "OPTIMAL"]
    assert solved and all(r["peak_mem_mb"] == "123" and r["wall_s"] for r in solved)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 + 4 and "check6" in lines[0] and "accepted" in lines[0]
    assert read_candidate(folder)["v1"]["peak_mem_mb"] == 123.0


def test_workers_give_the_same_rows(candidate, tmp_path):
    gen, folder, rec = candidate
    s = Settings(seeds=(0, 1, 2), presolve=(-1, 0))
    run_campaign(gen, tmp_path / "a", s, runner=FakeRunner(), echo=lambda *_: None, workers=1)
    for r in (gen / "forced" / rec["name"] / "pipeline" / "check6").rglob("*.json"):
        r.unlink()
    rec0 = read_candidate(folder)
    rec0["status"] = "pending_milp"
    write_json_atomic(folder / "pipeline" / "candidate.json", rec0)
    fake = FakeRunner()
    stats = run_campaign(gen, tmp_path / "b", s, runner=fake, echo=lambda *_: None, workers=4)
    key = lambda r: (r["variant"], r["presolve"], r["seed"])
    a = sorted(read_csv(tmp_path / "a" / "results_forced.csv"), key=key)
    b = sorted(read_csv(tmp_path / "b" / "results_forced.csv"), key=key)
    drop = ("wall_s",)
    assert [{k: v for k, v in r.items() if k not in drop} for r in a] == \
           [{k: v for k, v in r.items() if k not in drop} for r in b]
    assert stats["runs"] == 24 and len(fake.calls) == 1 + 3 * 2 * 3
    with pytest.raises(SystemExit, match="threads 1"):
        run_campaign(gen, tmp_path / "c", Settings(threads=2), runner=fake, echo=lambda *_: None, workers=2)


def test_stop_file_and_resume(candidate, tmp_path):
    gen, folder, rec = candidate
    out = tmp_path / "out"
    s = Settings(seeds=(0, 1), presolve=(-1,))

    class Stopper(FakeRunner):
        def __call__(self, folder, variant, seed, cfg, out_dir):
            r = super().__call__(folder, variant, seed, cfg, out_dir)
            if len(self.calls) == 3:                     # check 6 + 2 runs, then STOP
                (out / "STOP").write_text("")
            return r

    stats = run_campaign(gen, out, s, runner=Stopper(), echo=lambda *_: None)
    assert stats["interrupted"] and len(read_csv(out / "results_forced.csv")) == 2 + 2   # + 2 rows V2 EXCLUDED
    fake = FakeRunner()
    stats = run_campaign(gen, out, s, runner=fake, echo=lambda *_: None)      # the STOP file is removed
    assert not stats["interrupted"] and len(fake.calls) == 6 - 2 and len(read_csv(out / "results_forced.csv")) == 8


def test_interrupted_run_is_not_recorded(candidate, tmp_path):
    gen, folder, rec = candidate
    out = tmp_path / "out"

    class Interrupted(FakeRunner):
        def __call__(self, folder, variant, seed, cfg, out_dir):
            if variant == "V3":
                self.calls.append((variant, seed))
                return None
            return super().__call__(folder, variant, seed, cfg, out_dir)

    stats = run_campaign(gen, out, Settings(seeds=(0,), presolve=(-1,)), runner=Interrupted(), echo=lambda *_: None)
    assert stats["interrupted"]
    assert "V3" not in {r["variant"] for r in read_csv(out / "results_forced.csv")}


def test_batches_and_status(candidate, tmp_path):
    gen, folder, rec = candidate
    out = tmp_path / "out"
    batch_file = tmp_path / "batches.json"
    batch_file.write_text(json.dumps({"batches": {
        "b1": {"instances": ["JACKSON_*"], "seeds": [0], "presolve": ["default"]},
        "b2": {"families": ["forced"], "seeds": [1, 2], "presolve": ["default", 0], "variants": ["V1", "V4"]},
        "none": {"instances": ["XYZ*"]}}}), encoding="utf-8")
    batches = load_batches(batch_file)
    s = Settings()
    st = {b["batch"]: b for b in campaign_status(gen, out, s, batches)}
    assert st["b1"]["total"] == 4 and st["b1"]["missing"] == 4 and st["b1"]["check6_pending"] == 1
    assert st["b2"]["total"] == 2 * 2 * 2 and st["none"]["instances"] == 0

    fake = FakeRunner()
    run_campaign(gen, out, s, runner=fake, echo=lambda *_: None, batch=batches["b1"])
    assert len(fake.calls) == 1 + 3                                          # check 6 + V1 V3 V4 (V2 excluded)
    st = {b["batch"]: b for b in campaign_status(gen, out, s, batches)}
    assert st["b1"]["finished"] == 4 and st["b1"]["missing"] == 0 and st["b1"]["check6_done"] == 1
    assert st["b2"]["finished"] == 0 and st["b2"]["missing"] == 8
    assert st["b1"]["statuses"] == {"OPTIMAL": 3, "EXCLUDED": 1}
    with pytest.raises(SystemExit, match="unknown keys"):
        batch_file.write_text(json.dumps({"batches": {"x": {"seed": [0]}}}), encoding="utf-8")
        load_batches(batch_file)


def test_V2_refused_when_the_guards_do_not_match_the_manifest(candidate, tmp_path):
    from campaign.guards_manifest import COLUMNS, MANIFEST
    from sct_milp.supremica_bdd import sha256
    gen, folder, rec = candidate
    write_json_atomic(prep_path(folder), {"name": rec["name"], "layout_error": None,
                                          "excluded": {"V2": None, "V3": None}})
    xls = folder / f"{rec['name']}.xls"
    xls.write_text("Edge <source, event, target>\tAutomaton\tGuard expression\tGuard size\n\n", encoding="utf-8")
    row = {"instance": rec["name"], "family": "forced", "sha256": "0" * 64}
    write_csv(gen / MANIFEST, COLUMNS, [row])
    fake = FakeRunner()
    stats = run_campaign(gen, tmp_path / "out", Settings(seeds=(0,), presolve=(-1,)), runner=fake, echo=lambda *_: None)
    rows = read_csv(tmp_path / "out" / "results_forced.csv")
    assert "V2" not in {r["variant"] for r in rows} and len(stats["refused_v2"]) == 1
    assert not any(c[0] == "V2" for c in fake.calls[1:])
    row["sha256"] = sha256(xls)                                             # matching hash: V2 runs
    write_csv(gen / MANIFEST, COLUMNS, [row])
    stats = run_campaign(gen, tmp_path / "out", Settings(seeds=(0,), presolve=(-1,)), runner=fake, echo=lambda *_: None)
    assert stats["refused_v2"] == [] and "V2" in {r["variant"] for r in read_csv(tmp_path / "out" / "results_forced.csv")}


def test_lock_refuses_a_second_process(candidate, tmp_path):
    gen, folder, rec = candidate
    out = tmp_path / "out"
    out.mkdir()
    import subprocess, sys
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        write_json_atomic(out / "run.lock", {"pid": p.pid, "started": "x"})
        with pytest.raises(SystemExit, match="in use"):
            run_campaign(gen, out, Settings(seeds=(0,)), runner=FakeRunner(), echo=lambda *_: None)
    finally:
        p.kill()
        p.wait()
    run_campaign(gen, out, Settings(seeds=(0,)), runner=FakeRunner(), echo=lambda *_: None)   # stale lock taken over
    assert not (out / "run.lock").exists()
