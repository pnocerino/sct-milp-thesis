"""campaign.large_gen: PARTITIONBDD synthesis without a state limit, hard instances in the quota, fallback of the guards.
Real BDD runs on JACKSON (Windows + Supremica of config/campaign.cfg); the MILP runner is a fake."""

import json
import subprocess
import sys
import time

import pytest

from campaign import large_gen as lg
from campaign import paths
from campaign.config import GeneratorConfig
from campaign.generate import make_candidate
from campaign.prepare import _run
from campaign.records import ACCEPTED, HARD, prep_path, read_candidate
from sct_milp import supremica_bdd as sb
from sct_milp.io_instance import _instance_files

LC = lg.LargeConfig(bdd_timeout=300.0, cli_timeout=300.0, java_xss="16m", java_xmx="1g")


def _supremica_available() -> bool:
    if not paths.CONFIG.is_file():
        return False
    from pathlib import Path
    from campaign.config import read_cfg
    return (Path(read_cfg().get("SUPREMICA_HOME", "")) / "Supremica.jar").is_file()


pytestmark = pytest.mark.skipif(not _supremica_available(), reason="Windows with Supremica (config/campaign.cfg) needed")


@pytest.fixture(autouse=True)
def jvm():
    saved = dict(sb.JVM_OVERRIDES)
    LC.apply_jvm()
    yield
    sb.JVM_OVERRIDES.clear()
    sb.JVM_OVERRIDES.update(saved)


def _candidate(tmp_path, family="forced", seed=0, lc=LC):
    from functools import partial
    return make_candidate("JACKSON", family, seed, tmp_path, None, evaluator=partial(lg.evaluate_large, lc=lc))


