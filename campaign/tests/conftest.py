import json
import sys
from pathlib import Path

import pytest

CAMPAIGN = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CAMPAIGN))

from campaign import paths  # noqa: E402,F401


def base_data(name: str) -> dict:
    return json.loads((paths.SALBP / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def jackson() -> dict:
    return base_data("JACKSON")


def chain_instance(n: int = 5) -> dict:
    """A chain 1 -> 2 -> ... -> n: no pair of independent tasks."""
    tasks = [str(i) for i in range(1, n + 1)]
    return {"tau": {t: 2 for t in tasks}, "predecessors": {t: ([str(int(t) - 1)] if t != "1" else []) for t in tasks},
            "task_type": {t: "single" for t in tasks}}
