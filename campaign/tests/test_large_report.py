"""campaign.large_report: seconds of a run, estimate and batch files; nothing is run."""

import json

from campaign.batches import make_batches, write_batch_file
from campaign.large_report import estimate, run_seconds

MODEL = {"ratio": {"V1|default": 1.0, "V2|default": 0.5, "V1|0": 2.0, "V2|0": 1.0},
         "s_per_work": {k: 2.0 for k in ("V1|default", "V2|default", "V1|0", "V2|0")},
         "overhead_s": {k: 10.0 for k in ("V1|default", "V2|default", "V1|0", "V2|0")}, "mean_concurrency": 3.5}


def _rec(status, work, name="A"):
    return {"name": name, "status": status, "v1": {"work": work, "wall_s": 120.0, "runtime": 100.0}}


def test_accepted_uses_the_ratio_and_the_limit():
    assert run_seconds(_rec("accepted", 100.0), None, MODEL, "V1", "0", 1500.0) == (2 * 200 + 20, 2 * 200 + 20)
    assert run_seconds(_rec("accepted", 1000.0), None, MODEL, "V1", "0", 1500.0) == (2 * 1500 + 20, 2 * 1500 + 20)


def test_hard_goes_from_the_ratio_to_the_limit():
    assert run_seconds(_rec("hard", 200.0), None, MODEL, "V2", "default", 1500.0) == (2 * 100 + 20, 2 * 1500 + 20)


def test_excluded_variant_costs_nothing():
    prep = {"excluded": {"V2": "guards: timeout", "V3": None}}
    assert run_seconds(_rec("hard", 200.0), prep, MODEL, "V2", "0", 1500.0) == (0.0, 0.0)


def test_estimate_divides_by_the_measured_concurrency():
    e = estimate([(_rec("hard", 200.0), None)], MODEL, ["V1", "V2"], ["default", "0"], 3, 1500.0, 4)
    high = 4 * (2 * 1500 + 20) * 3
    assert e["runs"] == 12 and e["concurrency"] == 3.5
    assert abs(e["wall_hours_high"] - high / 3.5 / 3600) < 1e-9 and e["wall_hours_low"] < e["wall_hours_high"]
    excl = estimate([(_rec("hard", 200.0), {"excluded": {"V2": "x"}})], MODEL, ["V1", "V2"], ["default", "0"], 3, 1500.0, 4)
    assert excl["runs"] == 6


def test_reduced_batches_are_readable_by_the_runner(tmp_path):
    from campaign.milp import load_batches
    unit = [{"instance": f"I{k}", "seconds_8_runs": 3600.0} for k in range(4)]
    b = make_batches(unit, [0, 1, 2], 4, 2.0, variants=["V1", "V4"], presolve=["default"], efficiency=0.875)
    assert sum(x["n_units"] for x in b) == 12 and "24 runs" not in b[0]["description"]
    assert all(x["variants"] == ["V1", "V4"] and x["presolve"] == ["default"] for x in b)
    assert "measured" in b[0]["description"] and "14 runs" in b[0]["description"]      # 7 units x 2 runs
    path = tmp_path / "b.json"
    write_batch_file(path, b)
    loaded = load_batches(path)
    assert set(loaded) == {x["name"] for x in b}
    seen = {(i, s) for x in loaded.values() for part in x["parts"] for i in part["instances"] for s in part["seeds"]}
    assert len(seen) == 12 and json.loads(path.read_text(encoding="utf-8"))["batches"]
