"""V6 = V4 + V3 (10/11/2026): compositional supervisors of V3 and derived precedences of V4 in one model; same optimum
as V1 on a small instance of GEN_CAMPAIGN (read only, outputs in tmp_path). Gurobi."""

import pytest

from campaign import paths
from campaign.milp import _config, excluded_reason
from sct_milp.batch import prepare_instance, run_variant
from sct_milp.io_instance import _instance_files

FOLDER = paths.CAMPAIGN / "GEN_CAMPAIGN" / "forced" / "JACKSON_forced_s0"
pytestmark = pytest.mark.skipif(not FOLDER.is_dir(), reason="GEN_CAMPAIGN/forced/JACKSON_forced_s0 not available")


def test_v6_has_supervisors_and_derived_precedences_and_the_optimum_of_v1(tmp_path):
    prep = prepare_instance(_instance_files(FOLDER), variants=("V1", "V3", "V4", "V6"))
    v3, v4, v6 = prep.variants["V3"], prep.variants["V4"], prep.variants["V6"]
    assert v6.status == "READY" and v6.system is v3.system and v6.derived == v4.derived and v6.derived
    assert v6.conjunctions is None
    cfg = _config(strengthen=True, work_limit=1500.0, presolve=-1)
    runs = {v: run_variant(prep, v, 0, cfg, tmp_path) for v in ("V1", "V3", "V4", "V6")}
    assert {r["status"] for r in runs.values()} == {"OPTIMAL"}
    assert len({r["solution"]["makespan"] for r in runs.values()}) == 1
    s6, s3, s4 = (runs[v]["solution"]["stats"] for v in ("V6", "V3", "V4"))
    assert s6["num_derived_constrs"] == s4["num_derived_constrs"] > 0
    assert s6["num_constrs"] == s3["num_constrs"] + s4["num_derived_constrs"]      # V3 model + the DER_ rows of V4
    assert runs["V6"]["validation"]["ok"] and runs["V6"]["wmod_sha256"] == prep.input_sha256["comp_wmod"]
    assert runs["V6"]["guards_sha256"] is None


def test_v6_is_excluded_with_v3():
    assert excluded_reason({"V2": None, "V3": "supervisors: timeout"}, "V6").startswith("V6 uses the supervisors of V3")
    assert excluded_reason({"V2": "x", "V3": None}, "V6") is None
