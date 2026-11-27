"""automationSupremica.py: .wmod with and without a constraint file, command line, Appendix A (structure)."""

import shutil
import sys
from pathlib import Path

import pytest

from conftest import DATA, FRAMEWORK, MERTENS_1_JSON

import automationSupremica as gen  # noqa: E402

sys.path.insert(0, str(FRAMEWORK.parent / "pythonCode"))
from sct_milp.io_instance import discover_instances, load_task_data, check_plants  # noqa: E402
from sct_milp.io_wmod import parse_wmod  # noqa: E402

MERTENS_1_CONSTRAINTS = DATA / "MERTENS_1.constraints"


def _run(tmp_path, *args):
    return gen.main(["--json", str(MERTENS_1_JSON), "--out-dir", str(tmp_path), *args])


def test_generated_folder_layout_and_module(tmp_path):
    assert _run(tmp_path, "--constraints", str(MERTENS_1_CONSTRAINTS)) == 0
    folder = tmp_path / "MERTENS_1"
    assert sorted(p.name for p in folder.iterdir()) == [
        "MERTENS_1.constraints", "MERTENS_1.json", "MERTENS_1.wmod", "MERTENS_1_generation_report.txt"]
    [inst] = discover_instances(tmp_path)
    assert inst.error is None and inst.wmod == folder / "MERTENS_1.wmod"

    automata = parse_wmod(str(inst.wmod))
    assert list(automata)[-2:] == ["zone", "tool"]
    assert all(a.kind == "SPEC" for n, a in automata.items() if n in ("zone", "tool"))
    assert not any(a.multi_label for a in automata.values())
    check_plants(load_task_data(inst.json), automata)      # the cyclic task 8 has its plant
    assert automata["T8"].edges and automata["T8"].marked == {"S0", "S1"}
    report = (folder / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "2 ACCEPTED" in report and "check 4.4  : PASSED" in report


def test_rejected_file_writes_no_wmod(tmp_path):
    assert _run(tmp_path) == 0                                   # a first, valid .wmod
    bad = tmp_path / "bad.constraints"
    bad.write_text("RULE r1: start_3 if not done(4)\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(bad)) == 1
    folder = tmp_path / "MERTENS_1"
    assert not (folder / "MERTENS_1.wmod").exists()               # the old one is removed, too
    report = (folder / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "REJECTED, no .wmod written" in report and "check 4.2.2 failed" in report


def test_syntax_error_writes_no_wmod(tmp_path):
    bad = tmp_path / "bad.constraints"
    bad.write_text("RULE zone: start_7 if not started(2)\nCASCADE c1: x\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(bad)) == 1
    assert not (tmp_path / "MERTENS_1" / "MERTENS_1.wmod").exists()
    report = (tmp_path / "MERTENS_1" / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "line 2: CASCADE not supported in version 1" in report


def test_robustness_mode(tmp_path):
    bad = tmp_path / "bad.constraints"
    bad.write_text("RULE r1: start_3 if not done(4)\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(bad), "--robustness") == 0
    automata = parse_wmod(str(tmp_path / "MERTENS_1" / "MERTENS_1.wmod"))
    assert "r1" in set(automata)
    report = (tmp_path / "MERTENS_1" / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "1 ROBUSTNESS" in report and "mode          : robustness" in report
    # unreachable hold: ROBUSTNESS by the static checks, but check 4.4 fails -> rejected, the old .wmod is removed
    bad.write_text("RULE r1: start_3 if not done(4)\nRESOURCE r7: holds { 5 -> 3 }\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(bad), "--robustness") == 1
    assert not (tmp_path / "MERTENS_1" / "MERTENS_1.wmod").exists()
    report = (tmp_path / "MERTENS_1" / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "REJECTED, no .wmod written" in report and "check 4.4 failed on a ROBUSTNESS constraint" in report


def test_pure_framework_mode(tmp_path):
    bad = tmp_path / "bad.constraints"
    bad.write_text("RULE r1: start_3 if not done(4)\nRESOURCE r7: holds { 5 -> 3 }\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(bad)) == 1                  # MILP rules: rejected
    assert _run(tmp_path, "--constraints", str(bad), "--pure") == 0        # pure framework: generated
    assert {"r1", "r7"} <= set(parse_wmod(str(tmp_path / "MERTENS_1" / "MERTENS_1.wmod")))
    report = (tmp_path / "MERTENS_1" / "MERTENS_1_generation_report.txt").read_text(encoding="utf-8")
    assert "2 ACCEPTED" in report and "pure framework (no MILP rules)" in report
    assert "check 4.4  : FAILED" in report                                 # reported, not fatal
    with pytest.raises(SystemExit):
        _run(tmp_path, "--constraints", str(bad), "--pure", "--robustness")


def test_run_pure_framework_does_not_require_S_A_equal_S_B(tmp_path):
    root = _dataset(tmp_path)
    (root / "A" / "MERTENS_1.constraints").write_text("RESOURCE r7: holds { 5 -> 3 }\n", encoding="utf-8")
    ok, text = rf.run(_cfg(tmp_path, root, instances=None, out_dir=tmp_path / "milp"))
    assert not ok and "MERTENS_1  REJECTED" in text
    ok, text = rf.run(_cfg(tmp_path, root, instances=None, out_dir=tmp_path / "pure", pure=True))
    assert ok, text
    assert "mode           : pure framework (no MILP rules)" in text
    assert "S_A = S_B not checked (pure framework)" in text and "[PASS] S_A = S_B" not in text


def test_blocked_events_are_declared_in_the_graph(tmp_path):
    rules = tmp_path / "r.constraints"
    rules.write_text("RULE never: start_3 if false\n", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(rules)) == 0
    aut = parse_wmod(str(tmp_path / "MERTENS_1" / "MERTENS_1.wmod"))["never"]
    assert aut.edges == () and aut.alphabet == {"start_3"}


def test_hand_written_wmod_is_not_overwritten(tmp_path):
    folder = tmp_path / "MERTENS_1"
    folder.mkdir()
    hand = folder / "MERTENS_1.wmod"
    hand.write_text("hand-written", encoding="utf-8")
    assert _run(tmp_path, "--constraints", str(MERTENS_1_CONSTRAINTS)) == 2
    assert hand.read_text(encoding="utf-8") == "hand-written"


def test_without_constraints_same_components_as_with(tmp_path):
    """The constraint file only adds components: plants and precedences are the same."""
    assert _run(tmp_path / "a") == 0
    assert _run(tmp_path / "b", "--constraints", str(MERTENS_1_CONSTRAINTS)) == 0
    a = parse_wmod(str(tmp_path / "a" / "MERTENS_1" / "MERTENS_1.wmod"))
    b = parse_wmod(str(tmp_path / "b" / "MERTENS_1" / "MERTENS_1.wmod"))
    assert list(b) == list(a) + ["zone", "tool"]
    assert all(a[n] == b[n] for n in a)


def test_batch_mode(tmp_path, capsys):
    src = tmp_path / "dags" / "sub"
    src.mkdir(parents=True)
    shutil.copy(MERTENS_1_JSON, src / "MERTENS_1.json")
    assert gen.main(["--base-dir", str(tmp_path / "dags"), "--wmod-dir", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "sub" / "MERTENS_1.wmod").exists()
    assert "Completed: MERTENS_1" in capsys.readouterr().out


def test_cli_rejects_constraints_in_batch_mode():
    with pytest.raises(SystemExit):
        gen.main(["--constraints", str(MERTENS_1_CONSTRAINTS)])


# --------------------------------------------------------------------------- run_framework.py

import run_framework as rf  # noqa: E402

HAND_ROOT = DATA / "hand_written"     # copies of Week7\TEST\{MERTENS_1,BOWMAN8,JAESCHKE}\NAME.{json,wmod}


def _dataset(tmp_path):
    """root/A/MERTENS_1.json + root/MERTENS_1.constraints next to it; a results JSON that is not an instance."""
    root = tmp_path / "root"
    (root / "A").mkdir(parents=True)
    shutil.copy(MERTENS_1_JSON, root / "A" / "MERTENS_1.json")
    (root / "A" / "run_0.json").write_text('{"status": "OPTIMAL"}', encoding="utf-8")
    return root


def test_instances_by_name_path_and_folder(tmp_path):
    root = _dataset(tmp_path)
    cfg = rf.Config(instances_root=root, instances=None, out_dir=tmp_path / "out")
    expected = [root / "A" / "MERTENS_1.json"]
    assert rf.find_instances(cfg) == expected                          # None: every instance JSON
    cfg.instances = ["MERTENS_1"]                                       # by name
    assert rf.find_instances(cfg) == expected
    cfg.instances = [str(root / "A" / "MERTENS_1.json")]               # by path
    assert rf.find_instances(cfg) == expected
    folder = tmp_path / "MERTENS_1"                                     # by folder NAME/NAME.json
    folder.mkdir()
    shutil.copy(MERTENS_1_JSON, folder / "MERTENS_1.json")
    cfg.instances = [str(folder)]
    assert rf.find_instances(cfg) == [folder / "MERTENS_1.json"]
    cfg.instances = [str(root / "A")]
    with pytest.raises(ValueError, match="has no A.json"):
        rf.find_instances(cfg)
    cfg.instances = ["NOPE"]
    with pytest.raises(ValueError, match="no NOPE.json"):
        rf.find_instances(cfg)


def test_constraint_lookup_order(tmp_path):
    root = _dataset(tmp_path)
    json_path = root / "A" / "MERTENS_1.json"
    cfg = rf.Config(instances_root=root, instances=None, out_dir=tmp_path / "out")
    assert rf.find_constraints("MERTENS_1", json_path, cfg) is None
    beside = root / "A" / "MERTENS_1.constraints"
    beside.write_text("RULE a: start_7 if true\n", encoding="utf-8")
    assert rf.find_constraints("MERTENS_1", json_path, cfg) == beside
    cfg.constraint_dirs = [str(DATA)]
    assert rf.find_constraints("MERTENS_1", json_path, cfg) == DATA / "MERTENS_1.constraints"
    explicit = tmp_path / "mine.constraints"
    explicit.write_text("RULE b: start_7 if true\n", encoding="utf-8")
    cfg.constraint_files = {"MERTENS_1": str(explicit)}
    assert rf.find_constraints("MERTENS_1", json_path, cfg) == explicit


def _cfg(tmp_path, root, **kw):
    kw.setdefault("summary_file", tmp_path / "summary.txt")
    return rf.Config(instances_root=root, **kw)


def test_run_generates_and_verifies(tmp_path):
    root = _dataset(tmp_path)
    cfg = _cfg(tmp_path, root, instances=["MERTENS_1"], out_dir=tmp_path / "out",
               constraint_dirs=[str(DATA)], expected={"MERTENS_1": (131, 53)})
    ok, text = rf.run(cfg)
    assert ok, text
    assert "MERTENS_1  GENERATED" in text and "[FAIL]" not in text
    assert (tmp_path / "summary.txt").read_text(encoding="utf-8") == text
    assert (tmp_path / "out" / "MERTENS_1" / "MERTENS_1.wmod").exists()


def test_run_writes_in_the_instance_folder(tmp_path):
    root = _dataset(tmp_path)
    folder = root / "A"
    cfg = _cfg(tmp_path, root, instances=["MERTENS_1"], constraint_dirs=[str(DATA)])
    ok, text = rf.run(cfg)
    assert ok, text
    # only the .wmod and the report are added; the constraint file is not copied
    assert sorted(p.name for p in folder.iterdir()) == [
        "MERTENS_1.json", "MERTENS_1.wmod", "MERTENS_1_generation_report.txt", "run_0.json"]
    assert {"zone", "tool"} <= set(parse_wmod(str(folder / "MERTENS_1.wmod")))
    assert rf.run(cfg)[0]                                        # a second run replaces its own .wmod


def test_existing_wmod_not_generated_is_backed_up_or_refused(tmp_path):
    root = _dataset(tmp_path)
    old = root / "A" / "MERTENS_1.wmod"
    old.write_text("old script", encoding="utf-8")
    ok, text = rf.run(_cfg(tmp_path, root, instances=None, verify=False))
    assert not ok and "MERTENS_1  REFUSED" in text
    assert old.read_text(encoding="utf-8") == "old script"
    ok, text = rf.run(_cfg(tmp_path, root, instances=None, verify=False, backup_existing=True))
    assert ok and "kept as MERTENS_1.wmod.orig" in text
    assert (root / "A" / "MERTENS_1.wmod.orig").read_text(encoding="utf-8") == "old script"
    assert "T8" in parse_wmod(str(old))


def test_run_reports_rejected_constraints(tmp_path):
    root = _dataset(tmp_path)
    (root / "A" / "MERTENS_1.constraints").write_text("RULE r1: start_3 if not done(4)\n", encoding="utf-8")
    ok, text = rf.run(_cfg(tmp_path, root, instances=None, out_dir=tmp_path / "out"))
    assert not ok
    assert "MERTENS_1  REJECTED" in text and "check 4.2.2 failed" in text
    assert not (tmp_path / "out" / "MERTENS_1" / "MERTENS_1.wmod").exists()


def test_parameters_are_valid():
    """The PARAMETERS of run_framework.py select existing instances (nothing is generated here)."""
    cfg = rf.config_from_parameters()
    instances = rf.find_instances(cfg)
    assert [p.stem for p in instances] == list(rf.INSTANCES)
    for p in instances:
        assert rf.find_constraints(p.stem, p, cfg) is not None, f"no constraint file for {p.stem}"


@pytest.mark.skipif(not HAND_ROOT.is_dir(), reason="hand-written models (tests/data/hand_written) not available")
def test_appendix_A_against_hand_written_models(tmp_path):
    cfg = _cfg(tmp_path, HAND_ROOT, instances=["MERTENS_1", "BOWMAN8", "JAESCHKE"], out_dir=tmp_path / "out",
               constraint_dirs=[str(DATA)], reference_root=HAND_ROOT,
               expected={"MERTENS_1": (131, 53), "BOWMAN8": (61, 53), "JAESCHKE": (68, 50)})
    ok, text = rf.run(cfg)
    assert ok, text
    # counts of the BDD synthesis; the explicit language comparison is in legacy/tests/test_verification_language.py
    assert text.count("supervisor states = reference") == 3 and text.count("uncontrolled states = reference") == 3
    assert "[FAIL]" not in text
