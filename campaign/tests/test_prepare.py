"""campaign.prepare with the real CLI tools (Windows + Supremica of config/campaign.cfg); skipped elsewhere."""

import sys

import pytest

from campaign import paths
from campaign.generate import make_candidate
from campaign.prepare import prepare_candidate
from sct_milp.io_instance import _instance_files


def _supremica_available() -> bool:
    if not paths.CONFIG.is_file():
        return False
    cfg = dict(line.split("=", 1) for line in paths.CONFIG.read_text(encoding="utf-8").splitlines()
               if "=" in line and not line.startswith("#"))
    from pathlib import Path
    return (Path(cfg.get("SUPREMICA_HOME", "")) / "Supremica.jar").is_file()


pytestmark = pytest.mark.skipif(not _supremica_available(), reason="Windows with Supremica (config/campaign.cfg) needed")


def test_prepare_forced_candidate(tmp_path):
    rec = make_candidate("JACKSON", "forced", 0, tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    prep = prepare_candidate(folder)
    assert prep["supervisors"]["ok"] and prep["guards"]["ok"], prep
    assert prep["guards"]["closed_loop"] == rec["states"]["S_A"] == prep["supervisors"]["closed_loop"]
    assert prep["excluded"] == {"V2": None, "V3": None} and prep["layout_error"] is None
    # the guards are those of the one synthesis of the generator (canonical invocation), not generated again
    assert prep["guards"]["sha256"] == rec["guards"]["sha256"] and prep["guards"]["generation"] is None
    assert "generator" in prep["guards"]["source"]
    assert (folder / f"{rec['name']}.xls").read_bytes() == (folder / rec["guards"]["file"]).read_bytes()
    files = _instance_files(folder)
    assert files.guards is not None and files.comp_wmod is not None and files.synth_log is not None
    assert prepare_candidate(folder) == prep                                 # done: skipped


def test_prepare_without_generator_guards_runs_the_canonical_synthesis(tmp_path):
    rec = make_candidate("JACKSON", "forced", 1, tmp_path)
    folder = tmp_path / "forced" / rec["name"]
    (folder / "pipeline" / f"{rec['name']}_derived.json").unlink()        # e.g. a candidate generated before
    prep = prepare_candidate(folder)
    assert prep["guards"]["ok"] and prep["guards"]["sha256"] == rec["guards"]["sha256"]
    assert prep["guards"]["generation"] is not None
    assert (folder / "pipeline" / f"{rec['name']}_derived.json").is_file()


def test_rejected_candidate_is_not_prepared(tmp_path):
    rec = make_candidate("JACKSON", "choice", 0, tmp_path)
    assert prepare_candidate(tmp_path / "choice" / rec["name"]) is None
