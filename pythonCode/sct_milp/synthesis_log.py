"""@package sct_milp.synthesis_log
@brief Best-effort parsing of the Supremica synthesis logs (SPEC_batch §4).

@details Missing fields are ``None`` and never raise. The patterns match the monolithic BDD synthesis
output observed so far; the compositional log format is not known yet, so only its full text and, if
present, a line ``completed after <n> (milliseconds|seconds)`` are used. Update the patterns when real
logs are available.
"""

from __future__ import annotations

import re
from pathlib import Path

_NUM = r"(\d+(?:\.\d+)?)"
_UNIT = r"(milliseconds|seconds)"

MONOLITHIC_PATTERNS = {
    "bdd_vars": re.compile(rf"Number of used BDD variables:\s*{_NUM}"),
    "synthesis_ms": re.compile(rf"Synthesis completed after\s+{_NUM}\s+{_UNIT}"),
    "supervisor_states": re.compile(rf"supervisor consists of\s+{_NUM}\s+states"),
    "guard_generation_ms": re.compile(rf"guards were generated in\s+{_NUM}\s+{_UNIT}"),
}
COMPOSITIONAL_TIME = re.compile(rf"completed after\s+{_NUM}\s+{_UNIT}", re.IGNORECASE)


def _number(text: str) -> int | float:
    value = float(text)
    return int(value) if value.is_integer() else value


def _value(match: re.Match | None) -> int | float | None:
    """Number of the first group; with a unit group, converted to milliseconds."""
    if match is None:
        return None
    value = _number(match.group(1))
    if match.lastindex and match.lastindex >= 2 and match.group(2).lower() == "seconds":
        value = _number(str(value * 1000))
    return value


def parse_synthesis_log(path: Path | None, compositional: bool = False) -> dict:
    """
    @brief Extract the synthesis fields of a Supremica log.
    @param compositional False: monolithic fields (bdd_vars, synthesis_ms, supervisor_states,
           guard_generation_ms). True: synthesis_ms and the full text of the log.
    @return Field -> value, ``None`` for missing fields; ``read_error`` is set if the file cannot be read.
    """
    fields = ("synthesis_ms",) if compositional else tuple(MONOLITHIC_PATTERNS)
    result: dict = {f: None for f in fields}
    if compositional:
        result["text"] = None
    if path is None:
        return result
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        result["read_error"] = f"{type(exc).__name__}: {exc}"
        return result

    if compositional:
        result["text"] = text
        result["synthesis_ms"] = _value(COMPOSITIONAL_TIME.search(text))
    else:
        for name, pattern in MONOLITHIC_PATTERNS.items():
            result[name] = _value(pattern.search(text))
    return result
