"""@package constraints.instance
@brief Task data of an instance JSON needed by the constraint language (spec §1, §4).

@details The JSON is the pipeline format ``{"tau", "predecessors", "task_type"}``. The values of
``task_type`` are normalised as in ``sct_milp.io_instance``: "cyclic" and "cycle" both mean a cyclic task.
"""

from __future__ import annotations

from dataclasses import dataclass

# Same normalisation as sct_milp.io_instance.TASK_TYPES; any other value is an error.
TASK_TYPES = {"single": "single", "cyclic": "cyclic", "cycle": "cyclic"}


def normalise_task_type(task: str, value: str) -> str:
    """Return "single" or "cyclic"; ``ValueError`` on any other value."""
    if value not in TASK_TYPES:
        raise ValueError(f"task '{task}' has task_type {value!r}; expected one of {sorted(TASK_TYPES)}")
    return TASK_TYPES[value]


@dataclass
class InstanceInfo:
    """Tasks, task types and precedence graph of one instance."""
    tasks: tuple[str, ...]                   # task ids in the order of ``tau``
    task_type: dict[str, str]                # task id -> "single" | "cyclic"
    successors: dict[str, set[str]]          # direct successors, single-execution tasks only

    @classmethod
    def from_json_data(cls, data: dict) -> "InstanceInfo":
        tasks = tuple(str(t) for t in data["tau"])
        raw_types = data.get("task_type", {})
        task_type = {t: normalise_task_type(t, raw_types.get(t, "single")) for t in tasks}
        successors: dict[str, set[str]] = {t: set() for t in tasks}
        for succ, preds in data["predecessors"].items():
            succ = str(succ)
            for pred in map(str, preds):
                # Cyclic tasks are not part of the static precedence graph (as in the .wmod generator).
                if task_type.get(succ) == "single" and task_type.get(pred) == "single":
                    successors[pred].add(succ)
        return cls(tasks=tasks, task_type=task_type, successors=successors)

    def exists(self, task: str) -> bool:
        return task in self.task_type

    def is_cyclic(self, task: str) -> bool:
        return self.task_type[task] == "cyclic"

    def reachable(self, i: str, j: str) -> bool:
        """True iff there is a non-empty path i -> ... -> j in the precedence graph."""
        seen: set[str] = set()
        stack = list(self.successors.get(i, ()))
        while stack:
            k = stack.pop()
            if k == j:
                return True
            if k not in seen:
                seen.add(k)
                stack.extend(self.successors.get(k, ()))
        return False
