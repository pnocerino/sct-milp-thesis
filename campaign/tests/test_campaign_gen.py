"""Campaign generator: mixed low-delay selection, check 6 thresholds, hard handling, lists, config, batches."""

import json

import pytest

from conftest import base_data

from campaign import campaign_gen
from campaign.batches import make_batches, select
from campaign.config import GeneratorConfig, read_cfg
from campaign.graph import PrecedenceGraph
from campaign.milp import classify_check6
from campaign.patterns import FORCED_PATTERNS, build_candidate, constrained_tasks, p1_candidates, p2_candidates
from campaign.records import read_csv

POLICY = {"max_delay": 0.0, "slack_quantile": 0.5}


def _run(status="OPTIMAL", obj=33.0, bound=33.0, work=1.5):
    return {"status": status, "solution": {"status": status, "makespan": obj,
                                           "stats": {"obj_bound": bound, "work_units": work, "runtime": 0.1}},
            "validation": {"ok": True, "errors": []}, "process": {"wall_s": 1.0, "peak_working_set_mb": 50.0}}


def test_thresholds_of_check6():
    assert classify_check6(_run(obj=27.0), 25, 25, 2, None)["status"] == "accepted"
    r = classify_check6(_run(obj=26.0), 25, 25, 2, None)
    assert r["status"] == "rejected_check6" and r["check6_reason"] == "min_gap" and r["gap"] == 1
    r = classify_check6(_run(obj=30.0), 25, 29, 2, 2)
    assert r["check6_reason"] == "min_choice_gap" and r["choice_gap"] == 1
    assert classify_check6(_run(obj=31.0), 25, 29, 2, 2)["status"] == "accepted"
    assert classify_check6(_run(obj=25.0), 25, 25, 2, 2)["check6_reason"] == "trivial"
    # hard: rejected only if the incumbent already fails; otherwise hard, thresholds certain only by the bound
    r = classify_check6(_run("TIME_LIMIT", obj=26.0, bound=25.0), 25, 25, 2, None)
    assert r["status"] == "rejected_check6" and r["check6_reason"] == "min_gap"
    r = classify_check6(_run("TIME_LIMIT", obj=40.0, bound=26.0), 25, 25, 2, None)
    assert r["status"] == "hard" and r["thresholds"] == "undetermined"
    r = classify_check6(_run("TIME_LIMIT", obj=40.0, bound=30.0), 25, 27, 2, 2)
    assert r["status"] == "hard" and r["thresholds"] == "satisfied (by the bound)"
    assert "thresholds" not in classify_check6(_run("TIME_LIMIT", obj=40.0, bound=30.0), 25, 27)   # pilot


