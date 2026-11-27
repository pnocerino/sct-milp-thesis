"""V5 = V4 + V2 (09/11/2026): guard constraints of V2 and derived precedences of V4 in one model; same optimum as V1
on a small instance of GEN_CAMPAIGN (read only, outputs in tmp_path). Gurobi."""

import pytest

from campaign import paths
from campaign.milp import _config, excluded_reason
from sct_milp.batch import prepare_instance, run_variant
from sct_milp.io_instance import _instance_files

FOLDER = paths.CAMPAIGN / "GEN_CAMPAIGN" / "forced" / "JACKSON_forced_s0"
pytestmark = pytest.mark.skipif(not FOLDER.is_dir(), reason="GEN_CAMPAIGN/forced/JACKSON_forced_s0 not available")


def test_v5_has_guards_and_derived_precedences_and_the_optimum_of_v1(tmp_path):
    prep = prepare_instance(_instance_files(FOLDER), variants=("V1", "V2", "V4", "V5"))
    v2, v4, v5 = prep.variants["V2"], prep.variants["V4"], prep.variants["V5"]
    assert v5.status == "READY" and v5.conjunctions is v2.conjunctions and v5.derived == v4.derived
    assert v5.conjunctions and v5.derived
    cfg = _config(strengthen=True, work_limit=1500.0, presolve=-1)
    runs = {v: run_variant(prep, v, 0, cfg, tmp_path) for v in ("V1", "V2", "V4", "V5")}
    assert {r["status"] for r in runs.values()} == {"OPTIMAL"}
    assert len({r["solution"]["makespan"] for r in runs.values()}) == 1
    s5, s2, s4 = (runs[v]["solution"]["stats"] for v in ("V5", "V2", "V4"))
    assert s5["num_derived_constrs"] == s4["num_derived_constrs"] > 0
    assert s5["num_constrs"] == s2["num_constrs"] + s4["num_derived_constrs"]      # V2 model + the DER_ rows of V4
    assert runs["V5"]["validation"]["ok"] and runs["V5"]["guards_sha256"] == prep.input_sha256["guards"]


def test_v5_is_excluded_with_v2():
    assert excluded_reason({"V2": "guards: DNF", "V3": None}, "V5").startswith("V5 uses the guards of V2")
    assert excluded_reason({"V2": None}, "V5") is None and excluded_reason({"V3": "x"}, "V3") == "x"
