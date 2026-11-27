"""@package sct_milp.batch
@brief Batch runner for the three-variant comparison (SPEC_batch Â§5-Â§8).

Variants of every instance:
- V1: ``NAME.wmod`` without guards (uncontrolled system);
- V2: ``NAME.wmod`` with the BDD guards of ``NAME.xls``;
- V3: ``NAME_comp.wmod`` with the compositional supervisors (renamed ``SUP_1``, ``SUP_2``, ...);
- V4: V1 plus the time inequalities derived automatically from the supervisor of the guards
  (BDD synthesis NONBLOCKING_CONTROLLABLE, ``sct_milp.supremica_bdd``, ``pipeline/NAME_derived.json``).

Usage:
    python -m sct_milp.batch --root <dataset_dir> [--instances MERTENS BOWMAN8] [--max-tasks 11]
                             [--variants V1 V2 V3 V4] [--seeds 0 1 2] [--config cfg.json] [--out results/]
                             [--strengthen 0 1] [--presolve default 0] [--workers 4]

Without ``--out`` the outputs of every instance are written to ``<root>/NAME/results/``.
``--strengthen`` / ``--presolve`` run the grid of those configurations (see ``run_batch``).
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import hashlib
import json
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .derive import format_inequalities
from .io_guards import load_guards
from .io_instance import (InstanceFiles, TaskData, check_plants, check_precedence_arcs, check_precedences,
                          check_task_types, discover_instances, load_comp_automata, load_task_data)
from .io_wmod import parse_event_kinds, parse_wmod
from .milp_model import SolverConfig, build_model, dispose, solve
from .model_types import Automaton, ForbiddenConjunction, System
from .preprocessing import build_system, critical_path, precedence_arcs
from .supremica_bdd import read_derived
from .synthesis_log import parse_synthesis_log
from .validator import validate

VARIANTS = ("V1", "V2", "V3", "V4", "V5", "V6")  # V5 = V4 + guards of V2 (09/11/2026), V6 = V4 + supervisors of V3 (10/11/2026), only when asked for
DEFAULT_VARIANTS = ("V1", "V2", "V3")   # V4 runs only when asked for
BATCH_DEFAULTS = {"time_limit": 600.0, "threads": 1, "mip_gap": 0.0}
PER_RUN_KEYS = ("seed", "log_file")   # set by the batch for every run, not by --config
MAKESPAN_TOL = 1e-4                   # makespans of different seeds / variants are equal within this tolerance
INSTANCE_RESULTS_DIR = "results"      # default output: <root>/NAME/results/
CSV_DELIMITER = ";"
CSV_DECIMAL = ","                     # decimal separator in the CSV files (Excel with Italian settings)
CSV_DIGITS = 3                        # maximum decimals of floats in the CSV files

RESULTS_COLUMNS = [
    "instance", "n_salbp_tasks", "n_tasks", "variant", "strengthen", "presolve", "seed", "status", "makespan",
    "obj_bound", "mip_gap", "runtime_s", "work_units", "node_count", "simplex_iters", "lp_bound",
    "root_relaxation_bound", "root_bound_after_cuts", "critical_path", "derived_critical_path", "num_str_constrs",
    "derived_config", "num_derived_constrs", "derivation_s", "num_vars",
    "num_bin_vars", "num_constrs", "presolved_vars", "presolved_constrs", "L", "H", "R_values",
    "num_forbidden_edges", "num_conditional_conjunctions", "num_comp_supervisors", "comp_supervisor_states",
    "bdd_vars", "synthesis_ms", "supervisor_states", "guard_generation_ms", "validation_ok", "validation_error",
    "rounding_max_deviation", "v1_admissible_for_guards", "v1_admissible_for_comp", "wmod_file", "wmod_sha256",
    "guards_sha256", "error_type", "error_message",
]
COMPARISON_COLUMNS = [
    "instance", "n_salbp_tasks", "uncontrolled_states", "supervisor_states", "eliminated_states_pct",
    "comp_closed_loop_states", "makespan_V1", "makespan_V2", "makespan_V3", "makespan_V4", "V1_eq_V2", "V1_eq_V3",
    "V2_eq_V3", "V1_eq_V4", "mean_runtime_V1", "mean_runtime_V2", "mean_runtime_V3", "mean_runtime_V4",
    "mean_work_V1", "mean_work_V2", "mean_work_V3", "mean_work_V4",
    "mean_nodes_V1", "mean_nodes_V2", "mean_nodes_V3", "mean_nodes_V4", "seed_mismatch", "notes",
]
STATE_COLUMNS = {   # comparison.csv column -> key of the state metrics (BDD counts, pipeline/NAME_states.json)
    "uncontrolled_states": "uncontrolled_states",
    "supervisor_states": "supervisor_states",
    "eliminated_states_pct": "eliminated_pct",
    "comp_closed_loop_states": "comp_closed_loop_states",
}


# --------------------------------------------------------------------------- configuration (Â§6.1)

def load_batch_config(path: str | Path | None) -> SolverConfig:
    """SolverConfig shared by the whole batch: BATCH_DEFAULTS overridden by the JSON file, if given."""
    data: dict = {}
    if path is not None:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"'{path}': expected a JSON object")
        unknown = set(data) - {f.name for f in dataclasses.fields(SolverConfig)}
        if unknown:
            raise ValueError(f"'{path}': unknown configuration keys {sorted(unknown)}")
        per_run = set(data) & set(PER_RUN_KEYS)
        if per_run:
            raise ValueError(f"'{path}': keys {sorted(per_run)} are set by the batch for every run "
                             f"(use --seeds for the seed)")
    return SolverConfig(**{**BATCH_DEFAULTS, **data})


# --------------------------------------------------------------------------- instance preparation (Â§3, Â§5)

@dataclass
class PreparedVariant:
    status: str                                            # READY | NOT_AVAILABLE | ERROR
    system: System | None = None
    conjunctions: list[ForbiddenConjunction] | None = None
    info: dict = field(default_factory=dict)               # guard counts, synthesis log, supervisors
    derived: list[tuple[str, str, str]] | None = None      # V4: derived time inequalities
    error_type: str | None = None
    error_message: str | None = None


@dataclass
class PreparedInstance:
    files: InstanceFiles
    task_data: TaskData | None = None
    variants: dict[str, PreparedVariant] = field(default_factory=dict)
    error_type: str | None = None
    error_message: str | None = None
    state_metrics: dict | None = None      # BDD state counts of pipeline/NAME_states.json
    state_error: str | None = None         # why state_metrics is missing
    input_sha256: dict[str, str] = field(default_factory=dict)   # "wmod" / "comp_wmod" / "guards" -> SHA-256

    @property
    def name(self) -> str:
        return self.files.name


def _error_variant(exc: Exception) -> PreparedVariant:
    return PreparedVariant(status="ERROR", error_type=type(exc).__name__, error_message=str(exc))


def _prepare_v2(files: InstanceFiles, automata: dict[str, Automaton], system: System,
                max_dnf_terms: int | None) -> PreparedVariant:
    if files.guards is None:
        return PreparedVariant(status="NOT_AVAILABLE", error_message=f"{files.name}.xls not found")
    try:
        conjunctions, counts = load_guards(str(files.guards), automata, max_dnf_terms)
    except Exception as exc:
        return _error_variant(exc)
    return PreparedVariant(status="READY", system=system, conjunctions=conjunctions,
                           info={"guards": counts, "synthesis_log": parse_synthesis_log(files.synth_log)})


def _prepare_v3(files: InstanceFiles, automata: dict[str, Automaton], task_data: TaskData) -> PreparedVariant:
    if files.comp_wmod is None:
        return PreparedVariant(status="NOT_AVAILABLE", error_message=f"{files.name}_comp.wmod not found")
    try:
        comp = load_comp_automata(files.comp_wmod, automata)
        system = build_system(comp.automata, task_data.durations)
    except Exception as exc:
        return _error_variant(exc)
    info = {
        "additional_components": comp.additional,
        "supervisor_renaming": comp.renaming,
        "synthesis_log": parse_synthesis_log(files.comp_synth_log, compositional=True),
    }
    return PreparedVariant(status="READY", system=system, info=info)


def _prepare_v4(files: InstanceFiles, system: System) -> PreparedVariant:
    """V4 inequalities of ``<folder>/pipeline/NAME_derived.json``, written from the BDD synthesis of the guards
    (NONBLOCKING_CONTROLLABLE, ``sct_milp.supremica_bdd``): no supervisor is computed here."""
    try:
        d = read_derived(files.folder, files.name)
        if d is None:
            raise FileNotFoundError(f"{files.folder / 'pipeline' / (files.name + '_derived.json')} not found "
                                    f"(V4 precedences from the BDD synthesis of the guards)")
        inequalities = [tuple(x) for x in d["inequalities"]]
        for a, kind, b in inequalities:
            for j in (a, b):
                if j not in system.tasks or not system.tasks[j].simple_form:
                    raise ValueError(f"derived inequality start {a} >= {kind} {b}: task '{j}' is not a "
                                     f"single-execution task of the model")
    except Exception as exc:
        return _error_variant(exc)
    info = {"derivation": {"supervisor_states": d.get("supervisor_states", d.get("sb_states")), "seconds": d["seconds"], "critical_path": d["critical_path"],
                           "derived_critical_path": d["derived_critical_path"],
                           "inequalities": format_inequalities(inequalities), "source": d.get("source")}}
    return PreparedVariant(status="READY", system=system, info=info, derived=inequalities)


def _prepare_v5(v2: PreparedVariant, v4: PreparedVariant) -> PreparedVariant:
    """V5 = V4 + V2: the model of V4 (derived precedences) with the guard constraints of V2 (same guard file, same
    reader and DNF limit). Not READY if either part is not."""
    for name, pv in (("V2", v2), ("V4", v4)):
        if pv.status != "READY":
            return PreparedVariant(status=pv.status, error_type=pv.error_type,
                                   error_message=f"V5 needs {name}: {pv.error_message}")
    return PreparedVariant(status="READY", system=v4.system, conjunctions=v2.conjunctions, derived=v4.derived,
                           info={**v2.info, **v4.info})


def _prepare_v6(v3: PreparedVariant, v4: PreparedVariant) -> PreparedVariant:
    """V6 = V4 + V3: the system of V3 (NAME_comp.wmod, compositional supervisors) with the derived precedences of
    V4. Not READY if either part is not, or if a derived task is not a single-execution task of the V3 system."""
    for name, pv in (("V3", v3), ("V4", v4)):
        if pv.status != "READY":
            return PreparedVariant(status=pv.status, error_type=pv.error_type,
                                   error_message=f"V6 needs {name}: {pv.error_message}")
    for a, kind, b in v4.derived:
        for j in (a, b):
            if j not in v3.system.tasks or not v3.system.tasks[j].simple_form:
                return _error_variant(ValueError(f"V6: derived inequality start {a} >= {kind} {b}: task '{j}' is "
                                                 f"not a single-execution task of the V3 system"))
    return PreparedVariant(status="READY", system=v3.system, derived=v4.derived, info={**v3.info, **v4.info})


def _sha256(path: str | Path) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def prepare_instance(files: InstanceFiles, max_dnf_terms: int | None = None,
                     variants: tuple[str, ...] = DEFAULT_VARIANTS) -> PreparedInstance:
    """
    @brief Load the files of one instance, run the consistency checks and build the System of every variant.
    @details Errors of ``NAME.json`` / ``NAME.wmod`` are errors of the whole instance; errors of
             ``NAME.xls`` / ``NAME_comp.wmod`` only affect V2 / V3. Nothing raises.
             V4 (derived precedences) is prepared only if it is in ``variants``.
    """
    prep = PreparedInstance(files=files)
    if files.error is not None:
        prep.error_type, prep.error_message = "FileLayoutError", files.error
        return prep
    # SHA-256 of the model files read for this instance, recorded in every run
    prep.input_sha256 = {role: _sha256(path) for role, path in
                         (("wmod", files.wmod), ("comp_wmod", files.comp_wmod), ("guards", files.guards))
                         if path is not None}
    try:
        prep.task_data = load_task_data(files.json)
        automata = parse_wmod(str(files.wmod))
        check_plants(prep.task_data, automata)
        check_precedences(prep.task_data, automata)
        check_precedence_arcs(prep.task_data, automata)
        system = build_system(automata, prep.task_data.durations)
        check_task_types(prep.task_data, system)
    except Exception as exc:
        prep.error_type, prep.error_message = type(exc).__name__, str(exc)
        return prep
    prep.variants["V1"] = PreparedVariant(status="READY", system=system)
    prep.variants["V2"] = _prepare_v2(files, automata, system, max_dnf_terms)
    prep.variants["V3"] = _prepare_v3(files, automata, prep.task_data)
    if "V4" in variants:
        prep.variants["V4"] = _prepare_v4(files, system)
    if "V5" in variants:
        prep.variants["V5"] = _prepare_v5(prep.variants["V2"], prep.variants.get("V4") or _prepare_v4(files, system))
    if "V6" in variants:
        prep.variants["V6"] = _prepare_v6(prep.variants["V3"], prep.variants.get("V4") or _prepare_v4(files, system))
    prep.state_metrics = _bdd_state_metrics(files)
    if prep.state_metrics is None:
        prep.state_error = "no BDD state counts (pipeline/NAME_states.json); no explicit state space is computed"
    return prep


def _bdd_state_metrics(files: InstanceFiles) -> dict | None:
    """State counts of the BDD synthesis (``pipeline/NAME_states.json``, written by campaign.prepare), if present."""
    path = Path(files.folder) / "pipeline" / f"{files.name}_states.json"
    if not path.is_file():
        return None
    s = json.loads(path.read_text(encoding="utf-8"))
    n_unc, n_sup = s.get("uncontrolled_states"), s.get("supervisor_states")
    return {"uncontrolled_states": n_unc, "supervisor_states": n_sup,
            "eliminated_pct": 100.0 * (n_unc - n_sup) / n_unc if n_unc and n_sup is not None else None,
            "comp_closed_loop_states": s.get("comp_closed_loop_states"),
            "comp_blocking_states": s.get("comp_blocking_states")}


# --------------------------------------------------------------------------- runs (Â§6)

def cross_check_v1(prep: PreparedInstance, steps: list[tuple[int, str, float]]) -> dict:
    """Â§6.3: admissibility of a V1 solution for the guards (V2) and for the supervisors (V3)."""
    out: dict = {}
    for variant, key in (("V2", "guards"), ("V3", "comp")):
        pv = prep.variants.get(variant)
        if pv is None or pv.status != "READY":
            continue
        errors = validate(pv.system, pv.conjunctions, steps)
        out[f"v1_admissible_for_{key}"] = not errors
        out[f"v1_{key}_violation"] = errors[0] if errors else None
    return out


def _ambiguous_guard_rows(prep: PreparedInstance) -> list[str]:
    pv = prep.variants.get("V2")
    return pv.info["guards"]["ambiguous_rows"] if pv is not None and pv.status == "READY" else []


def _presolve_label(presolve: int) -> str:
    return "default" if presolve == -1 else str(presolve)


def _base_record(prep: PreparedInstance, variant: str | None, seed: int | None,
                 cfg: SolverConfig | None = None) -> dict:
    td = prep.task_data
    return {
        "instance": prep.name,
        "n_salbp_tasks": td.n_salbp_tasks if td else None,
        "n_tasks": td.n_tasks if td else None,
        "variant": variant,
        "strengthen": cfg.strengthen if cfg else None,
        "presolve": _presolve_label(cfg.presolve) if cfg else None,
        "seed": seed,
        "status": None,
        "error_type": None,
        "error_message": None,
    }


def run_variant(prep: PreparedInstance, variant: str, seed: int, cfg: SolverConfig, out_dir: Path,
                lp: dict | None = None) -> dict:
    """
    @brief Build a new model, solve it and validate the solution for one (instance, variant, seed).
    @details The Gurobi log goes to ``out_dir/logs/NAME_Vx_seedS.log``. Exceptions are not caught here.
    """
    pv = prep.variants[variant]
    if pv.status != "READY":
        raise ValueError(f"variant {variant} of '{prep.name}' is {pv.status}")
    log_path = Path(out_dir) / "logs" / f"{prep.name}_{variant}_seed{seed}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists():
        log_path.unlink()
    run_cfg = dataclasses.replace(cfg, seed=seed, log_file=str(log_path))

    record = _base_record(prep, variant, seed, run_cfg)
    record["state_metrics"] = prep.state_metrics
    record["config"] = asdict(run_cfg)
    record.update(pv.info)
    # model file actually read by this variant (V3: NAME_comp.wmod) and, for V2, the guard file
    wmod_role = "comp_wmod" if variant in ("V3", "V6") else "wmod"
    record["wmod_file"] = Path(prep.files.comp_wmod if variant in ("V3", "V6") else prep.files.wmod).name
    record["wmod_sha256"] = prep.input_sha256.get(wmod_role)
    record["guards_sha256"] = prep.input_sha256.get("guards") if variant in ("V2", "V5") else None

    t0 = time.perf_counter()
    handle = build_model(pv.system, pv.conjunctions, run_cfg, pv.derived)
    try:
        handle.model.update()
        build_s = time.perf_counter() - t0
        handle.model.Params.LogToConsole = 0   # the batch prints one line per run; the full log is in log_path
        sol = solve(handle, lp)
        sol.stats["work_units"] = _work_units(handle.model)
        sol.stats["critical_path"] = critical_path(pv.system.tasks, precedence_arcs(pv.system.automata))
        if "derivation" in pv.info:
            sol.stats["derived_critical_path"] = pv.info["derivation"]["derived_critical_path"]
        record["gurobi_final"] = _gurobi_final(handle.model, prep.name, variant, seed, log_path)
    finally:
        dispose(handle)

    record["status"] = sol.status
    record["solution"] = {"status": sol.status, "makespan": sol.makespan, "steps": sol.steps, "stats": sol.stats}
    t0 = time.perf_counter()
    if sol.makespan is not None:
        steps, makespan, rounding = round_solution(pv.system, sol.steps, sol.makespan)
        record["solution"].update(makespan=makespan, steps=steps, makespan_raw=sol.makespan,
                                  steps_raw=sol.steps, rounding=rounding)
        errors = validate(pv.system, pv.conjunctions, steps, makespan=makespan)
        record["validation"] = {"ok": not errors, "errors": errors, "rounded": rounding["applied"]}
        if variant == "V1":
            record["cross_check"] = cross_check_v1(prep, steps)
    else:
        record["validation"] = {"ok": None, "errors": []}
    # wall times of the phases of this run (prepare is added by campaign.worker, which does it)
    record["timing"] = {"build_s": build_s, "lp_s": sol.stats.get("lp_s"), "mip_s": sol.stats.get("mip_s"),
                        "validation_s": time.perf_counter() - t0}
    return record


def _gurobi_final(model, name: str, variant: str, seed: int, log_path: Path) -> dict:
    """Final attributes of a solved model, read after optimize (nothing acts on the search), and the parameters that
    differ from their default written next to the log (``model.write`` of a .prm file). ``parallel_runs``: the
    ``--workers`` of campaign.milp (environment variable SCT_PARALLEL_RUNS), None outside it."""
    import socket
    import gurobipy as gp
    from .milp_model import STATUS_NAMES, _attr
    prm = log_path.with_suffix(".prm")
    model.write(str(prm))
    par = os.environ.get("SCT_PARALLEL_RUNS")
    return {"Status": STATUS_NAMES.get(model.Status, f"STATUS_{model.Status}"),
            **{a: _attr(model, a) for a in ("ObjVal", "ObjBound", "MIPGap", "Work", "Runtime", "NodeCount",
                                            "IterCount", "SolCount", "NumVars", "NumConstrs", "NumBinVars")},
            "gurobi_version": ".".join(map(str, gp.gurobi.version())), "seed": seed, "variant": variant,
            "instance": name, "hostname": socket.gethostname(), "parallel_runs": int(par) if par else None,
            "log_file": log_path.name, "params_file": prm.name}


def round_solution(system: System, steps: list[tuple[int, str, float]],
                   makespan: float) -> tuple[list[tuple[int, str, float]], float, dict]:
    """
    @brief Round every time to the nearest integer when all the durations are integers.
    @details With integer durations an optimal schedule with integer times always exists, so the rounded
             solution is the one that is validated: if it passes, the solution is correct; if it does not,
             the problem is real and not a numerical residual of the Big-M constraints.
             With a non-integer duration nothing is rounded.
    @return (steps, makespan, {"applied", "max_deviation"}); max_deviation is the largest |t - round(t)|.
    """
    if not all(float(t.duration).is_integer() for t in system.tasks.values()):
        return steps, makespan, {"applied": False, "max_deviation": None}
    times = [t for _, _, t in steps] + [makespan]
    rounded_steps = [(k, sigma, float(round(t))) for k, sigma, t in steps]
    return rounded_steps, float(round(makespan)), {
        "applied": True, "max_deviation": max(abs(t - round(t)) for t in times)}


def _work_units(model) -> float | None:
    """Gurobi ``Work`` attribute: deterministic effort in work units (about one second each), independent of the machine load."""
    try:
        return model.getAttr("Work")
    except Exception:
        return None


def _states_line(prep: PreparedInstance) -> str:
    m = prep.state_metrics
    if m is None:
        return f"{prep.name:<12}  states: not computed ({prep.state_error})"
    line = (f"{prep.name:<12}  states: uncontrolled {m['uncontrolled_states']}, supervisor {m['supervisor_states']} "
            f"({m['eliminated_pct']:.1f}% eliminated)")
    if m["comp_closed_loop_states"] is not None:
        line += f", compositional closed loop {m['comp_closed_loop_states']}"
    return line


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, default=str)


def _run_one(prep: PreparedInstance, variant: str, seed: int, cfg: SolverConfig, out_dir: Path) -> dict:
    """One run with its ``runs/`` JSON; errors are recorded, never raised. Module level: it runs in worker processes."""
    try:
        record = run_variant(prep, variant, seed, cfg, out_dir)
    except Exception as exc:
        record = _base_record(prep, variant, seed, cfg)
        record.update(status="ERROR", error_type=type(exc).__name__, error_message=str(exc))
    _write_json(Path(out_dir) / "runs" / f"{prep.name}_{variant}_seed{seed}.json", record)
    return record


class _Deferred:
    """Sequential stand-in for a Future: the run executes when its result is requested."""

    def __init__(self, fn: Callable, *args) -> None:
        self.fn, self.args = fn, args

    def result(self) -> dict:
        return self.fn(*self.args)


def _plan_instance(prep: PreparedInstance, variants: tuple[str, ...], seeds: tuple[int, ...], cfg: SolverConfig,
                   out_dir: Path, start: Callable) -> list:
    """
    @brief The runs of one instance, in output order: a record for what does not run (instance or variant not
           READY), otherwise ``(start(_run_one, ...), (variant, seed))`` where the first item has ``result()``.
    """
    if prep.error_type is not None:
        record = _base_record(prep, None, None)
        record.update(status="ERROR", error_type=prep.error_type, error_message=prep.error_message)
        return [record]
    items: list = []
    for variant in variants:
        pv = prep.variants[variant]
        if pv.status != "READY":
            record = _base_record(prep, variant, None, cfg)
            record.update(status=pv.status, error_type=pv.error_type, error_message=pv.error_message)
            items.append(record)
            continue
        for seed in seeds:
            items.append((start(_run_one, prep, variant, seed, cfg, out_dir), (variant, seed)))
    return items


def _resolve_instance(prep: PreparedInstance, variants: tuple[str, ...], cfg: SolverConfig, items: list,
                      echo: Callable[[str], None]) -> list[dict]:
    """Wait for the runs of ``_plan_instance`` in order, printing one line per run."""
    if prep.error_type is None:
        echo(_states_line(prep))
        if "V2" in variants and _ambiguous_guard_rows(prep):
            echo(f"{prep.name:<12}  WARNING: guard rows on edges with several events (ambiguous Supremica export): "
                 + "; ".join(_ambiguous_guard_rows(prep)))
    records = []
    for item in items:
        if isinstance(item, dict):
            record = item
        else:
            pending, (variant, seed) = item
            try:
                record = pending.result()
            except Exception as exc:   # the worker process died (e.g. out of memory)
                record = _base_record(prep, variant, seed, cfg)
                record.update(status="ERROR", error_type=type(exc).__name__, error_message=str(exc))
        records.append(record)
        echo(_console_line(record))
    return records


def run_instance(prep: PreparedInstance, variants: tuple[str, ...], seeds: tuple[int, ...], cfg: SolverConfig,
                 out_dir: Path, echo: Callable[[str], None] = print) -> list[dict]:
    """
    @brief All runs of one instance, one after the other. Errors are recorded, never raised (Â§6.4).
    @return One record per run; one record with ``seed = None`` for a variant that is not READY,
            and one record with ``variant = None`` if the instance itself is in error.
    """
    items = _plan_instance(prep, variants, seeds, cfg, out_dir, _Deferred)
    return _resolve_instance(prep, variants, cfg, items, echo)


# --------------------------------------------------------------------------- outputs (Â§7)

def _console_line(r: dict) -> str:
    sol = r.get("solution") or {}
    runtime = (sol.get("stats") or {}).get("runtime")
    validation = (r.get("validation") or {}).get("ok")
    parts = [f"{r['instance']:<12}", f"{r['variant'] or '-':<3}"]
    if r.get("strengthen") is not None:
        parts.append(f"S={int(r['strengthen'])} P={r['presolve']:<7}")
    parts += [f"seed={'-' if r['seed'] is None else r['seed']:<3}", f"{r['status']:<13}",
             f"makespan={_fmt(sol.get('makespan')) or '-':<9}",
             f"runtime={'-' if runtime is None else f'{runtime:.2f}s':<9}",
             f"validation={'-' if validation is None else ('OK' if validation else 'FAILED')}"]
    if r.get("error_message"):
        parts.append(f"[{r['error_type']}] {r['error_message'].splitlines()[0]}")
    return "  ".join(parts)


def _fmt(value, decimal: str = ".") -> str:
    """
    @brief Cell text: empty for None (column does not apply), lowercase booleans, floats with at most
           CSV_DIGITS decimals and no trailing zeros, multi-line text joined on one line.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        text = f"{value:.{CSV_DIGITS}f}".rstrip("0").rstrip(".")
        text = "0" if text in ("-0", "") else text
        return text.replace(".", decimal)
    if isinstance(value, str):
        return " | ".join(line.strip() for line in value.splitlines() if line.strip())
    return str(value)


