"""@package sct_milp.validator
@brief Independent solution check (SPEC §9, report §10.2 item 1).

@details Replays the sequence of occupied steps on the automata. It uses only the automata, the tasks
and the guards, never model variables or Gurobi.
"""

from __future__ import annotations

from .model_types import ForbiddenConjunction, System


def _holds(conj: ForbiddenConjunction, state: dict[str, str]) -> bool:
    return all((state[lit.automaton] == lit.state) == lit.positive for lit in conj.literals)


def validate(system: System,
             conjunctions: list[ForbiddenConjunction] | None,
             steps: list[tuple[int, str, float]],
             tol: float = 1e-6,
             makespan: float | None = None) -> list[str]:
    """
    @brief Check a solution; an empty list means it is valid.
    @param system Automata and tasks.
    @param tol Absolute tolerance on times and durations.
    @param conjunctions Forbidden conjunctions to check (None: variant without guards).
    @param steps Occupied steps (k, event, time) in step order.
    @param makespan If given, it must equal the time of the last step (0 if there are no steps).
    """
    errors: list[str] = []
    automata = system.automata
    edge_of = {m: {(e.src, e.event): e for e in a.edges} for m, a in automata.items()}
    sharing = {sigma: [m for m, a in automata.items() if sigma in a.alphabet] for sigma in system.events}
    start_of = {t.start: t for t in system.tasks.values()}
    done_of = {t.done: t for t in system.tasks.values()}
    guards_on: dict[tuple, list[ForbiddenConjunction]] = {}
    for c in conjunctions or []:
        guards_on.setdefault((c.automaton, c.edge), []).append(c)

    state = {m: a.initial for m, a in automata.items()}
    last_start: dict[str, float | None] = {j: None for j in system.tasks}
    running = {j: False for j in system.tasks}
    starts = {j: 0 for j in system.tasks}
    dones = {j: 0 for j in system.tasks}
    prev_time = 0.0

    for idx, (k, sigma, t) in enumerate(steps, start=1):
        if k != idx:
            errors.append(f"step index {k} at position {idx}: occupied steps must be 1..N without gaps")
        if sigma not in system.events:
            errors.append(f"step {k}: unknown event '{sigma}'")
            continue
        if t < -tol:
            errors.append(f"step {k}: negative time {t}")
        if t < prev_time - tol:
            errors.append(f"step {k}: time {t} is smaller than the previous time {prev_time}")

        moves = {}
        for m in sharing[sigma]:
            e = edge_of[m].get((state[m], sigma))
            if e is None:
                errors.append(f"step {k}: event '{sigma}' disabled in '{m}' (state '{state[m]}')")
                continue
            for c in guards_on.get((m, e), []):
                if _holds(c, state):
                    errors.append(f"step {k}: guard violated on edge {e} of '{m}' "
                                  f"(forbidden conjunction {[(l.automaton, l.state, l.positive) for l in c.literals]})")
            moves[m] = e.dst
        state.update(moves)

        if sigma in start_of:
            j = start_of[sigma].id
            if running[j]:
                errors.append(f"step {k}: '{sigma}' while task '{j}' is already running")
            running[j] = True
            last_start[j] = t
            starts[j] += 1
        elif sigma in done_of:
            task = done_of[sigma]
            j = task.id
            if not running[j]:
                errors.append(f"step {k}: '{sigma}' while task '{j}' is not running")
            elif abs(t - (last_start[j] + task.duration)) > tol:
                errors.append(f"step {k}: '{sigma}' at time {t}, expected {last_start[j] + task.duration} "
                              f"(start at {last_start[j]} + D = {task.duration})")
            running[j] = False
            dones[j] += 1
        prev_time = t

    for m, a in automata.items():
        if state[m] not in a.marked:
            errors.append(f"end: automaton '{m}' is in the non-marked state '{state[m]}'")
    for j, task in system.tasks.items():
        if running[j]:
            errors.append(f"end: task '{j}' is still running")
        if starts[j] != dones[j]:
            errors.append(f"end: task '{j}' has {starts[j]} starts and {dones[j]} completions")
        if starts[j] > task.R:
            errors.append(f"end: task '{j}' started {starts[j]} times, more than R_j = {task.R}")
    if makespan is not None:
        last = steps[-1][2] if steps else 0.0
        if abs(makespan - last) > tol:
            errors.append(f"end: makespan {makespan} differs from the time of the last step {last}")
    return errors
