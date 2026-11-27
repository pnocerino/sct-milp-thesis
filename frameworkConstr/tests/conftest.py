import json
import sys
from pathlib import Path

import pytest

FRAMEWORK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FRAMEWORK))

from constraints import InstanceInfo  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
MERTENS_1_JSON = DATA / "MERTENS_1.json"


@pytest.fixture(scope="session")
def mertens():
    """MERTENS_1: precedences 1->2, 1->4, 2->3, 2->5, 5->6, 4->7; task 8 cyclic ("cycle" in the JSON)."""
    return InstanceInfo.from_json_data(json.loads(MERTENS_1_JSON.read_text(encoding="utf-8")))
