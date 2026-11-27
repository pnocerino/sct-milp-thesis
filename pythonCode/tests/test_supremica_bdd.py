"""BDD synthesis of Supremica (sct_milp.supremica_bdd): counts, guard check, V4 SD / SS on the BDDs of S_A (JVM of the
guard check), V4 read by the batch.

Needs Supremica and the Java 8 JRE of config/campaign.cfg (jjs): skipped when they are not available.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from sct_milp import supremica_bdd as sb
from sct_milp.batch import load_batch_config, prepare_instance, run_instance
from sct_milp.derive import format_inequalities
from sct_milp.io_instance import TaskData, discover_instances, load_task_data
from sct_milp.io_wmod import parse_wmod
from sct_milp.preprocessing import build_system

DATASET = Path(__file__).parent / "dataset"


def _available() -> bool:
    try:
        cfg = sb.config()
        return Path(cfg["JJS"]).is_file() and (Path(cfg["SUPREMICA_HOME"]) / "Supremica.jar").is_file()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="Supremica / jjs of config/campaign.cfg not available")


# --------------------------------------------------------------------------- small modules written as .wmod

def _write_wmod(path: Path, automata: list[tuple[str, str, list[tuple[str, str, str]], set[str]]]) -> None:
    """automata: (name, PLANT|SPEC, edges (src, event, dst), marked states); initial state S0; done_* uncontrollable."""
    events = sorted({e for _, _, edges, _ in automata for _, e, _ in edges})
    out = ['<?xml version="1.0" encoding="windows-1252"?>',
           f'<Module xmlns="http://waters.sourceforge.net/xsd/module" xmlns:B="http://waters.sourceforge.net/xsd/base" '
           f'Name="{path.stem}">', "<EventDeclList>", '<EventDecl Kind="PROPOSITION" Name=":accepting"/>']
    out += [f'<EventDecl Kind="{"UNCONTROLLABLE" if e.startswith("done_") else "CONTROLLABLE"}" Name="{e}"/>'
            for e in events]
    out += ["</EventDeclList>", "<ComponentList>"]
    for name, kind, edges, marked in automata:
        states = ["S0"] + sorted({q for s, _, d in edges for q in (s, d)} - {"S0"})
        out += [f'<SimpleComponent Kind="{kind}" Name="{name}">', "<Graph>", "<NodeList>"]
        for q in states:
            attrs = ' Initial="true"' if q == "S0" else ""
            body = '<EventList><SimpleIdentifier Name=":accepting"/></EventList>' if q in marked else ""
            out.append(f'<SimpleNode{attrs} Name="{q}">{body}</SimpleNode>')
        out += ["</NodeList>", "<EdgeList>"]
        out += [f'<Edge Source="{s}" Target="{d}"><LabelBlock><SimpleIdentifier Name="{e}"/></LabelBlock></Edge>'
                for s, e, d in edges]
        out += ["</EdgeList>", "</Graph>", "</SimpleComponent>"]
    out += ["</ComponentList>", "</Module>"]
    path.write_text("\n".join(out), encoding="windows-1252")


def _plant(j):
    return (f"T{j}", "PLANT", [("S0", f"start_{j}", "S1"), ("S1", f"done_{j}", "S2")], {"S2"})


def _prec(i, j):
    return (f"prec_T{i}_T{j}", "SPEC", [("S0", f"done_{i}", "S1"), ("S1", f"start_{j}", "S2")], {"S0", "S1", "S2"})


def _v4(tmp_path, specs, durations, preds=None, algorithm="MONOLITHICBDD"):
    """V4 as in the pipeline: canonical guards, then the JVM of the guard check with the V4 tasks (S_A)."""
    wmod = tmp_path / "X.wmod"
    _write_wmod(wmod, [_plant(j) for j in durations] + specs)
    automata = parse_wmod(str(wmod))
    td = TaskData(durations={j: float(d) for j, d in durations.items()}, predecessors=preds or {},
                  task_type={j: "single" for j in durations})
    system = build_system(automata, td.durations)
    g = sb.generate_guards(wmod, tmp_path / "out")
    r = sb.check_guards(wmod, Path(g["xls"]), tmp_path / "out" / "X_guard_check_bdd.json", algorithm,
                        tasks=sb.v4_tasks(automata, system, td))
    assert r["guard_check"]["ok"]
    return sb.derivation(r, automata, system), r


@pytest.mark.parametrize("algorithm", sb.ALGORITHMS)
def test_done_inequality_from_a_specification(tmp_path, algorithm):
    order = ("order", "SPEC", [("S0", "done_1", "S1"), ("S1", "start_2", "S1")], {"S0", "S1"})
    d, r = _v4(tmp_path, [order], {"1": 3, "2": 4}, algorithm=algorithm)
    assert d.inequalities == [("2", "done", "1")]
    assert d.e_sizes == {"1": 1, "2": 1}
    assert d.critical_path == 4 and d.derived_critical_path == 7
    assert r["algorithm"] == algorithm and r["synthesis_type"] == sb.S_A
    assert d.synthesis_type == sb.S_A and d.supervisor_states == r["closed_loop_states"]
    assert d.script == "bdd_check_guards.js"


def test_V4_of_the_check_equals_V4_of_export_guards_and_leaves_the_guards(tmp_path):
    # the check JVM does not change the canonical guard file; its V4 pairs = those of export_guards.js --derive on S_A
    zone = ("zone", "SPEC", [("S0", "start_2", "S0"), ("S0", "start_1", "S1")], {"S0", "S1"})
    order = ("order", "SPEC", [("S0", "done_1", "S1"), ("S1", "start_3", "S1")], {"S0", "S1"})
    wmod = tmp_path / "Z.wmod"
    _write_wmod(wmod, [_plant("1"), _plant("2"), _plant("3"), zone, order])
    automata = parse_wmod(str(wmod))
    td = TaskData(durations={"1": 1.0, "2": 2.0, "3": 3.0}, predecessors={},
                  task_type={"1": "single", "2": "single", "3": "single"})
    tasks = sb.v4_tasks(automata, build_system(automata, td.durations), td)
    g = sb.generate_guards(wmod, tmp_path / "a")
    assert g["args"] == sb.CANONICAL_ARGS_TEXT and g["rows"] >= 1
    c = sb.check_guards(wmod, Path(g["xls"]), tmp_path / "a" / "check.json", tasks=tasks)
    assert c["guard_check"]["ok"] and sb.sha256(g["xls"]) == g["sha256"]
    e = sb.synthesis(wmod, tmp_path / "b", sb.S_A, guards=False, tasks=tasks)
    assert c["derive"] == e["derive"] and c["closed_loop_states"] == e["closed_loop_states"]
    assert sb.generate_guards(wmod, tmp_path / "c")["sha256"] == g["sha256"]          # repeatable


def test_start_inequality_when_b_may_still_be_running(tmp_path):
    order = ("order", "SPEC", [("S0", "start_1", "S1"), ("S1", "start_2", "S1")], {"S0", "S1"})
    d, _ = _v4(tmp_path, [order], {"1": 3, "2": 4})
    assert d.inequalities == [("2", "start", "1")]
    assert d.derived_critical_path == 4
    assert format_inequalities(d.inequalities) == ["start 2 >= start 1"]


def test_pairs_implied_by_the_precedence_graph_are_discarded(tmp_path):
    d, _ = _v4(tmp_path, [_prec("1", "2"), _prec("2", "3")], {"1": 1, "2": 2, "3": 3}, {"2": ["1"], "3": ["2"]})
    assert d.inequalities == []
    assert d.discarded_ancestor == 3
    assert d.derived_critical_path == d.critical_path == 6


def test_no_inequality_when_the_order_is_free(tmp_path):
    d, r = _v4(tmp_path, [], {"1": 1, "2": 2})
    assert d.inequalities == [] and r["closed_loop_states"] == 9


def test_blocking_counts_S_A_and_S_B(tmp_path):
    # S_B (--synth-type NONBLOCKING) is a manual tool only, not used by the pipeline.
    # "zone": start_2 only while task 1 has not started. Uncontrolled: zone S0 (T1 = S0, T2 any) 3 states, zone S1
    # (T1 in S1, S2, T2 any) 6 states = 9; the 2 states with zone S1 and T2 = S0 are blocking: S_A = S_B = 7.
    zone = ("zone", "SPEC", [("S0", "start_2", "S0"), ("S0", "start_1", "S1")], {"S0", "S1"})
    wmod = tmp_path / "Z.wmod"
    _write_wmod(wmod, [_plant("1"), _plant("2"), zone])
    for alg in sb.ALGORITHMS:
        a = sb.synthesis(wmod, tmp_path / alg, sb.S_A, alg)
        b = sb.synthesis(wmod, tmp_path / alg, sb.S_B, alg)
        assert a["uncontrolled_reachable_states"] == 9 and a["closed_loop_blocking_states"] == 0
        assert a["closed_loop_states"] == b["closed_loop_states"] == 7
        assert a["guard_check"]["ok"] and a["guard_rows"] >= 1


# --------------------------------------------------------------------------- MERTENS (tests/dataset)

@pytest.fixture(scope="module")
def mertens_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("bdd") / "MERTENS"
    shutil.copytree(DATASET / "MERTENS", d)
    automata = parse_wmod(str(d / "MERTENS.wmod"))
    td = load_task_data(d / "MERTENS.json")
    system = build_system(automata, td.durations)
    g = sb.generate_guards(d / "MERTENS.wmod", d / "pipeline" / "bdd")
    r = sb.check_guards(d / "MERTENS.wmod", Path(g["xls"]), d / "pipeline" / "bdd" / "MERTENS_guard_check_bdd.json",
                        tasks=sb.v4_tasks(automata, system, td))
    sb.write_derived(d, "MERTENS", sb.derivation(r, automata, system))
    return d


@pytest.mark.parametrize("algorithm", sb.ALGORITHMS)
def test_mertens_counts_and_guard_check(mertens_dir, tmp_path, algorithm):
    a = sb.synthesis(mertens_dir / "MERTENS.wmod", tmp_path, sb.S_A, algorithm)
    assert a["uncontrolled_reachable_states"] == 131 and a["closed_loop_states"] == 53
    assert a["supervisor_and_reachable_states"] == 53 and a["closed_loop_blocking_states"] == 0
    assert a["guard_check"]["ok"] and (tmp_path / "MERTENS_cli.xls").is_file()
    assert "Algorithm: " + algorithm in (tmp_path / "MERTENS_cli_synthesis_log.txt").read_text(encoding="utf-8")


def test_mertens_derived_file_and_V4_in_the_batch(mertens_dir, tmp_path):
    data = json.loads((mertens_dir / "pipeline" / "MERTENS_derived.json").read_text(encoding="utf-8"))
    assert data["supervisor_states"] == 53 and data["derived_critical_path"] >= data["critical_path"]
    assert "NONBLOCKING_CONTROLLABLE" in data["source"]
    files = {f.name: f for f in discover_instances(mertens_dir.parent)}["MERTENS"]
    prep = prepare_instance(files, variants=("V1", "V4"))
    v4 = prep.variants["V4"]
    assert v4.status == "READY" and [list(x) for x in v4.derived] == data["inequalities"]
    cfg = load_batch_config(None)
    cfg.strengthen = True
    records = run_instance(prep, ("V1", "V4"), (0,), cfg, tmp_path, echo=lambda s: None)
    by = {r["variant"]: r for r in records}
    assert by["V1"]["status"] == by["V4"]["status"] == "OPTIMAL"
    assert by["V4"]["solution"]["makespan"] == by["V1"]["solution"]["makespan"]
    stats = by["V4"]["solution"]["stats"]
    assert stats["num_derived_constrs"] == len(v4.derived)
    assert stats["lp_bound"] >= stats["derived_critical_path"] - 1e-6


def test_V4_without_derived_file_is_an_error(tmp_path):
    d = tmp_path / "MERTENS"
    shutil.copytree(DATASET / "MERTENS", d)
    files = {f.name: f for f in discover_instances(tmp_path)}["MERTENS"]
    v4 = prepare_instance(files, variants=("V1", "V4")).variants["V4"]
    assert v4.status == "ERROR" and "MERTENS_derived.json" in v4.error_message


# --------------------------------------------------------------------------- exact counts, --no-uncontrolled-reach (18/11/2026)

def test_exact_count_beyond_the_double_of_javabdd(tmp_path):
    # BDD.satCount(varset) of JavaBDD counts in a double over all the variables of the factory: with 1300 it overflows
    # (the module with 89 tasks, 1250 variables, gave 1 state). bdd_exact.js counts with BigInteger.
    script = tmp_path / "probe.js"
    script.write_text(
        'var BDDFactory = Java.type("net.sf.javabdd.BDDFactory");\n'
        'load(arguments[0] + "/bdd_lib.js"); load(arguments[0] + "/bdd_exact.js");\n'
        'var F = BDDFactory.init("java", 100000, 10000); F.setVarNum(1300);\n'
        'var vars = Java.to(Array.apply(null, Array(300)).map(function (_, i) { return i; }), "int[]");\n'
        'var B = F.ithVar(0).and(F.ithVar(1)).or(F.ithVar(5).and(F.ithVar(7).not()));\n'
        'print("exact " + BddLib.exactCount(F, B, vars) + " javabdd " + B.satCount(F.makeSet(vars)));\n'
        'print("one " + BddLib.exactCount(F, F.one(), vars) + " zero " + BddLib.exactCount(F, F.zero(), vars));\n',
        encoding="utf-8")
    run = sb.run_jjs(str(script), [str(sb.TOOLS)], timeout=300)
    assert run["exit_code"] == 0, run["output"]
    lines = run["output"].splitlines()
    exact = next(l for l in lines if l.startswith("exact ")).split()
    assert int(exact[1]) == 2 ** 299 - 2 ** 296 and float(exact[3]) == 1.0           # javabdd: 1, wrong
    assert f"one {2 ** 300} zero 0" in lines


def test_exact_counts_are_int_in_python():
    res = {"closed_loop_states": "123456789012345678901234567890", "uncontrolled_reachable_states": None,
           "guard_check": {"closed_loop": "5", "S_A": 5.0, "xor": "0", "blocking": "0", "ok": True},
           "derive": {"pairs": [], "e_sizes": {"1": "0", "2": "7"}}}
    sb.exact_counts(res)
    assert res["closed_loop_states"] == 123456789012345678901234567890 and res["uncontrolled_reachable_states"] is None
    assert res["guard_check"]["S_A"] == 5 and isinstance(res["guard_check"]["xor"], int)
    assert res["derive"]["e_sizes"] == {"1": 0, "2": 7}


def test_no_uncontrolled_reach_skips_the_count_and_check_4_and_big_has_the_same_counts(tmp_path):
    zone = ("zone", "SPEC", [("S0", "start_2", "S0"), ("S0", "start_1", "S1")], {"S0", "S1"})
    order = ("order", "SPEC", [("S0", "done_1", "S1"), ("S1", "start_3", "S1")], {"S0", "S1"})
    wmod = tmp_path / "Z.wmod"
    _write_wmod(wmod, [_plant("1"), _plant("2"), _plant("3"), zone, order])
    counts = ("uncontrolled_reachable_states", "supervisor_and_reachable_states", "closed_loop_states",
              "closed_loop_blocking_states")
    ref = sb.synthesis(wmod, tmp_path / "ref", sb.S_A)
    big = sb.synthesis(wmod, tmp_path / "big", sb.S_A, big=True)
    assert [big[k] for k in counts] == [ref[k] for k in counts] and ref["uncontrolled_reachable_states"] > 0
    skip = sb.synthesis(wmod, tmp_path / "skip", sb.S_A, uncontrolled_reach=False)
    assert skip["uncontrolled_reachable_states"] is None and skip["supervisor_and_reachable_states"] is None
    assert skip["check4"] == "skipped" and skip["closed_loop_states"] == ref["closed_loop_states"]
    assert "skipped" in (tmp_path / "skip" / "Z_cli_console.txt").read_text(encoding="utf-8")
    g = sb.generate_guards(wmod, tmp_path / "g")
    full = sb.check_guards(wmod, Path(g["xls"]), tmp_path / "g" / "c1.json")
    part = sb.check_guards(wmod, Path(g["xls"]), tmp_path / "g" / "c2.json", uncontrolled_reach=False)
    assert full["uncontrolled_reachable_states"] == ref["uncontrolled_reachable_states"]
    assert part["uncontrolled_reachable_states"] is None and part["check4"] == "skipped"
    assert part["guard_check"] == full["guard_check"] and part["closed_loop_states"] == full["closed_loop_states"]
    assert json.loads((tmp_path / "g" / "c1.json").read_text(encoding="utf-8"))["closed_loop_states"] == full["closed_loop_states"]