def test_checks_and_v4_from_partitionbdd(tmp_path):
    rec = _candidate(tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    assert rec["status"] == "pending_milp" and rec["bdd"]["algorithm"] == "PARTITIONBDD"
    assert rec["bdd"]["S_A"]["algorithm"] == "PARTITIONBDD" and rec["max_states"] is None
    assert rec["checks"]["2"]["check"] == lg.CHECK_2 and rec["checks"]["2"]["result"] == "passed"
    assert rec["states"]["uncontrolled"] > rec["states"]["S_A"] > 0
    # same counts and CP_D as the canonical MONOLITHICBDD route of the campaign generator
    mono = make_candidate("JACKSON", "forced", 0, tmp_path / "mono")
    assert (mono["states"], mono["derived_critical_path"]) == (rec["states"], rec["derived_critical_path"])
    derived = json.loads((folder / "pipeline" / f"{rec['name']}_derived.json").read_text(encoding="utf-8"))
    assert "PARTITIONBDD" in derived["source"] and derived["derived_critical_path"] == rec["derived_critical_path"]
    process = json.loads((folder / "pipeline" / "bdd_partition" / f"{rec['name']}_cli_bdd.json").read_text(encoding="utf-8"))
    assert process["process"]["xmx"] == "1g" and process["process"]["xss"] == "16m"


def test_synthesis_timeout_is_check_2(tmp_path):
    rec = _candidate(tmp_path, lc=lg.LargeConfig(bdd_timeout=0.05, java_xss="16m", java_xmx="1g"))
    assert rec["status"] == "rejected_check2" and rec["synthesis_failure"] == "timeout" and rec["rejected_at"] == "2"
    assert "timeout" in rec["checks"]["2"]["detail"]


def test_empty_supervisor_is_check_3(tmp_path):
    from campaign.patterns import Candidate, PatternUse
    from conftest import base_data
    texts = ["RULE a: start_5 if not started(2)", "RULE b: start_2 if not started(5)"]
    uses = [PatternUse("P1", t.split()[1].rstrip(":"), (), t, 0.0, False, 0) for t in texts]
    rec = lg.evaluate_large(Candidate("JACKSON", "forced", 99, uses, base_data("JACKSON"), 25.0), tmp_path / "c", LC)
    assert rec["status"] == "rejected_check3"


def _v1_run(status, obj, bound):
    return {"status": status, "validation": {"ok": True, "errors": []}, "process": {"wall_s": 1.0},
            "solution": {"status": status, "makespan": obj, "stats": {"obj_bound": bound, "work_units": 5.0, "runtime": 1.0}}}


def test_hard_instances_count_in_the_quota_and_mixed_records_the_choice_estimate(tmp_path):
    """TIME_LIMIT at every check 6: each family reaches its quota with hard instances, none is hard_extra."""
    seen = []

    def runner(folder, variant, seed, cfg, out_dir):
        seen.append((folder.name, cfg.time_limit, cfg.work_limit, cfg.presolve))
        return _v1_run("TIME_LIMIT", 60.0, 26.0)

    prepared = []

    def fake_prepare(folder, lc):
        prepared.append(folder.name)
        return {"guards": {"ok": True, "detail": "-"}, "supervisors": {"ok": True, "detail": "-"}}

    cfg = GeneratorConfig()
    res = lg.generate_large(tmp_path, ["JACKSON"], cfg, LC, per_family=2, max_per_base=20, runner=runner,
                            prepare_fn=fake_prepare)
    assert res["bases"]["JACKSON"]["forced"] == 2 and res["bases"]["JACKSON"]["mixed"] == 2
    assert {t[1:] for t in seen} == {(None, 800.0, -1)}
    recs = [read_candidate(f) for f in (tmp_path / "forced").iterdir()] + [read_candidate(f) for f in (tmp_path / "mixed").iterdir()]
    kept = [r for r in recs if r["status"] == HARD]
    assert len(kept) == 4 and len(prepared) == 4 and not [r for r in recs if r["status"] == "hard_extra"]
    for r in kept:
        assert r["v1"]["objective"] == 60.0 and r["v1"]["bound"] == 26.0 and r["derived_critical_path"] is not None
        if r["family"] == "mixed":
            assert r["choice_gap_estimate"] == 60.0 - r["derived_critical_path"]
        else:
            assert "choice_gap_estimate" not in r


def test_tonge_style_limit_stops_after_the_candidates(tmp_path):
    def runner(folder, variant, seed, cfg, out_dir):
        return _v1_run("OPTIMAL", 25.0, 25.0)                 # V1 = CP: every candidate rejected at check 6

    res = lg.generate_large(tmp_path, ["JACKSON"], GeneratorConfig(), LC, max_candidates={"JACKSON": 3}, runner=runner,
                            prepare_fn=lambda f, lc: pytest.fail("nothing to prepare"))
    assert res["bases"]["JACKSON"] == {"candidates": 3, "forced": 0, "mixed": 0}


def test_prepare_uses_monolithic_guards_and_the_comp_module(tmp_path):
    rec = _candidate(tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    rec["status"] = ACCEPTED
    from campaign.records import write_candidate
    write_candidate(folder, rec)
    prep = lg.prepare_large(folder, LC)
    g, s = prep["guards"], prep["supervisors"]
    assert g["ok"] and g["guard_algorithm"] == "MONOLITHICBDD" and len(g["attempts"]) == 1 and g["check_algorithm"] == "PARTITIONBDD"
    assert g["args"][3:] == list(sb.CANONICAL_GUARD_ARGS)     # canonical invocation
    assert s["ok"] and s["closed_loop"] == rec["states"]["S_A"]
    assert prep["excluded"] == {"V2": None, "V3": None} and prep["layout_error"] is None
    files = _instance_files(folder)
    assert files.guards is not None and files.comp_wmod is not None
    assert (tmp_path / "guards_manifest.csv").is_file()
    assert lg.prepare_large(folder, LC) == prep               # done: skipped


def test_guards_fall_back_to_partitionbdd_and_record_it(tmp_path):
    rec = _candidate(tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    rec["status"] = HARD
    from campaign.records import write_candidate
    write_candidate(folder, rec)
    calls = []

    def generate(wmod, out_dir, timeout, algorithm):
        calls.append(algorithm)
        if algorithm == "MONOLITHICBDD":
            raise sb.BddError(f"canonical guard generation: timeout after {timeout} s")
        return sb.generate_guards(wmod, out_dir, timeout, algorithm)

    prep = lg.prepare_large(folder, LC, generate)
    g = prep["guards"]
    assert calls == ["MONOLITHICBDD", "PARTITIONBDD"] and g["guard_algorithm"] == "PARTITIONBDD"
    assert g["attempts"][0]["failure"] == "timeout" and g["attempts"][1]["finished"]
    assert "--algorithm" in g["args"] and "PARTITIONBDD" in g["args"] and "MONOLITHICBDD" not in g["args"]
    assert g["ok"] and "PARTITIONBDD" in g["source"]


def test_no_guards_at_all_excludes_v2(tmp_path):
    rec = _candidate(tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    rec["status"] = HARD
    from campaign.records import write_candidate
    write_candidate(folder, rec)

    def generate(wmod, out_dir, timeout, algorithm):
        raise sb.BddError(f"canonical guard generation: timeout after {timeout} s")

    prep = lg.prepare_large(folder, LC, generate)
    assert "MONOLITHICBDD timeout; PARTITIONBDD timeout" in prep["excluded"]["V2"] and prep["excluded"]["V3"] is None


def test_timeout_kills_the_child_of_cmd():
    t0 = time.perf_counter()
    code, out = _run(["cmd", "/c", "ping -n 30 127.0.0.1 >nul"], 1.0)
    assert code == -1 and "timeout after" in out and time.perf_counter() - t0 < 15


def test_failure_kind_reads_the_console(tmp_path):
    console = tmp_path / "c.txt"
    console.write_text("Exception in thread main java.lang.StackOverflowError\n", encoding="utf-8")
    assert lg.failure_kind(sb.BddError("exit 1"), console) == "stack_overflow"
    assert lg.failure_kind(sb.BddError("x: timeout after 3 s")) == "timeout"
    assert lg.failure_kind(sb.BddError("java.lang.OutOfMemoryError")) == "out_of_memory"
    assert lg.failure_kind(sb.BddError("other")) == "error"