def results_row(r: dict) -> dict:
    """One row of ``results.csv``; columns that do not apply to the variant are empty."""
    sol = r.get("solution") or {}
    stats = sol.get("stats") or {}
    variant = r["variant"]
    row = {c: None for c in RESULTS_COLUMNS}
    row.update({k: r.get(k) for k in ("instance", "n_salbp_tasks", "n_tasks", "variant", "strengthen", "presolve",
                                      "seed", "status", "wmod_file", "wmod_sha256", "guards_sha256",
                                      "error_type", "error_message")})
    if stats:
        row.update({
            "makespan": sol.get("makespan"),
            "obj_bound": stats.get("obj_bound"),
            "mip_gap": stats.get("mip_gap"),
            "runtime_s": stats.get("runtime"),
            "work_units": stats.get("work_units"),
            "node_count": stats.get("node_count"),
            "simplex_iters": stats.get("simplex_iters"),
            "lp_bound": stats.get("lp_bound"),
            "root_relaxation_bound": stats.get("root_relaxation_bound"),
            "root_bound_after_cuts": stats.get("root_bound_after_cuts"),
            "critical_path": stats.get("critical_path"),
            "derived_critical_path": stats.get("derived_critical_path"),
            "num_str_constrs": stats.get("num_str_constrs"),
            "derived_config": stats.get("derived_config"),
            "num_derived_constrs": stats.get("num_derived_constrs"),
            "num_vars": stats.get("num_vars"),
            "num_bin_vars": stats.get("num_bin_vars"),
            "num_constrs": stats.get("num_constrs"),
            "presolved_vars": stats.get("presolved_num_vars"),
            "presolved_constrs": stats.get("presolved_num_constrs"),
            "L": stats.get("L"),
            "H": stats.get("H"),
            "R_values": " ".join(f"{j}:{R}" for j, R in (stats.get("R") or {}).items()),
        })
        validation = r.get("validation") or {}
        row["validation_ok"] = validation.get("ok")
        row["validation_error"] = (validation.get("errors") or [None])[0]
        deviation = (sol.get("rounding") or {}).get("max_deviation")
        # scientific notation: residuals of ~1e-5 would read 0 with CSV_DIGITS decimals
        row["rounding_max_deviation"] = None if deviation is None else f"{deviation:.1e}".replace(".", CSV_DECIMAL)
    if variant == "V4":
        row["derivation_s"] = (r.get("derivation") or {}).get("seconds")
    if variant == "V2" and stats:
        row["num_forbidden_edges"] = stats.get("num_forbidden_edges")
        row["num_conditional_conjunctions"] = stats.get("num_conditional_conjunctions")
    if variant in ("V2", "V3"):
        log = r.get("synthesis_log") or {}
        for key in ("bdd_vars", "synthesis_ms", "supervisor_states", "guard_generation_ms"):
            row[key] = log.get(key)
    if variant in ("V3", "V6") and "additional_components" in r:
        sups = [c for c in r["additional_components"] if c["kind"] == "SUPERVISOR"]
        row["num_comp_supervisors"] = len(sups)
        row["comp_supervisor_states"] = " ".join(f"{c['name']}:{c['num_states']}" for c in sups)
    if variant == "V1":
        cross = r.get("cross_check") or {}
        row["v1_admissible_for_guards"] = cross.get("v1_admissible_for_guards")
        row["v1_admissible_for_comp"] = cross.get("v1_admissible_for_comp")
    return row


