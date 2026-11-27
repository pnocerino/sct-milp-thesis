"""Tests B1-B13 of SPEC_batch §9 on the student's MERTENS files (tests/dataset/MERTENS)."""

from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import pytest

from sct_milp.batch import (SolverConfig, comparison_row, load_batch_config, prepare_instance, round_solution,
                            run_batch, run_instance)
from sct_milp.io_instance import discover_instances
from sct_milp.milp_model import build_model, dispose
from sct_milp.synthesis_log import parse_synthesis_log

DATASET = Path(__file__).parent / "dataset"
MERTENS = DATASET / "MERTENS"


def _cfg() -> SolverConfig:
    return load_batch_config(None)


def _prepare(root: Path, name: str = "MERTENS"):
    files = {f.name: f for f in discover_instances(root)}[name]
    return prepare_instance(files)


def _copy_mertens(tmp_path: Path, skip: tuple[str, ...] = ()) -> Path:
    dst = tmp_path / "MERTENS"
    dst.mkdir()
    for f in MERTENS.iterdir():
        if f.name not in skip:
            shutil.copy(f, dst / f.name)
    return dst


@pytest.fixture(scope="module")
def mertens():
    return _prepare(DATASET)


@pytest.fixture(scope="module")
def mertens_runs(mertens, tmp_path_factory):
    out = tmp_path_factory.mktemp("results")
    records = run_instance(mertens, ("V1", "V2", "V3"), (0,), _cfg(), out, echo=lambda s: None)
    return {r["variant"]: r for r in records}


def _print_run(r: dict) -> None:
    """Solution and validator output, printed when a hand prediction is not met (SPEC_batch §9)."""
    print(json.dumps({k: r.get(k) for k in ("status", "solution", "validation", "cross_check",
                                             "error_type", "error_message")}, indent=1, default=str))


# --------------------------------------------------------------------------- discovery and checks

def test_B1_discovery():
    instances = discover_instances(DATASET)
    assert [i.name for i in instances] == ["MERTENS"]
    inst = instances[0]
    assert inst.error is None
    assert inst.json == MERTENS / "MERTENS.json"
    assert inst.wmod == MERTENS / "MERTENS.wmod"
    assert inst.guards == MERTENS / "MERTENS.xls"
    assert inst.comp_wmod == MERTENS / "MERTENS_comp.wmod"


def test_B6_missing_guards(tmp_path):
    _copy_mertens(tmp_path, skip=("MERTENS.xls",))
    prep = _prepare(tmp_path)
    assert prep.error_type is None
    assert prep.variants["V2"].status == "NOT_AVAILABLE"
    records = run_instance(prep, ("V1", "V2", "V3"), (0,), _cfg(), tmp_path / "out", echo=lambda s: None)
    status = {r["variant"]: r["status"] for r in records}
    assert status == {"V1": "OPTIMAL", "V2": "NOT_AVAILABLE", "V3": "OPTIMAL"}


def test_B7_two_xls(tmp_path):
    folder = _copy_mertens(tmp_path)
    shutil.copy(folder / "MERTENS.xls", folder / "MERTENS_old.xls")
    prep = _prepare(tmp_path)
    assert prep.error_type is not None
    assert "MERTENS_old.xls" in prep.error_message
    records = run_instance(prep, ("V1", "V2", "V3"), (0,), _cfg(), tmp_path / "out", echo=lambda s: None)
    assert [r["status"] for r in records] == ["ERROR"]


def test_B8_cyclic_task_declared_single(tmp_path):
    folder = _copy_mertens(tmp_path)
    data = json.loads((folder / "MERTENS.json").read_text(encoding="utf-8"))
    cyclic = [j for j, t in data["task_type"].items() if t != "single"]
    assert cyclic == ["8"]
    data["task_type"]["8"] = "single"
    (folder / "MERTENS.json").write_text(json.dumps(data), encoding="utf-8")
    prep = _prepare(tmp_path)
    assert prep.error_type == "ValueError"
    assert "task '8'" in prep.error_message and "repetitive" in prep.error_message


