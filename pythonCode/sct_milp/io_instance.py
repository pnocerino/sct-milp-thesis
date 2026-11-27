"""@package sct_milp.io_instance
@brief Dataset instances: discovery, file roles, JSON task data, consistency checks (SPEC_batch §1-§3).

@details An instance is a sub-folder ``<root>/NAME`` whose files are matched by exact name:

    NAME.json                     required   task data (tau, predecessors, task_type)
    NAME.wmod                     required   plants + specifications (V1, V2)
    NAME.xls                      optional   guards of the monolithic BDD synthesis (V2)
    NAME_comp.wmod                optional   plants + specifications + compositional supervisors (V3)
    NAME_synthesis_log.txt        optional   Supremica log of the monolithic synthesis
    NAME_comp_synthesis_log.txt   optional   Supremica log of the compositional synthesis

Any other ``.wmod``, ``.xls`` or ``.json`` file makes the roles ambiguous and the instance is an error.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from pathlib import Path

from .io_wmod import compare_components, parse_wmod
from .model_types import Automaton, System
from .preprocessing import BENCHMARK_KEYS, EVENT_RE, load_durations, precedence_arcs

ROLE_EXTENSIONS = (".wmod", ".xls", ".json")
# Values of ``task_type``: SPEC_batch §2.1 names "cyclic"; the pipeline JSON files of the dataset
# write "cycle". Both mean a cyclic task; any other value is an error.
TASK_TYPES = {"single": "single", "cyclic": "cyclic", "cycle": "cyclic"}
SUPERVISOR_PREFIX = "SUP_"


@dataclass
class InstanceFiles:
    name: str
    folder: Path
    json: Path | None
    wmod: Path | None
    guards: Path | None
    comp_wmod: Path | None
    synth_log: Path | None
    comp_synth_log: Path | None
    error: str | None = None      # file layout error (§1); the instance gets status ERROR


@dataclass
class TaskData:
    """Content of ``NAME.json``; ``task_type`` values are normalised to "single" / "cyclic"."""
    durations: dict[str, float]
    predecessors: dict[str, list[str]]
    task_type: dict[str, str]

    @property
    def n_tasks(self) -> int:
        return len(self.durations)

    @property
    def n_salbp_tasks(self) -> int:
        return sum(1 for t in self.task_type.values() if t == "single")


@dataclass
class CompModel:
    """Automata of ``NAME_comp.wmod`` after the renaming of §3.4."""
    automata: dict[str, Automaton]
    renaming: dict[str, str]                                  # new name -> original name
    additional: list[dict] = field(default_factory=list)     # components not in NAME.wmod


# --------------------------------------------------------------------------- discovery (§1)

def _instance_files(folder: Path) -> InstanceFiles:
    name = folder.name
    roles = {
        f"{name}.json": "json",
        f"{name}.wmod": "wmod",
        f"{name}.xls": "guards",
        f"{name}_comp.wmod": "comp_wmod",
        f"{name}_synthesis_log.txt": "synth_log",
        f"{name}_comp_synthesis_log.txt": "comp_synth_log",
    }
    found: dict[str, Path] = {}
    unexpected: list[str] = []
    for f in folder.iterdir():
        if not f.is_file():
            continue
        if f.name in roles:
            found[roles[f.name]] = f
        elif f.suffix.lower() in ROLE_EXTENSIONS:
            unexpected.append(f.name)

    errors = [f"required file '{name}{ext}' not found" for role, ext in (("json", ".json"), ("wmod", ".wmod"))
              if role not in found]
    if unexpected:
        errors.append(f"unexpected files {sorted(unexpected)}: their role is ambiguous "
                      f"(accepted names: {sorted(n for n in roles if not n.endswith('.txt'))})")
    return InstanceFiles(name=name, folder=folder,
                         json=found.get("json"), wmod=found.get("wmod"), guards=found.get("guards"),
                         comp_wmod=found.get("comp_wmod"), synth_log=found.get("synth_log"),
                         comp_synth_log=found.get("comp_synth_log"),
                         error="; ".join(errors) if errors else None)


def discover_instances(root: Path) -> list[InstanceFiles]:
    """
    @brief One InstanceFiles per sub-folder of ``root``, sorted by name.
    @details Hidden folders and folders starting with ``__`` (e.g. ``__pycache__``) are skipped.
             Layout errors do not raise: they are stored in ``InstanceFiles.error``.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"dataset root '{root}' is not a directory")
    folders = [p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "__"))]
    return [_instance_files(p) for p in sorted(folders, key=lambda p: p.name)]


# --------------------------------------------------------------------------- JSON (§2.1)

