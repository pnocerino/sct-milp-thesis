"""Details saved per run (02/11/2026): incumbents with Work and time, last root bound, guard algorithm, CSV columns.
One real solve of the MERTENS fixture (Gurobi)."""

from pathlib import Path

from campaign import paths
from campaign.milp import RUN_COLUMNS, Job, RunWriter, _config
from campaign.records import append_csv_row, prep_path, read_csv, write_csv, write_json_atomic
from sct_milp.batch import prepare_instance, run_variant
from sct_milp.io_instance import _instance_files
from sct_milp.model_types import best_incumbent

MERTENS = paths.PYTHON_CODE / "tests" / "dataset" / "MERTENS"


def _solve(tmp_path, **cfg):
    prep = prepare_instance(_instance_files(MERTENS), variants=("V1",))
    return run_variant(prep, "V1", 0, _config(strengthen=True, **cfg), tmp_path)


def test_solve_records_the_incumbents(tmp_path):
    r = _solve(tmp_path)
    s = r["solution"]["stats"]
    assert r["status"] == "OPTIMAL" and s["incumbents"]
    assert s["first_sol_time_s"] == s["incumbents"][0][0] and s["first_sol_work"] == s["incumbents"][0][1]
    assert s["best_sol_work"] == best_incumbent(s["incumbents"])[1] and abs(best_incumbent(s["incumbents"])[2] - s["obj"]) < 1e-6
    assert 0 <= s["first_sol_work"] <= s["best_sol_work"] <= s["work_units"]
    assert s["first_sol_time_s"] <= s["best_sol_time_s"] <= s["runtime"]
    assert abs(s["abs_gap"] - (s["obj"] - s["obj_bound"])) < 1e-9
    assert s["root_bound_last"] is not None
    tr = s["trajectory"]
    assert tr and tr[-1][0] == s["runtime"] and abs(tr[-1][2] - s["obj_bound"]) < 1e-9 and abs(tr[-1][3] - s["obj"]) < 1e-9
    assert all(a[0] <= b[0] and a[2] <= b[2] + 1e-9 for a, b in zip(tr, tr[1:]))      # time and bound never go back
    assert all(p[3] is None or p[3] >= s["obj"] - 1e-6 for p in tr)


def test_best_incumbent_is_the_first_with_the_final_objective():
    # the solver reports the same solution again later and at the end of the run
    inc = [[1.0, 2.0, 30.0], [5.0, 7.0, 20.0], [6.0, 8.0, 20.0 + 1e-7], [40.0, 90.0, 20.0]]
    assert best_incumbent(inc) == [5.0, 7.0, 20.0]
    assert best_incumbent([[1.0, 2.0, 30.0]]) == [1.0, 2.0, 30.0]


def test_row_takes_best_sol_from_the_incumbents_of_an_old_json(tmp_path):
    r = _hard_run()
    r["solution"]["stats"]["incumbents"] = [[4.0, 3.0, 12.0], [9.0, 8.0, 10.0], [20.0, 1500.0, 10.0]]
    r["solution"]["stats"].update(best_sol_time_s=20.0, best_sol_work=1500.0)          # as written before the correction
    RunWriter(tmp_path, lambda *_: None, None)(_job(tmp_path), r)
    row = read_csv(tmp_path / "results_forced.csv")[0]
    assert (row["best_sol_time_s"], row["best_sol_work"]) == ("9", "8") and row["work_units"] == "1500"


def _job(tmp_path, variant="V1", algorithm="PARTITIONBDD"):
    folder = tmp_path / "forced" / "A"
    write_json_atomic(prep_path(folder), {"guards": {"guard_algorithm": algorithm}})
    rec = {"name": "A", "family": "forced", "base": "B", "critical_path": 1.0, "derived_critical_path": 2.0, "v1": None}
    return Job("run", folder, rec, variant, 0, _config(strengthen=True, presolve=-1, work_limit=1500.0), tmp_path / "sub")


def _hard_run(variant="V1"):
    stats = {"obj": 10.0, "obj_bound": 7.0, "abs_gap": 3.0, "mip_gap": 0.3, "root_bound_last": 6.5, "first_sol_obj": 12.0,
             "first_sol_time_s": 4.0, "first_sol_work": 3.0, "best_sol_time_s": 9.0, "best_sol_work": 8.0, "work_units": 1500.0,
             "runtime": 20.0, "root_relaxation_bound": None, "root_bound_after_cuts": None}
    return {"variant": variant, "seed": 0, "status": "WORK_LIMIT", "validation": {"ok": True, "errors": []},
            "solution": {"makespan": 10.0, "stats": stats}}


def test_row_of_a_run_stopped_by_the_limit(tmp_path):
    RunWriter(tmp_path, lambda *_: None, None)(_job(tmp_path), _hard_run())
    [row] = read_csv(tmp_path / "results_forced.csv")
    assert list(row) == RUN_COLUMNS
    assert row["status"] == "WORK_LIMIT" and row["objective"] == "10" and row["bound"] == "7" and row["abs_gap"] == "3"
    assert row["mip_gap"] == "0,3" and row["root_bound_last"] == "6,5" and row["guard_algorithm"] == "PARTITIONBDD"
    assert (row["first_sol_obj"], row["first_sol_time_s"], row["first_sol_work"]) == ("12", "4", "3")
    assert (row["best_sol_time_s"], row["best_sol_work"]) == ("9", "8")
    assert row["optimal_proof_work"] == ""                     # the optimum was not reached


def test_row_of_an_optimal_run_has_the_work_of_the_proof(tmp_path):
    r = _hard_run()
    r["status"] = "OPTIMAL"
    RunWriter(tmp_path, lambda *_: None, None)(_job(tmp_path), r)
    assert read_csv(tmp_path / "results_forced.csv")[0]["optimal_proof_work"] == "1500"


def test_a_csv_with_the_old_columns_stays_aligned(tmp_path):
    path = tmp_path / "results_forced.csv"
    old = ["instance", "variant", "status"]
    write_csv(path, old, [{"instance": "A", "variant": "V1", "status": "OPTIMAL"}])
    append_csv_row(path, RUN_COLUMNS, {"instance": "B", "variant": "V2", "status": "WORK_LIMIT", "first_sol_work": 3.0})
    rows = read_csv(path)
    assert list(rows[1]) == old and rows[1] == {"instance": "B", "variant": "V2", "status": "WORK_LIMIT"}