def test_B9_comp_with_modified_precedence(tmp_path):
    folder = _copy_mertens(tmp_path)
    text = (folder / "MERTENS_comp.wmod").read_text(encoding="utf-8")
    head, tail = text.split('Name="prec_T1_T2"', 1)
    old = '<Edge Source="S1" Target="S2">'
    assert old in tail
    (folder / "MERTENS_comp.wmod").write_text(head + 'Name="prec_T1_T2"' + tail.replace(old, '<Edge Source="S1" Target="S0">', 1),
                                              encoding="utf-8")
    prep = _prepare(tmp_path)
    assert prep.error_type is None
    assert prep.variants["V3"].status == "ERROR"
    assert "prec_T1_T2" in prep.variants["V3"].error_message
    assert prep.variants["V1"].status == "READY"
    assert prep.variants["V2"].status == "READY"


def test_B10_broken_instance_does_not_stop_batch(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _copy_mertens(root)
    broken = root / "BROKEN"
    broken.mkdir()
    (broken / "BROKEN.json").write_text("{not json", encoding="utf-8")
    shutil.copy(MERTENS / "MERTENS.wmod", broken / "BROKEN.wmod")
    out = tmp_path / "out"
    records, comparison = run_batch(root, out, _cfg(), variants=("V1",), echo=lambda s: None)
    by_instance = {r["instance"]: r for r in records}
    assert by_instance["BROKEN"]["status"] == "ERROR"
    assert by_instance["BROKEN"]["error_type"] == "JSONDecodeError"
    assert by_instance["MERTENS"]["status"] == "OPTIMAL"
    with open(out / "BROKEN_MERTENS_results.csv", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter=";"))
    assert {r["instance"]: r["status"] for r in rows} == {"BROKEN": "ERROR", "MERTENS": "OPTIMAL"}
    assert (out / "BROKEN_MERTENS_comparison.csv").exists()


# --------------------------------------------------------------------------- synthesis log

REAL_MONOLITHIC_LOG = MERTENS / "MERTENS_synthesis_log.txt"


@pytest.mark.skipif(not REAL_MONOLITHIC_LOG.exists(), reason="the student's real monolithic log is not in the fixture yet")
def test_B11_real_log():
    log = parse_synthesis_log(REAL_MONOLITHIC_LOG)
    assert log == {"bdd_vars": 66, "synthesis_ms": 10, "supervisor_states": 53, "guard_generation_ms": 5}


def test_B11_log_patterns(tmp_path):
    """Same values as B11, on the example lines of SPEC_batch §4."""
    path = tmp_path / "log.txt"
    path.write_text("Number of used BDD variables: 66\n"
                    "Synthesis completed after 10 milliseconds.\n"
                    "The nonblocking and controllable supervisor consists of 53 states.\n"
                    "The guards were generated in 5 milliseconds.\n", encoding="utf-8")
    assert parse_synthesis_log(path) == {"bdd_vars": 66, "synthesis_ms": 10, "supervisor_states": 53,
                                         "guard_generation_ms": 5}
    assert parse_synthesis_log(tmp_path / "missing.txt")["bdd_vars"] is None
    comp = tmp_path / "comp.txt"
    comp.write_text("something\nCompleted after 2 seconds\n", encoding="utf-8")
    assert parse_synthesis_log(comp, compositional=True)["synthesis_ms"] == 2000


# --------------------------------------------------------------------------- runs on MERTENS

def test_B2_V1(mertens_runs):
    r = mertens_runs["V1"]
    if not (r["status"] == "OPTIMAL" and r["solution"]["makespan"] == pytest.approx(20)):
        _print_run(r)
    assert r["status"] == "OPTIMAL"
    assert r["solution"]["makespan"] == pytest.approx(20)
    assert r["validation"]["ok"] is True


def test_B3_V2(mertens_runs):
    r = mertens_runs["V2"]
    if not (r["status"] == "OPTIMAL" and (r.get("solution") or {}).get("makespan") == pytest.approx(20)):
        _print_run(r)
    assert r["status"] == "OPTIMAL"
    assert r["solution"]["makespan"] == pytest.approx(20)
    assert r["validation"]["ok"] is True