def _task_id(value, where: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{where}: task id {value!r} is neither an integer nor a string")
    return str(value)


def load_task_data(path: Path) -> TaskData:
    """Read ``NAME.json`` (pipeline format ``{"tau", "predecessors", "task_type"}``); malformed input raises."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or set(data) != BENCHMARK_KEYS:
        found = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise ValueError(f"'{path}': expected exactly the keys {sorted(BENCHMARK_KEYS)}, found {found}")
    durations = load_durations(str(path))

    raw_types = data["task_type"]
    if not isinstance(raw_types, dict):
        raise ValueError(f"'{path}': 'task_type' must be an object {{task id: type}}")
    task_type: dict[str, str] = {}
    for key, value in raw_types.items():
        if value not in TASK_TYPES:
            raise ValueError(f"'{path}': task '{key}' has task_type {value!r}; "
                             f"expected one of {sorted(TASK_TYPES)}")
        task_type[str(key)] = TASK_TYPES[value]
    if set(task_type) != set(durations):
        raise ValueError(f"'{path}': 'task_type' and 'tau' have different task ids "
                         f"(only in tau: {sorted(set(durations) - set(task_type))}, "
                         f"only in task_type: {sorted(set(task_type) - set(durations))})")

    raw_preds = data["predecessors"]
    if not isinstance(raw_preds, dict):
        raise ValueError(f"'{path}': 'predecessors' must be an object {{task id: [task ids]}}")
    predecessors: dict[str, list[str]] = {}
    for key, preds in raw_preds.items():
        where = f"'{path}', predecessors of task '{key}'"
        if str(key) not in durations:
            raise ValueError(f"{where}: task '{key}' is not in 'tau'")
        if not isinstance(preds, list):
            raise ValueError(f"{where}: expected a list, found {preds!r}")
        ids = [_task_id(p, where) for p in preds]
        for p in ids:
            if p not in durations:
                raise ValueError(f"{where}: predecessor '{p}' is not in 'tau'")
        predecessors[str(key)] = ids
    return TaskData(durations=durations, predecessors=predecessors, task_type=task_type)


# --------------------------------------------------------------------------- consistency checks (§3)

def check_plants(task_data: TaskData, automata: dict[str, Automaton]) -> dict[str, str]:
    """
    @brief §3.1, first part: every task of ``tau`` has one plant and every plant corresponds to a task.
    @return Task id -> plant name.
    """
    plant_of: dict[str, str] = {}
    for name, aut in automata.items():
        if aut.kind != "PLANT":
            continue
        ids = {m.group(2) for m in map(EVENT_RE.match, aut.alphabet) if m}
        j = next(iter(ids)) if len(ids) == 1 else None
        if j is None or aut.alphabet != {f"start_{j}", f"done_{j}"}:
            raise ValueError(f"plant '{name}' has alphabet {sorted(aut.alphabet)}, "
                             f"expected {{start_<id>, done_<id>}} of a single task")
        if j not in task_data.durations:
            raise ValueError(f"plant '{name}' (task '{j}') has no task in the JSON 'tau'")
        if j in plant_of:
            raise ValueError(f"task '{j}' has two plants: '{plant_of[j]}' and '{name}'")
        plant_of[j] = name
    missing = sorted(set(task_data.durations) - set(plant_of), key=lambda j: (len(j), j))
    if missing:
        raise ValueError(f"tasks {missing} of the JSON 'tau' have no plant in the .wmod")
    return plant_of


def check_task_types(task_data: TaskData, system: System) -> None:
    """§3.1, second part: ``task_type == "cyclic"`` iff the plant is repetitive."""
    errors = []
    for j, t in system.tasks.items():
        cyclic = task_data.task_type[j] == "cyclic"
        if cyclic != t.repetitive:
            errors.append(f"task '{j}': task_type is '{task_data.task_type[j]}' but plant '{t.plant}' is "
                          f"{'repetitive' if t.repetitive else 'not repetitive'}")
    if errors:
        raise ValueError("JSON task_type does not match the .wmod plants:\n  " + "\n  ".join(errors))


def check_precedences(task_data: TaskData, automata: dict[str, Automaton]) -> None:
    """§3.2: every pair p -> s of ``predecessors`` has a SPEC component ``prec_T{p}_T{s}``."""
    missing = []
    for s, preds in task_data.predecessors.items():
        for p in preds:
            name = f"prec_T{p}_T{s}"
            if name not in automata or automata[name].kind != "SPEC":
                missing.append(name)
    if missing:
        raise ValueError(f"precedences of the JSON without a SPEC component in the .wmod: {missing}")


def check_precedence_arcs(task_data: TaskData, automata: dict[str, Automaton]) -> None:
    """The arcs of the ``prec_T{i}_T{j}`` components (structure checked) are exactly the JSON ``predecessors``."""
    from_model = set(precedence_arcs(automata))
    from_json = {(p, s) for s, preds in task_data.predecessors.items() for p in preds}
    if from_model != from_json:
        raise ValueError(f"precedence arcs of the .wmod and of the JSON differ: "
                         f"only in the .wmod {sorted(from_model - from_json)}, "
                         f"only in the JSON {sorted(from_json - from_model)}")


def load_comp_automata(path: Path, base: dict[str, Automaton]) -> CompModel:
    """
    @brief Parse ``NAME_comp.wmod``, check it against the base module (§3.3) and rename the
           compositional supervisors to ``SUP_1``, ``SUP_2``, ... in order of appearance (§3.4).
    @details Base components are never renamed; additional components of another kind keep their name.
    """
    comp = parse_wmod(str(path))
    diffs = compare_components(base, comp)
    if diffs:
        raise ValueError(f"'{path}' does not contain the components of the base .wmod unchanged:\n  "
                         + "\n  ".join(diffs))

    automata: dict[str, Automaton] = {}
    renaming: dict[str, str] = {}
    additional: list[dict] = []
    for name, aut in comp.items():
        if name in base:
            automata[name] = aut
            continue
        if aut.kind == "SUPERVISOR":
            new = f"{SUPERVISOR_PREFIX}{len(renaming) + 1}"
            if new in comp:
                raise ValueError(f"'{path}': cannot rename supervisor '{name}' to '{new}', "
                                 f"a component with that name already exists")
            renaming[new] = name
            aut = dataclasses.replace(aut, name=new)
        automata[aut.name] = aut
        additional.append({"name": aut.name, "original_name": name, "kind": aut.kind,
                           "num_states": len(aut.states), "initial": aut.initial,
                           "marked": sorted(aut.marked), "num_edges": len(aut.edges)})
    return CompModel(automata=automata, renaming=renaming, additional=additional)
