"""@package constraints
@brief Constraint language and specification generator (constraint_language_spec.md, version 1).

Modules:
- ``language``: syntax (§2), parser with line numbers;
- ``checks``: admissibility checks (§4.2, §4.3);
- ``translate``: translation into SPEC automata (§5);
- ``verify``: check of the generated automata (§4.4);
- ``framework``: ``build_specs`` (all of the above) and the report (§6.1).

The ``.wmod`` is written by ``automationSupremica.py`` with its own XML functions.
"""

from .checks import ACCEPTED, REJECTED, ROBUSTNESS
from .framework import ConstraintError, ConstraintReport, build_specs, build_specs_from_file
from .instance import TASK_TYPES, InstanceInfo, normalise_task_type
from .language import ConstraintSyntaxError, parse_constraints
from .translate import Automaton, Edge