def test_B4_V1_cross_check_guards(mertens_runs):
    # MERTENS_1 fixture: the V1 optimum (20) already satisfies the guards of MERTENS.xls
    cross = mertens_runs["V1"]["cross_check"]
    if cross.get("v1_admissible_for_guards") is not True:
        _print_run(mertens_runs["V1"])
    assert cross["v1_admissible_for_guards"] is True
    assert cross["v1_guards_violation"] is None


def test_B5_V3(mertens, mertens_runs):
    v3 = mertens.variants["V3"]
    assert v3.status == "READY", v3.error_message
    sups = v3.info["additional_components"]
    assert [(s["name"], s["kind"], s["num_states"], s["marked"]) for s in sups] == [
        ("SUP_1", "SUPERVISOR", 3, ["S:2"]),
    ]
    assert set(v3.info["supervisor_renaming"]) == {"SUP_1"}
    assert all(n.startswith("output:{") for n in v3.info["supervisor_renaming"].values())
    assert v3.system.tasks["8"].R == 2

    r = mertens_runs["V3"]
    if not (r["status"] == "OPTIMAL" and r["solution"]["makespan"] == pytest.approx(20)):
        _print_run(r)
    assert r["status"] == "OPTIMAL"
    assert r["solution"]["makespan"] == pytest.approx(20)
    assert r["validation"]["ok"] is True
    # MERTENS_1 fixture: the V1 optimum (20) already satisfies the compositional supervisor
    assert mertens_runs["V1"]["cross_check"]["v1_admissible_for_comp"] is True


def test_B13_constraint_names_V3(mertens):
    v3 = mertens.variants["V3"]
    cfg = SolverConfig(output_flag=0)
    handle = build_model(v3.system, None, cfg)
    try:
        names = [v.VarName for v in handle.model.getVars()] + [c.ConstrName for c in handle.model.getConstrs()]
    finally:
        dispose(handle)
    assert max(len(n) for n in names) <= 255
    originals = list(v3.info["supervisor_renaming"].values())
    assert not [n for n in names if any(o in n for o in originals)]
    assert not [n for n in names if "output:" in n]
    assert any("[SUP_1]" in n for n in names)


def test_rounding_before_validation(mertens):
    system = mertens.variants["V1"].system
    steps = [(1, "start_1", 1e-5), (2, "done_1", 0.99998)]
    rounded, makespan, info = round_solution(system, steps, 0.99998)
    assert rounded == [(1, "start_1", 0.0), (2, "done_1", 1.0)] and makespan == 1.0
    assert info["applied"] and info["max_deviation"] == pytest.approx(2e-5)


def test_seed_mismatch_tolerance(mertens):
    def rec(seed, makespan):
        return {"variant": "V1", "seed": seed, "status": "OPTIMAL",
                "solution": {"makespan": makespan, "stats": {"runtime": 1.0, "node_count": 0, "work_units": 0.1}}}
    row = comparison_row(mertens, [rec(0, 17.0), rec(1, 17.00005)], ("V1",))
    assert row["seed_mismatch"] is False and row["makespan_V1"] == 17.0
    row = comparison_row(mertens, [rec(0, 17.0), rec(1, 17.001)], ("V1",))
    assert row["seed_mismatch"] is True


def test_B12_two_seeds(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _copy_mertens(root)
    records, comparison = run_batch(root, tmp_path / "out", _cfg(), variants=("V1",), seeds=(0, 1),
                                    echo=lambda s: None)
    makespans = [r["solution"]["makespan"] for r in records]
    assert len(makespans) == 2 and makespans[0] == pytest.approx(makespans[1])
    assert comparison[0]["seed_mismatch"] is False
    assert (tmp_path / "out" / "logs" / "MERTENS_V1_seed0.log").exists()
    assert (tmp_path / "out" / "logs" / "MERTENS_V1_seed1.log").exists()
    assert (tmp_path / "out" / "runs" / "MERTENS_V1_seed1.json").exists()