def comparison_row(prep: PreparedInstance, records: list[dict], variants: tuple[str, ...]) -> dict:
    """One row of ``comparison.csv``. ``makespan_Vx`` is set only if every seed of Vx is OPTIMAL with the same value."""
    td = prep.task_data
    row = {c: None for c in COMPARISON_COLUMNS}
    row.update(instance=prep.name, n_salbp_tasks=td.n_salbp_tasks if td else None)
    notes: list[str] = []
    if prep.error_type is not None:
        row["notes"] = f"ERROR {prep.error_type}: {prep.error_message}"
        return row

    makespan: dict[str, float] = {}
    any_optimal, mismatch = False, False
    for v in variants:
        recs = [r for r in records if r["variant"] == v]
        solved = [r for r in recs if r.get("solution")]
        if not solved:
            for r in recs:
                notes.append(f"{v} {r['status']}" + (f" (seed {r['seed']})" if r["seed"] is not None else "")
                             + (f": {r['error_type']}" if r.get("error_type") else ""))
            continue
        row[f"mean_runtime_{v}"] = statistics.mean(r["solution"]["stats"]["runtime"] for r in solved)
        for col, key in (("mean_nodes", "node_count"), ("mean_work", "work_units")):
            values = [r["solution"]["stats"].get(key) for r in solved]
            values = [x for x in values if x is not None]
            row[f"{col}_{v}"] = statistics.mean(values) if values else None

        optimal = {r["seed"]: r["solution"]["makespan"] for r in solved if r["status"] == "OPTIMAL"}
        any_optimal = any_optimal or bool(optimal)
        if optimal and max(optimal.values()) - min(optimal.values()) > MAKESPAN_TOL:
            mismatch = True
            notes.append(f"SEED_MISMATCH {v}: {optimal}")
        elif len(optimal) == len(recs):
            makespan[v] = next(iter(optimal.values()))
            row[f"makespan_{v}"] = makespan[v]
        not_optimal = [f"seed {r['seed']} {r['status']}" for r in recs if r["status"] != "OPTIMAL"]
        if not_optimal:
            notes.append(f"{v} not optimal: {', '.join(not_optimal)}")
        failed = [str(r["seed"]) for r in solved if (r.get("validation") or {}).get("ok") is False]
        if failed:
            notes.append(f"{v} validation FAILED (seeds {', '.join(failed)})")
        if v == "V1":
            for key, what in (("guards", "guards"), ("comp", "compositional supervisors")):
                if any((r.get("cross_check") or {}).get(f"v1_admissible_for_{key}") is False for r in solved):
                    notes.append(f"V1 optimum not admissible for the {what} (Remark 1)")

    m = prep.state_metrics
    if m is None:
        notes.append(f"state metrics not computed ({prep.state_error})")
    else:
        for col, key in STATE_COLUMNS.items():
            row[col] = m[key]
        if m["comp_closed_loop_states"] is not None and m["comp_closed_loop_states"] != m["supervisor_states"]:
            notes.append(f"compositional closed loop has {m['comp_closed_loop_states']} states, "
                         f"monolithic supervisor {m['supervisor_states']}")
        if m["comp_blocking_states"]:
            notes.append(f"compositional closed loop has {m['comp_blocking_states']} blocking states")
        logged = {(r.get("synthesis_log") or {}).get("supervisor_states") for r in records if r["variant"] == "V2"} - {None}
        if logged and logged != {m["supervisor_states"]}:
            notes.append(f"Supremica log reports {sorted(logged)} supervisor states, Python {m['supervisor_states']}")

    ambiguous = _ambiguous_guard_rows(prep)
    if "V2" in variants and ambiguous:
        notes.append(f"V2 guards ambiguous on edges with several events: {' / '.join(ambiguous)}")

    for a, b in (("V1", "V2"), ("V1", "V3"), ("V2", "V3"), ("V1", "V4")):
        if a in makespan and b in makespan:
            row[f"{a}_eq_{b}"] = abs(makespan[a] - makespan[b]) <= MAKESPAN_TOL
    row["seed_mismatch"] = mismatch if any_optimal else None
    row["notes"] = " | ".join(notes) if notes else None
    return row


