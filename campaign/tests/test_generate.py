"""campaign.generate: candidate folder, acceptance checks 1-4, one BDD synthesis, resume, pilot loop; campaign.summary."""

import json

from conftest import base_data

from campaign.generate import evaluate, make_candidate, run_pilot
from campaign.patterns import Candidate, PatternUse
from campaign.records import PENDING_MILP, iter_candidate_folders, read_candidate, read_csv
from campaign.summary import write_summary
from sct_milp.io_instance import _instance_files, load_task_data


def _manual(texts: list[str], name_seed: int = 99) -> Candidate:
    uses = [PatternUse("P1", t.split()[1].rstrip(":"), (), t, 0.0, False, 0) for t in texts]
    return Candidate("JACKSON", "forced", name_seed, uses, base_data("JACKSON"), 25.0)


def test_accepted_candidate_layout_and_record(tmp_path):
    rec = make_candidate("JACKSON", "forced", 0, tmp_path)
    folder = tmp_path / "forced" / "JACKSON_forced_s0"
    assert rec["status"] == PENDING_MILP and read_candidate(folder) == rec
    assert [rec["checks"][k]["result"] for k in "12346"] == ["passed"] * 4 + ["pending_milp"]
    assert "5" not in rec["checks"] and "S_B" not in rec["states"]
    assert rec["critical_path"] == 25 and rec["derived_critical_path"] >= 25
    s = rec["states"]
    assert s["uncontrolled"] > s["S_A"] > 0
    # only the synthesis NONBLOCKING_CONTROLLABLE: canonical invocation of the guards + JVM of the guard check with V4
    bdd = folder / "pipeline" / "bdd"
    assert set(rec["bdd"]) == {"algorithm", "invocation", "S_A", "guard_check_and_v4"}
    assert rec["bdd"]["S_A"]["synthesis_type"] == "NONBLOCKING_CONTROLLABLE"
    assert sorted(p.name for p in bdd.glob("*_bdd.json")) == ["JACKSON_forced_s0_cli_bdd.json",
                                                             "JACKSON_forced_s0_guard_check_bdd.json"]
    assert not list(bdd.glob("*_SB*"))
    check = json.loads((folder / rec["guards"]["check_file"]).read_text(encoding="utf-8"))
    assert check["synthesis_type"] == "NONBLOCKING_CONTROLLABLE" and check["derive"] is not None
    assert rec["guards"]["bdd_check"]["ok"] and check["closed_loop_states"] == s["S_A"]
    from sct_milp.supremica_bdd import sha256
    assert sha256(folder / rec["guards"]["file"]) == rec["guards"]["sha256"]
    files = _instance_files(folder)                 # an sct_milp instance folder
    assert files.error is None and files.guards is None and files.comp_wmod is None
    load_task_data(files.json)
    for suffix in (".constraints", "_generation_report.txt", "_candidate_report.txt", "_derived_auto.txt"):
        assert (folder / f"JACKSON_forced_s0{suffix}").is_file()
    derived = json.loads((folder / "pipeline" / "JACKSON_forced_s0_derived.json").read_text(encoding="utf-8"))
    assert derived["derived_critical_path"] == rec["derived_critical_path"]
    assert derived["source"].endswith("(bdd_check_guards.js)") and "NONBLOCKING_CONTROLLABLE" in derived["source"]


def test_choice_is_rejected_at_check_4(tmp_path):
    rec = make_candidate("JACKSON", "choice", 0, tmp_path)
    assert rec["status"] == "rejected_check4" and rec["checks"]["6"]["result"] == "not_run"
    assert rec["states"]["uncontrolled"] == rec["states"]["S_A"]


def test_check_1_rejects_a_non_admissible_constraint(tmp_path):
    rec = evaluate(_manual(["RULE bad: start_3 if not done(4)"]), tmp_path / "c")
    assert rec["status"] == "rejected_check1" and "rejected" in rec["checks"]["1"]["detail"]
    assert not (tmp_path / "c" / "JACKSON_forced_s99.wmod").exists()


def test_check_2_size_limit(tmp_path):
    rec = make_candidate("JACKSON", "forced", 0, tmp_path, max_states=50)
    assert rec["status"] == "rejected_check2" and "50" in rec["checks"]["2"]["detail"]


def test_check_3_empty_supervisor(tmp_path):
    rec = evaluate(_manual(["RULE a: start_5 if not started(2)", "RULE b: start_2 if not started(5)"]), tmp_path / "c")
    assert rec["status"] == "rejected_check3" and rec["states"]["S_A"] == 0


def test_resume_reuses_finished_and_redoes_interrupted(tmp_path):
    rec = make_candidate("JACKSON", "mixed", 1, tmp_path)
    folder = tmp_path / "mixed" / "JACKSON_mixed_s1"
    stamp = (folder / "pipeline" / "candidate.json").stat().st_mtime_ns
    assert make_candidate("JACKSON", "mixed", 1, tmp_path) == rec
    assert (folder / "pipeline" / "candidate.json").stat().st_mtime_ns == stamp
    (folder / "pipeline" / "candidate.json").unlink()          # interrupted before the record
    (folder / "leftover.tmp").write_text("x")
    again = make_candidate("JACKSON", "mixed", 1, tmp_path)
    assert {k: v for k, v in again.items() if k not in ("timing_s", "bdd")} == \
           {k: v for k, v in rec.items() if k not in ("timing_s", "bdd")}
    counts = ("uncontrolled_reachable_states", "closed_loop_states", "supervisor_and_reachable_states")
    assert all(again["bdd"]["S_A"][c] == rec["bdd"]["S_A"][c] for c in counts)   # times differ
    assert not (folder / "leftover.tmp").exists()


def test_pilot_stops_at_quota_and_summary(tmp_path):
    lines = []
    records = run_pilot(tmp_path, ["JACKSON"], {"forced": 2, "choice": 1}, max_candidates=6, echo=lines.append)
    forced_ok = [r for r in records if r["family"] == "forced" and r["status"] == PENDING_MILP]
    assert len(forced_ok) == 2
    assert len(records) == 6                       # choice never passes check 4: the limit stops the loop
    assert len(list(iter_candidate_folders(tmp_path))) == 6
    write_summary(tmp_path, echo=lines.append)
    rows = read_csv(tmp_path / "candidates.csv")
    assert len(rows) == 6 and {r["family"] for r in rows} == {"forced", "choice"}
    again = run_pilot(tmp_path, ["JACKSON"], {"forced": 2, "choice": 1}, max_candidates=6, echo=lines.append)
    assert [r["name"] for r in again] == [r["name"] for r in records]
