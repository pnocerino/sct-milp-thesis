"""@package sct_milp.milp_model
@brief Step-indexed MILP: build, solve, extract (SPEC §6-§7, report §5).

@details Equation numbers ``(n)`` refer to the report. The builder contains no instance-specific logic.
Step-0 quantities (p^m_{q,0}, tau_0, lambda_{j,0}) are Python constants, not variables.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import gurobipy as gp
from gurobipy import GRB

from .model_types import Edge, ForbiddenConjunction, Solution, System, best_incumbent
from .preprocessing import precedence_arcs


@dataclass
class SolverConfig:
    time_limit: float | None = 3600.0  # None: no TimeLimit
    work_limit: float | None = None   # Gurobi WorkLimit (work units, deterministic); None: not set
    threads: int = 1
    seed: int = 0
    mip_gap: float = 0.0
    presolve: int = -1            # -1 default, 0 off
    cuts: int = -1                # -1 default, 0 off
    heuristics: float = 0.05      # Gurobi default; 0 off
    # Gurobi IntegralityFocus. With the default 0, x values within IntFeasTol of 0/1 multiplied by the
    # Big-M H leave residuals of ~1e-5 in the times, and the validator rejects the solution (seen on JACKSON).
    integrality_focus: int = 1
    binary_pz: bool = False       # debug option: declare p and z binary
    output_flag: int = 1
    log_file: str | None = None
    max_dnf_terms: int | None = None   # None: V2_MAX_DNF_TERMS of config/campaign.cfg (io_guards, default 1000)
    compute_presolved_size: bool = False   # size of the presolved model (on a copy, expensive)
    # Valid inequalities on the single-execution times (STR_prec, STR_cmax). False: the model is unchanged.
    strengthen: bool = False
    # Optional text file of derived time inequalities (DER_<line>), see load_derived. None: none.
    derived_file: str | None = None


@dataclass
class ModelHandle:
    model: gp.Model
    env: gp.Env
    system: System
    conjunctions: list[ForbiddenConjunction] | None
    cfg: SolverConfig
    x: dict = field(default_factory=dict)      # x[sigma, k]
    z: dict = field(default_factory=dict)      # z[m, e, k]
    p: dict = field(default_factory=dict)      # p[m, q, k], k >= 1
    tau: dict = field(default_factory=dict)    # tau[k], k >= 1
    lam: dict = field(default_factory=dict)    # lam[j, k], k >= 1 (general form only)
    ts: dict = field(default_factory=dict)     # ts[j] (single-execution form only)
    td: dict = field(default_factory=dict)     # td[j] (single-execution form only)
    derived: list = field(default_factory=list)   # in-memory derived inequalities (V4)


STATUS_NAMES = {
    GRB.LOADED: "LOADED", GRB.OPTIMAL: "OPTIMAL", GRB.INFEASIBLE: "INFEASIBLE",
    GRB.INF_OR_UNBD: "INF_OR_UNBD", GRB.UNBOUNDED: "UNBOUNDED", GRB.CUTOFF: "CUTOFF",
    GRB.ITERATION_LIMIT: "ITERATION_LIMIT", GRB.NODE_LIMIT: "NODE_LIMIT", GRB.TIME_LIMIT: "TIME_LIMIT",
    GRB.SOLUTION_LIMIT: "SOLUTION_LIMIT", GRB.INTERRUPTED: "INTERRUPTED", GRB.NUMERIC: "NUMERIC",
    GRB.SUBOPTIMAL: "SUBOPTIMAL", GRB.WORK_LIMIT: "WORK_LIMIT", GRB.MEM_LIMIT: "MEM_LIMIT",
}


def _e(e: Edge) -> str:
    return f"{e.src},{e.event},{e.dst}"


DERIVED_RE = re.compile(r"^start\s+(\S+)\s*>=\s*(start|done)\s+(\S+)$")


def load_derived(path: str) -> list[tuple[int, str, str, str]]:
    """
    @brief Read a file of derived time inequalities, one per line, ``#`` starts a comment:
           ``start A >= done B`` (ts[A] >= td[B]) or ``start A >= start B`` (ts[A] >= ts[B]).
    @return (line number, A, "start" | "done", B) per inequality; a malformed line raises ``ValueError``.
    """
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            match = DERIVED_RE.match(line)
            if match is None:
                raise ValueError(f"'{path}', line {lineno}: expected 'start A >= done B' or 'start A >= start B', "
                                 f"found {raw.strip()!r}")
            out.append((lineno, match.group(1), match.group(2), match.group(3)))
    return out


def _apply_params(model: gp.Model, cfg: SolverConfig) -> None:
    if cfg.time_limit is not None:
        model.Params.TimeLimit = cfg.time_limit
    if cfg.work_limit is not None:
        model.Params.WorkLimit = cfg.work_limit
    model.Params.Threads = cfg.threads
    model.Params.Seed = cfg.seed
    model.Params.MIPGap = cfg.mip_gap
    model.Params.Presolve = cfg.presolve
    model.Params.Cuts = cfg.cuts
    model.Params.Heuristics = cfg.heuristics
    model.Params.IntegralityFocus = cfg.integrality_focus
    if cfg.log_file is not None:
        model.Params.LogFile = cfg.log_file


def build_model(system: System, conjunctions: list[ForbiddenConjunction] | None,
                cfg: SolverConfig, derived: list[tuple[str, str, str]] | None = None) -> ModelHandle:
    """
    @brief Build the MILP (1)-(14), plus (15)-(16) if ``conjunctions`` is not None.
    @param system Automata, tasks and parameters L, H from the pre-processing.
    @param conjunctions Forbidden conjunctions from the guards; None builds the variant without guards.
    @param cfg Solver configuration.
    @param derived Derived time inequalities (A, "start" | "done", B) computed in memory (variant V4,
           ``sct_milp.derive``), added as ``DER_auto_<n>`` like the ones of ``cfg.derived_file``.
    @return Handle with the Gurobi model and the variable dictionaries.
    """
    env = gp.Env(empty=True)
    env.setParam("OutputFlag", cfg.output_flag)
    env.start()
    model = gp.Model("step_indexed_sct", env=env)
    _apply_params(model, cfg)
    h = ModelHandle(model=model, env=env, system=system, conjunctions=conjunctions, cfg=cfg)

    automata, tasks = system.automata, system.tasks
    L, H = system.L, system.H
    K = range(1, L + 1)
    events = sorted(system.events)
    pz_type = GRB.BINARY if cfg.binary_pz else GRB.CONTINUOUS

    # --- Index maps ---
    edges_by_event = {m: {s: [e for e in a.edges if e.event == s] for s in a.alphabet} for m, a in automata.items()}
    in_edges = {m: {q: [e for e in a.edges if e.dst == q and e.src != q] for q in a.states}
                for m, a in automata.items()}
    out_edges = {m: {q: [e for e in a.edges if e.src == q and e.dst != q] for q in a.states}
                 for m, a in automata.items()}

    # --- Variables (SPEC §6.1) ---
    for k in K:
        for s in events:
            h.x[s, k] = model.addVar(vtype=GRB.BINARY, name=f"x[{s}][{k}]")
        h.tau[k] = model.addVar(lb=0.0, ub=H, name=f"tau[{k}]")
    for m, a in automata.items():
        for k in K:
            for e in a.edges:
                h.z[m, e, k] = model.addVar(lb=0.0, ub=1.0, vtype=pz_type, name=f"z[{m}][{_e(e)}][{k}]")
            for q in sorted(a.states):
                h.p[m, q, k] = model.addVar(lb=0.0, ub=1.0, vtype=pz_type, name=f"p[{m}][{q}][{k}]")
    for j, t in tasks.items():
        if t.simple_form:
            h.ts[j] = model.addVar(lb=0.0, ub=H, name=f"ts[{j}]")
            h.td[j] = model.addVar(lb=0.0, ub=H, name=f"td[{j}]")
        else:
            for k in K:
                h.lam[j, k] = model.addVar(lb=0.0, ub=H, name=f"lam[{j}][{k}]")

    def p(m: str, q: str, k: int):
        """p^m_{q,k}; for k = 0 the constant of (4)."""
        if k == 0:
            return 1.0 if q == automata[m].initial else 0.0
        return h.p[m, q, k]

    def tau(k: int):
        return 0.0 if k == 0 else h.tau[k]

    def lam(j: str, k: int):
        return 0.0 if k == 0 else h.lam[j, k]

    n_events = {k: gp.quicksum(h.x[s, k] for s in events) for k in K}

    # --- (1) Objective ---
    model.setObjective(h.tau[L], GRB.MINIMIZE)

    # --- (2)-(3) Event sequence ---
    for k in K:
        model.addConstr(n_events[k] <= 1, name=f"(2)one_event[{k}]")
    for k in range(1, L):
        model.addConstr(n_events[k + 1] <= n_events[k], name=f"(3)no_gaps[{k}]")

    # --- (5)-(7) Automata dynamics; (4) is encoded by the constants p(m, q, 0) ---
    for m, a in automata.items():
        for k in K:
            for s in sorted(a.alphabet):
                # Blocked event (no edge labelled s in m): this gives x[s, k] == 0.
                model.addConstr(gp.quicksum(h.z[m, e, k] for e in edges_by_event[m][s]) == h.x[s, k],
                                name=f"(5)sync[{m}][{s}][{k}]")
            for e in a.edges:
                model.addConstr(h.z[m, e, k] <= p(m, e.src, k - 1), name=f"(6)enabled[{m}][{_e(e)}][{k}]")
            for q in sorted(a.states):
                model.addConstr(h.p[m, q, k] == p(m, q, k - 1)
                                + gp.quicksum(h.z[m, e, k] for e in in_edges[m][q])
                                - gp.quicksum(h.z[m, e, k] for e in out_edges[m][q]),
                                name=f"(7)state[{m}][{q}][{k}]")

    # --- (8) Completion ---
    for m, a in automata.items():
        model.addConstr(gp.quicksum(h.p[m, q, L] for q in sorted(a.marked)) == 1, name=f"(8)marked[{m}]")

    # --- (9) Task completion ---
    for j, t in tasks.items():
        n_starts = gp.quicksum(h.x[t.start, k] for k in K)
        model.addConstr(n_starts == gp.quicksum(h.x[t.done, k] for k in K), name=f"(9)complete[{j}]")
        model.addConstr(n_starts <= t.R, name=f"(9)repetitions[{j}]")

    # --- (10) Time ---
    for k in K:
        model.addConstr(h.tau[k] >= tau(k - 1), name=f"(10)time_order[{k}]")

    # --- (11)-(13) Durations, general form (SPEC §6.3) ---
    for j, t in tasks.items():
        if t.simple_form:
            continue
        for k in K:
            xs, xd = h.x[t.start, k], h.x[t.done, k]
            model.addConstr(h.lam[j, k] >= h.tau[k] - H * (1 - xs), name=f"(11)lam_lb[{j}][{k}]")
            model.addConstr(h.lam[j, k] <= h.tau[k] + H * (1 - xs), name=f"(11)lam_ub[{j}][{k}]")
            model.addConstr(h.lam[j, k] >= lam(j, k - 1) - H * xs, name=f"(12)lam_keep_lb[{j}][{k}]")
            model.addConstr(h.lam[j, k] <= lam(j, k - 1) + H * xs, name=f"(12)lam_keep_ub[{j}][{k}]")
            model.addConstr(h.tau[k] >= lam(j, k - 1) + t.duration - H * (1 - xd), name=f"(13)dur_lb[{j}][{k}]")
            model.addConstr(h.tau[k] <= lam(j, k - 1) + t.duration + H * (1 - xd), name=f"(13)dur_ub[{j}][{k}]")

    # --- Durations, single-execution form (report §5.8, SPEC §6.4) ---
    for j, t in tasks.items():
        if not t.simple_form:
            continue
        for s, tv in ((t.start, h.ts[j]), (t.done, h.td[j])):
            for k in K:
                model.addConstr(tv >= h.tau[k] - H * (1 - h.x[s, k]), name=f"(5.8)t_lb[{s}][{k}]")
                model.addConstr(tv <= h.tau[k] + H * (1 - h.x[s, k]), name=f"(5.8)t_ub[{s}][{k}]")
        model.addConstr(h.td[j] == h.ts[j] + t.duration, name=f"(5.8)dur[{j}]")

    # --- Strengthening: valid inequalities on the single-execution times (only with cfg.strengthen) ---
    # Every feasible schedule fires done_i before start_j for an arc (i, j) of the prec_T{i}_T{j} components,
    # and tau is non-decreasing, so ts[j] >= td[i]; every single task ends by tau[L].
    if cfg.strengthen:
        for i, j in precedence_arcs(automata):
            if tasks[i].simple_form and tasks[j].simple_form:
                model.addConstr(h.ts[j] >= h.td[i], name=f"STR_prec[{i}][{j}]")
        for j in h.td:
            model.addConstr(h.tau[L] >= h.td[j], name=f"STR_cmax[{j}]")

    # --- Derived time inequalities from cfg.derived_file and from ``derived`` (no Big-M) ---
    sources = []
    if cfg.derived_file is not None:
        sources += [(f"'{cfg.derived_file}', line {lineno}", f"DER_{lineno}", a, kind, b)
                    for lineno, a, kind, b in load_derived(cfg.derived_file)]
    sources += [(f"derived inequality {n}", f"DER_auto_{n}", a, kind, b)
                for n, (a, kind, b) in enumerate(derived or [], start=1)]
    for where, name, a, kind, b in sources:
        for j in (a, b):
            if j not in tasks or not tasks[j].simple_form:
                raise ValueError(f"{where}: task '{j}' is not a single-execution task (simple_form) of the model")
        rhs = h.td[b] if kind == "done" else h.ts[b]
        model.addConstr(h.ts[a] >= rhs, name=name)

    # --- (14) Horizon ---
    model.addConstr(h.tau[L] <= H, name="(14)horizon")

    # --- (15)-(16) Guards ---
    if conjunctions is not None:
        for c_idx, c in enumerate(conjunctions):
            if (c.automaton, c.edge, 1) not in h.z:
                raise ValueError(f"guard {c_idx}: edge {c.edge} does not exist in automaton '{c.automaton}'")
            for lit in c.literals:
                if lit.automaton not in automata or lit.state not in automata[lit.automaton].states:
                    raise ValueError(f"guard {c_idx}: unknown literal {lit}")
            tag = "(16)forbidden" if not c.literals else "(15)guard"
            for k in K:
                lhs = h.z[c.automaton, c.edge, k]
                for lit in c.literals:
                    pv = p(lit.automaton, lit.state, k - 1)
                    lhs = lhs + (pv if lit.positive else 1 - pv)
                model.addConstr(lhs <= len(c.literals), name=f"{tag}[{c_idx}][{c.automaton}][{_e(c.edge)}][{k}]")

    model.update()
    h.derived = list(derived or [])
    return h


def _attr(model: gp.Model, name: str) -> Any:
    try:
        return model.getAttr(name)
    except (gp.GurobiError, AttributeError):
        return None


TRAJECTORY_STEP_S = 60.0


def _root_callback(model: gp.Model, where: int) -> None:
    """Record the bound at the root node (first value: root LP relaxation; last value: after root cuts), the last
    bound seen while the search is at the root (also when the root node does not end) and every new incumbent
    (runtime, Work, objective), and the trajectory of bound and incumbent: a point [runtime, Work, bound, incumbent,
    nodes] when the bound or the incumbent changes, at least every TRAJECTORY_STEP_S seconds.
    Reads only: nothing here acts on the search."""
    if where == GRB.Callback.MIPNODE and model.cbGet(GRB.Callback.MIPNODE_NODCNT) == 0:
        if model.cbGet(GRB.Callback.MIPNODE_STATUS) == GRB.OPTIMAL:
            model._root_bounds.append(model.cbGet(GRB.Callback.MIPNODE_OBJBND))
    elif where == GRB.Callback.MIP:
        nodes = model.cbGet(GRB.Callback.MIP_NODCNT)
        bound = model.cbGet(GRB.Callback.MIP_OBJBND)
        if nodes == 0:
            model._root_last_bound = bound
        t, best = model.cbGet(GRB.Callback.RUNTIME), model.cbGet(GRB.Callback.MIP_OBJBST)
        last = model._trajectory[-1] if model._trajectory else None
        if last is None or t >= last[0] + TRAJECTORY_STEP_S or abs(bound - last[2]) > 1e-9 or best != last[3]:
            model._trajectory.append([t, model.cbGet(GRB.Callback.WORK), bound, best, nodes])
    elif where == GRB.Callback.MIPSOL:
        model._incumbents.append([model.cbGet(GRB.Callback.RUNTIME), model.cbGet(GRB.Callback.WORK),
                                  model.cbGet(GRB.Callback.MIPSOL_OBJ)])


def lp_relaxation(model: gp.Model) -> dict:
    """LP relaxation of the model as built, on a separate copy, ALWAYS with the default presolve (the value does not
    depend on the presolve or the seed of the MIP) and without WorkLimit: {lp_status, lp_bound, lp_s}."""
    t0 = time.perf_counter()
    model.update()
    copy = model.copy()
    relaxed = copy.relax()
    relaxed.Params.OutputFlag = 0
    relaxed.Params.Presolve = -1
    relaxed.Params.WorkLimit = GRB.INFINITY   # the work limit is for the MIP, not for this measurement
    relaxed.optimize()
    out = {"lp_status": STATUS_NAMES.get(relaxed.Status, f"STATUS_{relaxed.Status}"),
           "lp_bound": relaxed.ObjVal if relaxed.Status == GRB.OPTIMAL else None}
    relaxed.dispose()
    copy.dispose()
    out["lp_s"] = time.perf_counter() - t0
    return out


def solve(h: ModelHandle, lp: dict | None = None) -> Solution:
    """@brief Optimize the model and extract the solution and the statistics (SPEC §7).
    @param lp An ``lp_relaxation`` result computed before for the same model (same instance and variant): it is
           recorded and the relaxation is not solved again. None: it is computed here."""
    model, system = h.model, h.system
    L = system.L
    stats: dict[str, Any] = {
        "num_vars": model.NumVars,
        "num_bin_vars": model.NumBinVars,
        "num_constrs": model.NumConstrs,
        "L": L,
        "H": system.H,
        "R": {j: t.R for j, t in system.tasks.items()},
        "guards": h.conjunctions is not None,
        "num_forbidden_edges": sum(1 for c in h.conjunctions or [] if not c.literals),
        "num_conditional_conjunctions": sum(1 for c in h.conjunctions or [] if c.literals),
        "config": asdict(h.cfg),
        "strengthen": h.cfg.strengthen,
        "num_str_constrs": sum(1 for c in model.getConstrs() if c.ConstrName.startswith("STR_")),
        "num_derived_constrs": sum(1 for c in model.getConstrs() if c.ConstrName.startswith("DER_")),
        "derived_config": " + ".join(([Path(h.cfg.derived_file).name] if h.cfg.derived_file else [])
                                     + (["auto"] if h.derived else [])) or "none",
    }
    # LP relaxation of the model as built, solved once per (instance, variant) when the caller passes it back.
    if lp is not None and any(lp.get(k) is not None and lp[k] != stats[k]
                              for k in ("num_vars", "num_bin_vars", "num_constrs")):
        lp = None                                   # computed for another model: solved again here
    relaxation = lp if lp is not None else lp_relaxation(model)
    stats["lp_status"], stats["lp_bound"] = relaxation["lp_status"], relaxation["lp_bound"]
    stats["lp_source"] = "shared" if lp is not None else "this run"
    stats["lp_s"] = 0.0 if lp is not None else relaxation["lp_s"]       # time spent on the LP in this run
    stats["lp_once_s"] = relaxation.get("lp_s")                        # time of the one computation
    if h.cfg.compute_presolved_size:
        presolved = model.copy().presolve()
        stats["presolved_num_vars"] = presolved.NumVars
        stats["presolved_num_bin_vars"] = presolved.NumBinVars
        stats["presolved_num_constrs"] = presolved.NumConstrs
        presolved.dispose()

    model._root_bounds = []
    model._root_last_bound = None
    model._incumbents = []
    model._trajectory = []
    t_mip = time.perf_counter()
    model.optimize(_root_callback)
    stats["mip_s"] = time.perf_counter() - t_mip
    model._trajectory.append([model.Runtime, _attr(model, "Work"), _attr(model, "ObjBound"),
                              _attr(model, "ObjVal") if model.SolCount > 0 else None, _attr(model, "NodeCount")])

    status = STATUS_NAMES.get(model.Status, f"STATUS_{model.Status}")
    stats.update({
        "status": status,
        "obj": _attr(model, "ObjVal"),
        "obj_bound": _attr(model, "ObjBound"),
        "mip_gap": _attr(model, "MIPGap"),
        "node_count": _attr(model, "NodeCount"),
        "simplex_iters": _attr(model, "IterCount"),
        "runtime": model.Runtime,
        "root_relaxation_bound": model._root_bounds[0] if model._root_bounds else None,
        "root_bound_after_cuts": model._root_bounds[-1] if model._root_bounds else None,
        "root_bound_last": model._root_last_bound,
        "incumbents": model._incumbents,             # [runtime s, Work, objective] of every new incumbent
        # [runtime s, Work, bound, incumbent (None: no solution yet), nodes]; the last point is the end of the run
        "trajectory": [[p[0], p[1], p[2], None if p[3] is None or p[3] >= GRB.INFINITY else p[3], p[4]]
                       for p in model._trajectory],
    })
    first, best = (model._incumbents[0], best_incumbent(model._incumbents)) if model._incumbents else ([None] * 3, [None] * 3)
    stats.update(first_sol_time_s=first[0], first_sol_work=first[1], first_sol_obj=first[2],
                 best_sol_time_s=best[0], best_sol_work=best[1],
                 abs_gap=stats["obj"] - stats["obj_bound"] if stats["obj"] is not None and stats["obj_bound"] is not None else None)

    steps: list[tuple[int, str, float]] = []
    makespan = None
    if model.SolCount > 0:
        events = sorted(system.events)
        last_occupied = 0
        for k in range(1, L + 1):
            fired = [s for s in events if h.x[s, k].X > 0.5]
            assert len(fired) <= 1, f"step {k}: several events {fired}"
            if fired:
                assert last_occupied == k - 1, f"step {k} occupied after empty step {last_occupied + 1}"
                last_occupied = k
                steps.append((k, fired[0], h.tau[k].X))
        makespan = h.tau[L].X
    elif model.Status in (GRB.INFEASIBLE, GRB.INF_OR_UNBD):
        model.computeIIS()
        stats["iis"] = [c.ConstrName for c in model.getConstrs() if c.IISConstr]

    return Solution(status=status, makespan=makespan, steps=steps, stats=stats)


def dispose(h: ModelHandle) -> None:
    """Free the Gurobi model and environment."""
    h.model.dispose()
    h.env.dispose()