def _write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    """Semicolon-separated, decimal comma, UTF-8 with BOM: opens directly in Excel with Italian settings."""
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, delimiter=CSV_DELIMITER)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: _fmt(row.get(c), CSV_DECIMAL) for c in columns})


# --------------------------------------------------------------------------- batch

def _write_outputs(out_dir: Path, records: list[dict], comparison: list[dict], prefix: str) -> None:
    """``<prefix>_results.csv`` and ``<prefix>_comparison.csv``; ``prefix`` starts with the instance name(s)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(out_dir / f"{prefix}_results.csv", RESULTS_COLUMNS, [results_row(r) for r in records])
    _write_csv(out_dir / f"{prefix}_comparison.csv", COMPARISON_COLUMNS, comparison)


def _output_prefix(files: list[InstanceFiles]) -> str:
    """File name prefix of an output folder shared by ``files``: the instance names joined by '_'."""
    return "_".join(f.name for f in files)


# Suffixes of the grid files; the full name is ``<instance>_<suffix>``.
GRID_RESULTS = "grid_results.csv"     # one row per run of every configuration
GRID_SUMMARY = "grid_summary.csv"     # mean / standard deviation over the seeds
GRID_CHECKS = "grid_checks.txt"       # failed automatic checks, one per line
LP_TOL = 1e-6
SUMMARY_METRICS = (   # summary column prefix -> stats key
    ("work", "work_units"), ("nodes", "node_count"), ("iters", "simplex_iters"), ("lp_bound", "lp_bound"),
    ("root_bound", "root_bound_after_cuts"), ("runtime", "runtime"),
)
SUMMARY_COLUMNS = (["instance", "variant", "strengthen", "presolve", "runs", "optimal", "makespan", "critical_path",
                    "derived_critical_path"]
                   + [f"{p}_{s}" for p, _ in SUMMARY_METRICS for s in ("mean", "sd")])


def config_dir_name(strengthen: bool, presolve: int) -> str:
    return f"strengthen{int(strengthen)}_presolve{_presolve_label(presolve)}"


LIMIT_STATUSES = ("TIME_LIMIT", "WORK_LIMIT")   # stopped by a limit: reported, not a failure


def limit_runs(records: list[dict]) -> list[str]:
    """One line per run stopped by a limit, with the best makespan found and the bound."""
    lines = []
    for r in records:
        if r["status"] in LIMIT_STATUSES:
            sol = r.get("solution") or {}
            stats = sol.get("stats") or {}
            lines.append(f"{r['instance']} {r['variant']} strengthen={r.get('strengthen')} "
                         f"presolve={r.get('presolve')} seed={r['seed']}: {r['status']}, makespan {sol.get('makespan')}, "
                         f"bound {stats.get('obj_bound')}, gap {stats.get('mip_gap')}")
    return lines


def grid_checks(records: list[dict]) -> list[str]:
    """
    @brief Automatic checks of a grid run; returns one message per failure.
    @details Every run is OPTIMAL or stopped by a limit (LIMIT_STATUSES, listed by ``limit_runs``, not a failure)
             and every solution passes the validator; for every (instance, variant) the optimal makespan
             is the same in every configuration and seed; with strengthen, LP bound >= critical path - LP_TOL
             (V4 also: LP bound >= CP_H - LP_TOL); V4 has the same optimum as V1 when both are in ``records``.
    """
    errors: list[str] = []
    optimum: dict[tuple, dict[tuple, float]] = {}
    for r in records:
        tag = (f"{r['instance']} {r['variant']} strengthen={r.get('strengthen')} presolve={r.get('presolve')} "
               f"seed={r['seed']}")
        if r["status"] != "OPTIMAL" and r["status"] not in LIMIT_STATUSES:
            errors.append(f"{tag}: status {r['status']}" + (f" ({r['error_message']})" if r.get("error_message") else ""))
        validation = (r.get("validation") or {}).get("ok")
        if (r.get("solution") or {}).get("makespan") is not None and validation is not True:
            errors.append(f"{tag}: validation {'FAILED' if validation is False else 'not run'}: "
                          f"{(r.get('validation') or {}).get('errors')}")
        stats = (r.get("solution") or {}).get("stats") or {}
        if r["status"] == "OPTIMAL":
            optimum.setdefault((r["instance"], r["variant"]), {})[
                (r.get("strengthen"), r.get("presolve"), r["seed"])] = r["solution"]["makespan"]
        if r.get("strengthen") and stats:
            lp, cp = stats.get("lp_bound"), stats.get("critical_path")
            if lp is None or cp is None or lp < cp - LP_TOL:
                errors.append(f"{tag}: LP bound {lp} < critical path {cp}")
            cp_h = stats.get("derived_critical_path")
            if r["variant"] == "V4" and (lp is None or cp_h is None or lp < cp_h - LP_TOL):
                errors.append(f"{tag}: LP bound {lp} < CP_H {cp_h}")
    for (inst, variant), values in optimum.items():
        if max(values.values()) - min(values.values()) > MAKESPAN_TOL:
            errors.append(f"{inst} {variant}: optimal makespans differ across strengthen/presolve/seed: "
                          + ", ".join(f"S={s} P={p} seed={k}: {v}" for (s, p, k), v in sorted(values.items(), key=str)))
    for (inst, variant), values in optimum.items():
        v1 = optimum.get((inst, "V1"))
        if variant == "V4" and v1 and abs(min(values.values()) - min(v1.values())) > MAKESPAN_TOL:
            errors.append(f"{inst}: V4 optimum {min(values.values())} != V1 optimum {min(v1.values())}")
    return errors


def grid_summary(records: list[dict]) -> list[dict]:
    """Mean and sample standard deviation over the seeds, per (instance, variant, strengthen, presolve)."""
    groups: dict[tuple, list[dict]] = {}
    for r in records:
        if r["variant"] is not None and r["seed"] is not None:
            groups.setdefault((r["instance"], r["variant"], r["strengthen"], r["presolve"]), []).append(r)
    rows = []
    for (inst, variant, strengthen, presolve), recs in groups.items():
        solved = [(r["solution"], r["solution"]["stats"]) for r in recs if r.get("solution")]
        optimal = sorted({sol["makespan"] for sol, _ in solved if sol["status"] == "OPTIMAL"})
        row = {"instance": inst, "variant": variant, "strengthen": strengthen, "presolve": presolve,
               "runs": len(recs), "optimal": sum(1 for r in recs if r["status"] == "OPTIMAL"),
               "makespan": optimal[0] if len(optimal) == 1 else (" / ".join(map(str, optimal)) or None),
               "critical_path": solved[0][1].get("critical_path") if solved else None,
               "derived_critical_path": solved[0][1].get("derived_critical_path") if solved else None}
        for prefix, key in SUMMARY_METRICS:
            values = [float(s[key]) for _, s in solved if s.get(key) is not None]
            row[f"{prefix}_mean"] = statistics.mean(values) if values else None
            row[f"{prefix}_sd"] = statistics.stdev(values) if len(values) > 1 else None
        rows.append(row)
    return rows


def run_batch(root: str | Path, out_dir: str | Path | None = None, cfg: SolverConfig | None = None,
              instances: list[str] | None = None, max_tasks: int | None = None,
              variants: tuple[str, ...] = DEFAULT_VARIANTS, seeds: tuple[int, ...] = (0,),
              echo: Callable[[str], None] = print,
              grid: list[tuple[bool, int]] | None = None, workers: int = 1,
              results_dir: str = INSTANCE_RESULTS_DIR) -> tuple[list[dict], list[dict]]:
    """
    @brief Run every selected instance and write ``runs/``, ``logs/``, ``NAME_results.csv`` and ``NAME_comparison.csv``.
    @param out_dir None: the outputs of every instance go to ``<root>/NAME/<results_dir>/`` (a sub-folder, so they
           are not taken as input files of the instance). Otherwise one folder for the whole batch, whose file
           names start with all the selected instance names joined by '_'. In grid mode the CSV files of a
           configuration sub-folder are ``NAME_<config>_results.csv`` / ``NAME_<config>_comparison.csv``.
    @param grid None: one configuration, ``cfg``. Otherwise a list of (strengthen, presolve) that override
           ``cfg``; every configuration gets its own sub-folder (``config_dir_name``) of the output folder
           (``<root>/NAME/results/`` or ``out_dir``), which also receives GRID_RESULTS, GRID_SUMMARY and GRID_CHECKS.
    @param workers Grid only: number of worker processes that solve the runs in parallel (1: sequential).
           Work, NodeCount, IterCount and the bounds do not depend on it; the wall-clock runtimes may.
    @details The CSV files are rewritten after every instance, so an interrupted batch keeps its results.
    @return (run records, comparison rows).
    """
    cfg = cfg if cfg is not None else load_batch_config(None)
    for v in variants:
        if v not in VARIANTS:
            raise ValueError(f"unknown variant '{v}' (expected {VARIANTS})")
    if not isinstance(workers, int) or workers < 1:
        raise ValueError(f"workers must be an integer >= 1, found {workers!r}")
    if grid is not None:
        return _run_grid(root, None if out_dir is None else Path(out_dir), cfg, instances, max_tasks, variants,
                         seeds, echo, grid, workers, results_dir)
    if workers != 1:
        raise ValueError("workers > 1 is available only with a strengthen/presolve grid")

    records: list[dict] = []
    comparison: list[dict] = []
    selected = _select_instances(root, instances)
    for files in selected:
        prep = prepare_instance(files, cfg.max_dnf_terms, tuple(variants))
        if max_tasks is not None and prep.task_data is not None and prep.task_data.n_salbp_tasks > max_tasks:
            continue
        inst_out = files.folder / results_dir if out_dir is None else Path(out_dir)
        inst_records = run_instance(prep, tuple(variants), tuple(seeds), cfg, inst_out, echo)
        inst_comparison = comparison_row(prep, inst_records, tuple(variants))
        records.extend(inst_records)
        comparison.append(inst_comparison)
        if out_dir is None:
            _write_outputs(inst_out, inst_records, [inst_comparison], prep.name)
        else:
            _write_outputs(inst_out, records, comparison, _output_prefix(selected))
    return records, comparison


def _select_instances(root: str | Path, instances: list[str] | None) -> list[InstanceFiles]:
    all_files = discover_instances(Path(root))
    if instances:
        unknown = sorted(set(instances) - {f.name for f in all_files})
        if unknown:
            raise ValueError(f"instances {unknown} not found in '{root}'")
        all_files = [f for f in all_files if f.name in instances]
    return all_files


def _write_grid_outputs(out_dir: Path, records: list[dict], prefix: str) -> list[str]:
    """``<prefix>_`` + GRID_RESULTS, GRID_SUMMARY and GRID_CHECKS of ``records`` in ``out_dir``; returns the failed checks."""
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(out_dir / f"{prefix}_{GRID_RESULTS}", RESULTS_COLUMNS, [results_row(r) for r in records])
    _write_csv(out_dir / f"{prefix}_{GRID_SUMMARY}", SUMMARY_COLUMNS, grid_summary(records))
    errors = grid_checks(records)
    limited = limit_runs(records)
    with open(out_dir / f"{prefix}_{GRID_CHECKS}", "w", encoding="utf-8") as fh:
        fh.write("".join(f"{e}\n" for e in errors) if errors else "all checks passed\n")
        if limited:
            fh.write(f"\n{len(limited)} runs stopped by a limit (not a failure):\n" + "".join(f"{x}\n" for x in limited))
    return errors


def _low_priority() -> None:
    """Initializer of the worker processes: below-normal priority, so that the machine stays responsive."""
    try:
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x4000)   # BELOW_NORMAL_PRIORITY_CLASS
        else:
            os.nice(10)
    except Exception:
        pass


def _run_grid(root: str | Path, out_dir: Path | None, cfg: SolverConfig, instances: list[str] | None,
              max_tasks: int | None, variants: tuple[str, ...], seeds: tuple[int, ...],
              echo: Callable[[str], None], grid: list[tuple[bool, int]],
              workers: int = 1, results_dir: str = INSTANCE_RESULTS_DIR) -> tuple[list[dict], list[dict]]:
    """
    Every (strengthen, presolve) of ``grid`` for every instance; see ``run_batch``.
    ``out_dir`` None: every instance writes to its own ``<root>/NAME/<results_dir>/``; otherwise one folder for all.
    ``workers`` > 1: the runs are solved in that many worker processes; the outputs are the same.
    """
    configs = {(s, p): dataclasses.replace(cfg, strengthen=s, presolve=p) for s, p in grid}
    records: list[dict] = []
    per_config: dict[tuple, tuple[list[dict], list[dict]]] = {key: ([], []) for key in configs}
    comparison: list[dict] = []
    executor = ProcessPoolExecutor(max_workers=workers, initializer=_low_priority) if workers > 1 else None
    start = executor.submit if executor is not None else _Deferred
    try:
        # Every run is submitted first, so that the workers are always busy; the results are then collected
        # in output order and the outputs of an instance are written as soon as all its runs are done.
        plans = []
        selected = _select_instances(root, instances)
        shared_prefix = _output_prefix(selected)
        for files in selected:
            prep = prepare_instance(files, cfg.max_dnf_terms, tuple(variants))
            if max_tasks is not None and prep.task_data is not None and prep.task_data.n_salbp_tasks > max_tasks:
                continue
            base = files.folder / results_dir if out_dir is None else out_dir
            per_key = []
            for key, run_cfg in configs.items():
                sub = base / config_dir_name(*key)
                per_key.append((key, run_cfg, sub,
                                _plan_instance(prep, tuple(variants), tuple(seeds), run_cfg, sub, start)))
            plans.append((prep, base, per_key))

        for prep, base, per_key in plans:
            inst_all: list[dict] = []
            prefix = prep.name if out_dir is None else shared_prefix
            for key, run_cfg, sub, items in per_key:
                inst_records = _resolve_instance(prep, tuple(variants), run_cfg, items, echo)
                inst_comparison = comparison_row(prep, inst_records, tuple(variants))
                inst_all.extend(inst_records)
                records.extend(inst_records)
                comparison.append(inst_comparison)
                # the configuration is in the file name too: Excel cannot open two files with the same name
                cfg_prefix = f"{prefix}_{config_dir_name(*key)}"
                if out_dir is None:
                    _write_outputs(sub, inst_records, [inst_comparison], cfg_prefix)
                else:
                    cfg_records, cfg_comparison = per_config[key]
                    cfg_records.extend(inst_records)
                    cfg_comparison.append(inst_comparison)
                    _write_outputs(sub, cfg_records, cfg_comparison, cfg_prefix)
            _write_grid_outputs(base, inst_all if out_dir is None else records, prefix)
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
    errors = grid_checks(records)
    for e in errors:
        echo(f"CHECK FAILED: {e}")
    return records, comparison


def _parse_presolve(text: str) -> int:
    return -1 if text == "default" else int(text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Batch comparison V1 (no guards) / V2 (BDD guards) / "
                                             "V3 (compositional supervisors) / V4 (V1 + derived inequalities)")
    ap.add_argument("--root", required=True, help="dataset folder, one sub-folder per instance")
    ap.add_argument("--instances", nargs="+", help="instance names to run (default: all)")
    ap.add_argument("--max-tasks", type=int, help="skip instances with more SALBP ('single') tasks")
    ap.add_argument("--variants", nargs="+", choices=VARIANTS, default=list(DEFAULT_VARIANTS))
    ap.add_argument("--seeds", nargs="+", type=int, default=[0])
    ap.add_argument("--config", help="JSON file with SolverConfig fields")
    ap.add_argument("--out", help="one output folder for the whole batch (default: <root>/NAME/results/)")
    ap.add_argument("--strengthen", nargs="+", choices=["0", "1"],
                    help="grid axis: 0 and/or 1 (STR_prec / STR_cmax); with --presolve, enables the grid mode")
    ap.add_argument("--presolve", nargs="+", type=_parse_presolve,
                    help="grid axis: Gurobi Presolve values, 'default' = -1; enables the grid mode")
    ap.add_argument("--workers", type=int, default=1, help="grid mode: runs solved in parallel (default 1)")
    args = ap.parse_args(argv)

    cfg = load_batch_config(args.config)
    grid = None
    if args.strengthen or args.presolve:
        strengthen = [s == "1" for s in args.strengthen] if args.strengthen else [cfg.strengthen]
        presolve = args.presolve if args.presolve else [cfg.presolve]
        grid = [(s, p) for s in strengthen for p in presolve]
    records, _ = run_batch(args.root, args.out, cfg, instances=args.instances, max_tasks=args.max_tasks,
                           variants=tuple(args.variants), seeds=tuple(args.seeds), grid=grid, workers=args.workers)
    failed = [r for r in records if r["status"] == "ERROR" or (r.get("validation") or {}).get("ok") is False]
    if grid is not None:
        return 1 if failed or grid_checks(records) else 0
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
