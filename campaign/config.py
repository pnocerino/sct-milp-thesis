"""@package campaign.config
@brief Settings of the campaign generator read from ``config/campaign.cfg`` (keys ``GEN_*``).

@details The file is the one of the CLI tools (``KEY=VALUE`` per line, ``#`` comments, no quotes); the .cmd scripts
read every key, the ``GEN_*`` keys are only used here. A missing key takes the default of ``GeneratorConfig``.

| key                              | meaning                                                                    | default |
|----------------------------------|----------------------------------------------------------------------------|---------|
| GEN_MAX_STATES                   | check 2: uncontrolled states <= this                                       | 200000  |
| GEN_MIN_GAP                      | check 6: V1 optimum - CP >= this                                           | 2       |
| GEN_MIN_CHOICE_GAP               | check 6, family mixed: V1 optimum - CP_H >= this                           | 2       |
| GEN_CHECK6_WORK_LIMIT            | check 6: WorkLimit of V1 (Threads 1, no TimeLimit); not optimal -> hard     | 800     |
| GEN_HARD_POLICY                  | final selection: keep | exclude the hard instances                         | keep    |
| GEN_MAX_HARD_FRACTION            | final selection: hard instances <= this fraction of the selected ones      | 0.1     |
| GEN_MIXED_FORCED_MAX_DELAY       | mixed: forced pattern preferred with implied bound <= CP + this             | 0       |
| GEN_MIXED_FORCED_SLACK_QUANTILE  | mixed: among those, tasks with min slack >= this quantile of the slacks     | 0.5     |
| GEN_BDD_ALGORITHM                | BDD synthesis of Supremica: MONOLITHICBDD or PARTITIONBDD                   | MONOLITHICBDD |
| GEN_BDD_TIMEOUT                  | seconds per BDD synthesis (one JVM run)                                     | 600     |

``BDD_JAVA_XMX`` (heap of the JVM of the BDD scripts, default 2g) is read by ``sct_milp.supremica_bdd``.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from . import paths

HARD_POLICIES = ("keep", "exclude")


def read_cfg(path: Path = paths.CONFIG) -> dict[str, str]:
    out: dict[str, str] = {}
    path = Path(path)
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


@dataclasses.dataclass(frozen=True)
class GeneratorConfig:
    max_states: int = 200_000
    min_gap: float = 2.0
    min_choice_gap: float = 2.0
    check6_work_limit: float = 800.0
    hard_policy: str = "keep"
    max_hard_fraction: float = 0.1
    mixed_forced_max_delay: float = 0.0
    mixed_forced_slack_quantile: float = 0.5
    bdd_algorithm: str = "MONOLITHICBDD"
    bdd_timeout: float = 600.0

    @classmethod
    def from_cfg(cls, path: Path = paths.CONFIG) -> "GeneratorConfig":
        cfg = read_cfg(path)
        kw = {}
        for f in dataclasses.fields(cls):
            key = "GEN_" + f.name.upper()
            if key in cfg:
                kw[f.name] = cfg[key] if f.type in ("str", str) else type(f.default)(float(cfg[key]))
        c = cls(**kw)
        if c.bdd_algorithm not in ("MONOLITHICBDD", "PARTITIONBDD"):
            raise ValueError(f"GEN_BDD_ALGORITHM: expected MONOLITHICBDD or PARTITIONBDD, found {c.bdd_algorithm!r}")
        if c.hard_policy not in HARD_POLICIES:
            raise ValueError(f"GEN_HARD_POLICY: expected one of {HARD_POLICIES}, found {c.hard_policy!r}")
        if not 0.0 <= c.mixed_forced_slack_quantile <= 1.0 or not 0.0 <= c.max_hard_fraction <= 1.0:
            raise ValueError("GEN_MIXED_FORCED_SLACK_QUANTILE and GEN_MAX_HARD_FRACTION must be in [0, 1]")
        return c

    def mixed_policy(self) -> dict:
        return {"max_delay": self.mixed_forced_max_delay, "slack_quantile": self.mixed_forced_slack_quantile}

    def acceptance(self, family: str) -> dict:
        """Thresholds of check 6 for a family (stored in the candidate record and used by campaign.milp)."""
        return {"min_gap": self.min_gap, "min_choice_gap": self.min_choice_gap if family == "mixed" else None}
