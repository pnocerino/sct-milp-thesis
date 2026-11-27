"""@package campaign.paths
@brief Folders of CAMPAIGN and the import path of the packages it uses (sct_milp, constraint framework, CLI tools).
"""

from __future__ import annotations

import sys
from pathlib import Path

CAMPAIGN = Path(__file__).resolve().parent.parent
PYTHON_CODE = CAMPAIGN / "pythonCode"
FRAMEWORK = CAMPAIGN / "frameworkConstr"
TOOLS = CAMPAIGN / "tools" / "guards_cli"
SALBP = CAMPAIGN / "instances" / "salbp"
CONFIG = CAMPAIGN / "config" / "campaign.cfg"
DEFAULT_GEN = CAMPAIGN / "GEN"

for _p in (PYTHON_CODE, FRAMEWORK, TOOLS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
