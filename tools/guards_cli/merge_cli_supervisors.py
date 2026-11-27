"""Build NAME_comp.wmod from the base module and the supervisors written by the Waters CLI.

``CommandLineTool -comp -synth ... -o SUP.wmod`` writes a module that contains only the compositional
supervisors (kind SUPERVISOR). The V3 reader (``sct_milp.io_instance.load_comp_automata``) needs the plants and
specifications of NAME.wmod unchanged plus the supervisors, as in the NAME_comp.wmod exported from the GUI:
this script appends the supervisor components of SUP.wmod to the component list of NAME.wmod.

Checks (read-only use of sct_milp; skipped with --no-check):
- the merged file is read by load_comp_automata (same check as V3);
- on the BDDs of Supremica (sct_milp.supremica_bdd): closed loop of the merged module projected on the components of
  NAME.wmod has |S_A| states (S_A = BDD synthesis NONBLOCKING_CONTROLLABLE of NAME.wmod), no blocking state.
(The explicit comparison with a GUI NAME_comp.wmod, --gui-comp, is in legacy/tools/merge_cli_supervisors_gui_check.py.)

usage: python merge_cli_supervisors.py --base NAME.wmod --sup SUP.wmod --out NAME_comp.wmod
                                       [--pycode CAMPAIGN/pythonCode] [--algorithm MONOLITHICBDD|PARTITIONBDD] [--no-check]
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NS = "http://waters.sourceforge.net/xsd/module"
DEFAULT_PYCODE = Path(__file__).resolve().parents[2] / "pythonCode"     # CAMPAIGN\pythonCode


def merge(base: Path, sup: Path, out: Path) -> int:
    """Write ``out`` = ``base`` + SUPERVISOR components of ``sup``; returns the number of supervisors added."""
    ET.register_namespace("", NS)
    ET.register_namespace("B", "http://waters.sourceforge.net/xsd/base")
    tree = ET.parse(base)
    comp_list = tree.getroot().find(f"{{{NS}}}ComponentList")
    names = {c.get("Name") for c in comp_list}
    added = 0
    for comp in ET.parse(sup).getroot().find(f"{{{NS}}}ComponentList"):
        if comp.get("Kind") != "SUPERVISOR":
            raise ValueError(f"'{sup}': component '{comp.get('Name')}' has kind {comp.get('Kind')}, expected SUPERVISOR")
        if comp.get("Name") in names:
            raise ValueError(f"'{sup}': component '{comp.get('Name')}' already exists in '{base}'")
        comp_list.append(comp)
        added += 1
    if added == 0:
        raise ValueError(f"'{sup}': no supervisor component")
    out.parent.mkdir(parents=True, exist_ok=True)
    tree.write(out, encoding="windows-1252", xml_declaration=True)
    return added


def check(base_path: Path, merged: Path, algorithm: str = "MONOLITHICBDD") -> bool:
    import tempfile
    from sct_milp import supremica_bdd as sb
    from sct_milp.io_instance import load_comp_automata
    from sct_milp.io_wmod import parse_wmod

    cm = load_comp_automata(merged, parse_wmod(str(base_path)))
    print(f"V3 reader: OK, supervisors {[(a['name'], a['num_states']) for a in cm.additional]}")
    with tempfile.TemporaryDirectory() as tmp:
        s_a = int(sb.synthesis(base_path, Path(tmp), sb.S_A, algorithm, guards=False)["closed_loop_states"])
        e = sb.explore(merged, Path(tmp) / "comp_bdd.json", project=base_path, algorithm=algorithm)
    cl, blocking = int(e["projected_states"]), int(e["blocking_states"])
    ok = cl == s_a and blocking == 0
    print(f"closed loop (BDD) {cl}, |S_A| {s_a}, blocking {blocking} -> {'PASS' if ok else 'FAIL'}")
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True, type=Path)
    ap.add_argument("--sup", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--pycode", type=Path, default=DEFAULT_PYCODE)
    ap.add_argument("--algorithm", default="MONOLITHICBDD", choices=["MONOLITHICBDD", "PARTITIONBDD"])
    ap.add_argument("--no-check", action="store_true")
    a = ap.parse_args(argv)
    n = merge(a.base, a.sup, a.out)
    print(f"written {a.out} ({n} supervisors added to {a.base.name})")
    if a.no_check:
        return 0
    sys.path.insert(0, str(a.pycode))
    return 0 if check(a.base, a.out, a.algorithm) else 1


if __name__ == "__main__":
    sys.exit(main())