@pytest.mark.parametrize("base", ["JACKSON", "MITCHELL", "ROSZIEG", "BUXEY"])
def test_mixed_forced_pattern_is_far_from_the_critical_path(base):
    data = base_data(base)
    g = PrecedenceGraph.from_json_data(data)
    for seed in range(15):
        old = build_candidate(base, data, "forced", seed)
        assert old == build_candidate(base, data, "forced", seed, POLICY)          # only mixed changes
        c = build_candidate(base, data, "mixed", seed, POLICY)
        p = c.patterns[0]
        assert p.pattern in FORCED_PATTERNS and p.selection == "low_delay"
        cands = p1_candidates(g, set()) if p.pattern == "P1" else p2_candidates(g, set())
        low = [x for x in cands if x[1] <= g.critical_path]
        if low:
            assert p.preferred and p.implied_bound <= g.critical_path
            slacks = sorted(min(g.slack(t) for t in constrained_tasks(p.pattern, x[0])) for x in low)
            assert p.min_slack >= slacks[(len(slacks) - 1) // 2]
        assert c.patterns[1].pattern == "P3"
        assert c == build_candidate(base, data, "mixed", seed, POLICY)             # deterministic


def test_pilot_mixed_selection_unchanged():
    data = base_data("JACKSON")
    c = build_candidate("JACKSON", data, "mixed", 0)
    assert c.patterns[0].selection == "long_chain"
    assert [p.text for p in c.patterns][0] == "RULE zone_7_2: start_7 if not started(2)"   # README, pilot table


def test_config_file(tmp_path):
    cfg = tmp_path / "c.cfg"
    cfg.write_text("# x\nJAVA=C:\\x\\java.exe\nGEN_MIN_GAP=3\nGEN_HARD_POLICY=exclude\nGEN_MAX_STATES=1000\n",
                   encoding="utf-8")
    assert read_cfg(cfg)["JAVA"] == "C:\\x\\java.exe"
    c = GeneratorConfig.from_cfg(cfg)
    assert c.min_gap == 3.0 and c.hard_policy == "exclude" and c.max_states == 1000 and c.min_choice_gap == 2.0
    assert c.acceptance("forced") == {"min_gap": 3.0, "min_choice_gap": None}
    assert c.acceptance("mixed")["min_choice_gap"] == 2.0
    assert GeneratorConfig.from_cfg().min_gap == 2.0                               # the real config file
    cfg.write_text("GEN_HARD_POLICY=maybe\n", encoding="utf-8")
    with pytest.raises(ValueError):
        GeneratorConfig.from_cfg(cfg)


class Fake:
    """check 6 runner: objective by (family, seed) from a table; hard = TIME_LIMIT."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, folder, variant, seed, cfg, out_dir):
        name = folder.name
        self.calls.append(name)
        kind, obj, bound = self.table.get(name, ("OPTIMAL", 40.0, 40.0))
        r = _run(kind, obj, bound)
        p = out_dir / "runs" / f"{name}_V1_seed0.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r), encoding="utf-8")
        return r


def _prep(folder):
    out = {"name": folder.name, "supervisors": {"ok": True, "detail": "x"}, "guards": {"ok": True, "detail": "y"},
           "excluded": {"V2": None, "V3": None}, "layout_error": None}
    (folder / "pipeline" / "prep.json").write_text(json.dumps(out), encoding="utf-8")
    return out


def test_generation_loop(tmp_path):
    root = tmp_path / "G"
    table = {"JACKSON_forced_s0": ("TIME_LIMIT", 40.0, 30.0), "JACKSON_forced_s1": ("TIME_LIMIT", 40.0, 30.0),
             "JACKSON_forced_s2": ("OPTIMAL", 26.0, 26.0), "JACKSON_mixed_s0": ("OPTIMAL", 26.0, 26.0)}
    fake = Fake(table)
    lines = []
    cfg = GeneratorConfig()
    campaign_gen.generate_campaign(root, ["JACKSON"], cfg, per_family=2, max_per_base=20,
                                   progress=campaign_gen.Progress(tmp_path / "p.log", lines.append),
                                   runner=fake, prepare_fn=_prep)
    t = campaign_gen.tally(root)
    f, m = t[("JACKSON", "forced")], t[("JACKSON", "mixed")]
    assert f["hard"] == 1 and f["hard_extra"] == 1 and f["accepted"] == 2 and f["rejected_check3"] == 1
    assert m["accepted"] == 2 and m["rejected_check6_min_gap"] == 1
    acc = read_csv(root / "accepted_instances.csv")
    hard = read_csv(root / "hard_instances.csv")
    assert len(acc) == 4 and [r["name"] for r in hard] == ["JACKSON_forced_s0"] and hard[0]["v1_bound"] == "30"
    cand = {r["name"]: r for r in read_csv(root / "candidates.csv")}
    assert cand["JACKSON_forced_s0"]["hard_v1_work"] == "1,5" and cand["JACKSON_forced_s0"]["check6_peak_mem_mb"] == "50"
    assert (root / "generation_done.json").is_file() and "DONE" in lines[-1]
    assert all((root / r["family"] / r["name"] / "pipeline" / "prep.json").is_file() for r in acc + hard)

    n = len(fake.calls)                                   # resume: nothing is run again
    campaign_gen.generate_campaign(root, ["JACKSON"], cfg, per_family=2, max_per_base=20,
                                   progress=campaign_gen.Progress(None, lambda *_: None), runner=fake, prepare_fn=_prep)
    assert len(fake.calls) == n
    assert any("generator FINISHED" in l for l in campaign_gen.status_lines(root))

    chosen, notes = select(root, cfg, with_hard=False)
    assert len(chosen) == 4
    chosen, notes = select(root, cfg, with_hard=True)
    assert len(chosen) == 4 and notes                    # 0.1 x 4 / 0.9 < 1: the hard one is left out
    chosen, _ = select(root, GeneratorConfig(max_hard_fraction=0.2), with_hard=True)
    assert len(chosen) == 5


def test_stop_file(tmp_path):
    root = tmp_path / "G"
    calls = []

    def runner(folder, variant, seed, cfg, out_dir):
        calls.append(folder.name)
        (root / "STOP").write_text("")
        return Fake({})(folder, variant, seed, cfg, out_dir)

    res = campaign_gen.generate_campaign(root, ["JACKSON"], GeneratorConfig(), progress=campaign_gen.Progress(None, lambda *_: None),
                                         runner=runner, prepare_fn=_prep)
    assert res["stopped"] and len(calls) == 1 and not (root / "generation_done.json").exists()


def test_batches_shape():
    est = [{"instance": f"I{k}", "seconds_8_runs": 600.0 * (k + 1)} for k in range(10)]   # 33000 s per seed
    for workers in (1, 2, 4):
        b = make_batches(est, list(range(10)), workers, 9.0)
        units = [(i, s) for x in b for p in x["parts"] for s in p["seeds"] for i in p["instances"]]
        assert sorted(units) == sorted((e["instance"], s) for s in range(10) for e in est)   # each unit once
        assert all(x["estimated_hours"] <= 10.0 + 1e-9 for x in b)
        assert all(x["estimated_hours"] >= 8.0 - 1e-9 for x in b[:-1])


def test_batch_parts_in_run_milp(tmp_path):
    from campaign.milp import Settings, instance_settings
    batch = {"parts": [{"instances": ["A", "B"], "seeds": [0, 1]}, {"instances": ["A"], "seeds": [2]}],
             "presolve": ["default"]}
    s = Settings()
    assert instance_settings(s, batch, "A", "forced").seeds == (0, 1, 2)
    assert instance_settings(s, batch, "B", "forced").seeds == (0, 1)
    assert instance_settings(s, batch, "B", "forced").presolve == (-1,)
    assert instance_settings(s, batch, "C", "forced") is None
    assert instance_settings(s, {"instances": ["A"], "seeds": [3]}, "A", "mixed").seeds == (3,)
