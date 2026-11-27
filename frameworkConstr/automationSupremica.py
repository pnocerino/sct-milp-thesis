import argparse
import json
import os
import glob
import shutil
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from constraints import ConstraintError, InstanceInfo, build_specs_from_file, normalise_task_type

DEFAULT_BASE_DIR = str(Path(__file__).resolve().parent.parent / "instances" / "salbp")   # CAMPAIGN\instances\salbp
DEFAULT_WMOD_DIR = "output_wmods"
DEFAULT_OUT_DIR = "generated_wmods"
REPORT_SUFFIX = "_generation_report.txt"   # single-instance mode; its presence marks a generated folder

def add_node(node_list, name, x, y, initial=False, accepting=False):
    attribs = {"Name": name}
    if initial:
        attribs["Initial"] = "true"
    node = ET.SubElement(node_list, "SimpleNode", **attribs)

    if accepting:
        ev_list = ET.SubElement(node, "EventList")
        ET.SubElement(ev_list, "SimpleIdentifier", Name=":accepting")

    pg = ET.SubElement(node, "PointGeometry")
    ET.SubElement(pg, "Point", X=str(x), Y=str(y))

    lg = ET.SubElement(node, "LabelGeometry", Anchor="NW")
    ET.SubElement(lg, "Point", X="0", Y="10")

    return node

def add_edge(edge_list, source, target, event):
    edge = ET.SubElement(edge_list, "Edge", Source=source, Target=target)
    ET.SubElement(ET.SubElement(edge, "LabelBlock"), "SimpleIdentifier", Name=event)
    return edge

def add_automaton(component_list, aut, columns=4):
    """Write a generated automaton (constraints.Automaton): one event per edge, events of the alphabet
    without edges in the graph-level LabelBlock (blocked events)."""
    comp = ET.SubElement(component_list, "SimpleComponent", Kind=aut.kind, Name=aut.name)
    graph = ET.SubElement(comp, "Graph")
    blocked = sorted(aut.alphabet - {e.event for e in aut.edges})
    if blocked:
        label_block = ET.SubElement(graph, "LabelBlock")
        for event in blocked:
            ET.SubElement(label_block, "SimpleIdentifier", Name=event)
    node_list = ET.SubElement(graph, "NodeList")
    for k, state in enumerate(aut.states):
        add_node(node_list, state, 150 * (k % columns), 120 * (k // columns),
                 initial=(state == aut.initial), accepting=(state in aut.marked))
    if aut.edges:
        edge_list = ET.SubElement(graph, "EdgeList")
        for e in aut.edges:
            add_edge(edge_list, e.src, e.dst, e.event)
    return comp

def generate_plant_and_specs(json_filepath, output_filepath, model_name, constraints_filepath=None, robustness=False,
                             pure=False):
    """Write the .wmod. With ``constraints_filepath`` the SPEC automata of the constraint file are added after
    the precedences; returns the ConstraintReport (None without constraints). A rejected constraint file
    raises ConstraintError and no .wmod is written. ``pure``: pure framework, the MILP rules are not applied."""
    with open(json_filepath, 'r', encoding='utf-8') as f:
        data = json.load(f)

    tasks = list(data["tau"].keys())
    predecessors = data["predecessors"]
    # "cycle" (pipeline JSON) and "cyclic" both mean a cyclic task, as in sct_milp.io_instance.
    task_types = {str(t): normalise_task_type(str(t), v) for t, v in data.get("task_type", {}).items()}

    ET.register_namespace("", "http://waters.sourceforge.net/xsd/module")
    ET.register_namespace("B", "http://waters.sourceforge.net/xsd/base")

    root = ET.Element("{http://waters.sourceforge.net/xsd/module}Module", Name=model_name)

    event_decl_list = ET.SubElement(root, "EventDeclList")
    ET.SubElement(event_decl_list, "EventDecl", Kind="PROPOSITION", Name=":accepting")

    for task in tasks:
        ET.SubElement(event_decl_list, "EventDecl", Kind="CONTROLLABLE", Name=f"start_{task}")
        ET.SubElement(event_decl_list, "EventDecl", Kind="UNCONTROLLABLE", Name=f"done_{task}")

    component_list = ET.SubElement(root, "ComponentList")

    for task in tasks:
        plant = ET.SubElement(component_list, "SimpleComponent", Kind="PLANT", Name=f"T{task}")
        graph = ET.SubElement(plant, "Graph")
        node_list = ET.SubElement(graph, "NodeList")

        task_type = task_types.get(str(task), "single")

        if task_type == "single":
            add_node(node_list, "S0", 0, 0, initial=True)
            add_node(node_list, "S1", 0, 100)
            add_node(node_list, "S2", 0, 200, accepting=True)

            edge_list = ET.SubElement(graph, "EdgeList")
            edge1 = ET.SubElement(edge_list, "Edge", Source="S0", Target="S1")
            ET.SubElement(ET.SubElement(edge1, "LabelBlock"), "SimpleIdentifier", Name=f"start_{task}")

            edge2 = ET.SubElement(edge_list, "Edge", Source="S1", Target="S2")
            ET.SubElement(ET.SubElement(edge2, "LabelBlock"), "SimpleIdentifier", Name=f"done_{task}")
        elif task_type == "cyclic":
            add_node(node_list, "S0", 0, 0, initial=True, accepting=True)
            add_node(node_list, "S1", 0, 100, accepting=True)

            edge_list = ET.SubElement(graph, "EdgeList")
            edge1 = ET.SubElement(edge_list, "Edge", Source="S0", Target="S1")
            ET.SubElement(ET.SubElement(edge1, "LabelBlock"), "SimpleIdentifier", Name=f"start_{task}")

            edge2 = ET.SubElement(edge_list, "Edge", Source="S1", Target="S0")
            ET.SubElement(ET.SubElement(edge2, "LabelBlock"), "SimpleIdentifier", Name=f"done_{task}")

    for succ_str, preds in predecessors.items():
        succ = int(succ_str)
        # Exclude cyclic tasks from static precedence constraints (as successor)
        if task_types.get(str(succ), "single") == "cyclic":
            continue

        for pred in preds:
            # Exclude cyclic tasks from static precedence constraints (as predecessor)
            if task_types.get(str(pred), "single") == "cyclic":
                continue

            spec = ET.SubElement(component_list, "SimpleComponent", Kind="SPEC", Name=f"prec_T{pred}_T{succ}")
            graph = ET.SubElement(spec, "Graph")
            node_list = ET.SubElement(graph, "NodeList")

            add_node(node_list, "S0", 0, 0, initial=True, accepting=True)
            add_node(node_list, "S1", 100, 0, accepting=True)
            add_node(node_list, "S2", 200, 0, accepting=True)

            edge_list = ET.SubElement(graph, "EdgeList")
            edge1 = ET.SubElement(edge_list, "Edge", Source="S0", Target="S1")
            ET.SubElement(ET.SubElement(edge1, "LabelBlock"), "SimpleIdentifier", Name=f"done_{pred}")

            edge2 = ET.SubElement(edge_list, "Edge", Source="S1", Target="S2")
            ET.SubElement(ET.SubElement(edge2, "LabelBlock"), "SimpleIdentifier", Name=f"start_{succ}")

    report = None
    if constraints_filepath is not None:
        reserved = {comp.get("Name") for comp in component_list}
        report = build_specs_from_file(constraints_filepath, InstanceInfo.from_json_data(data), robustness, reserved,
                                       pure)
        if not report.ok:
            raise ConstraintError(f"constraint file '{constraints_filepath}' rejected", report)
        for aut in report.automata:
            add_automaton(component_list, aut)

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ", level=0)

    tree = ET.ElementTree(root)
    tree.write(output_filepath, encoding="windows-1252", xml_declaration=True)
    if report is not None:
        report.wmod_path = str(output_filepath)
    return report

def process_single_file(filepath, base_dir, wmod_dir):
    filename = os.path.basename(filepath)
    model_name = filename.replace(".json", "")

    rel_path = os.path.relpath(os.path.dirname(filepath), base_dir)
    target_dir = os.path.join(wmod_dir, rel_path)
    os.makedirs(target_dir, exist_ok=True)

    wmod_filepath = os.path.join(target_dir, f"{model_name}.wmod")

    try:
        generate_plant_and_specs(filepath, wmod_filepath, model_name)
    except Exception as exc:
        return model_name, False, f"{type(exc).__name__}: {exc}"

    return model_name, True, ""

def run_batch(base_dir, wmod_dir):
    """Every JSON under ``base_dir`` -> ``wmod_dir`` (same sub-folders), plants and precedences only."""
    os.makedirs(wmod_dir, exist_ok=True)
    json_files = glob.glob(os.path.join(base_dir, "**", "*.json"), recursive=True)
    total_files = len(json_files)

    if total_files == 0:
        print(f"No JSON files found in {base_dir}")
        return 0

    print(f"Starting parallel processing for {total_files} configurations...\n")

    failed = 0
    # Set max_workers to the number of logical CPU cores
    with ProcessPoolExecutor(max_workers=os.cpu_count()) as executor:
        futures = [executor.submit(process_single_file, filepath, base_dir, wmod_dir) for filepath in json_files]

        for idx, future in enumerate(as_completed(futures), 1):
            model_name, success, error_msg = future.result()
            if success:
                print(f"[{idx}/{total_files}] Completed: {model_name}")
            else:
                failed += 1
                print(f"[{idx}/{total_files}] ERROR in {model_name}: {error_msg}")

    print("\nBatch processing completed.")
    return 1 if failed else 0

class InstanceResult:
    """Outcome of ``generate_instance``. status: GENERATED | REJECTED | REFUSED (existing .wmod not ours)."""

    def __init__(self, name, status, wmod_path, report_path, report=None, text="", message=""):
        self.name, self.status = name, status
        self.wmod_path, self.report_path = wmod_path, report_path
        self.report, self.text, self.message = report, text, message

def generate_instance(json_filepath, constraints_filepath, out_dir, robustness=False, force=False,
                      backup_existing=False, pure=False):
    """
    One instance -> ``<out_dir>/<NAME>/``: NAME.json (copy), NAME.constraints (copy), NAME.wmod and
    NAME_generation_report.txt, i.e. the layout read by sct_milp.io_instance.discover_instances.
    ``out_dir=None``: NAME.wmod and the report are written in the folder of the JSON (nothing is copied).
    An existing NAME.wmod is replaced only in a folder written by this function (it has the report).
    Otherwise: ``backup_existing`` keeps it as NAME.wmod.orig (an existing .orig is never overwritten),
    ``force`` replaces it; without either the instance is REFUSED. Nothing is printed.
    """
    json_path = Path(json_filepath).resolve()
    model_name = json_path.stem
    target = json_path.parent if out_dir is None else Path(out_dir).resolve() / model_name
    wmod_path = target / f"{model_name}.wmod"
    report_path = target / f"{model_name}{REPORT_SUFFIX}"
    if wmod_path.exists() and not report_path.exists() and not force:
        backup = wmod_path.with_name(wmod_path.name + ".orig")
        if not backup_existing or backup.exists():
            return InstanceResult(model_name, "REFUSED", wmod_path, report_path,
                                  message=f"'{wmod_path}' exists and was not written by this script "
                                          f"(no {report_path.name})"
                                          + (f" and '{backup.name}' already exists" if backup_existing else
                                             "; choose another output folder, or allow the backup"))
        wmod_path.replace(backup)
        note = f"the previous {wmod_path.name} (not written by this script) is kept as {backup.name}"
    else:
        note = ""
    target.mkdir(parents=True, exist_ok=True)

    if target != json_path.parent:
        shutil.copyfile(json_path, target / f"{model_name}.json")
        if constraints_filepath is not None:
            constraints_copy = target / f"{model_name}.constraints"
            if constraints_copy != Path(constraints_filepath).resolve():
                shutil.copyfile(constraints_filepath, constraints_copy)

    header = {"instance JSON": str(json_path), "constraints": str(Path(constraints_filepath).resolve())
              if constraints_filepath else "none", "output folder": str(target)}
    try:
        report = generate_plant_and_specs(json_path, wmod_path, model_name, constraints_filepath, robustness, pure)
    except ConstraintError as exc:
        if wmod_path.exists():
            wmod_path.unlink()   # a .wmod of a previous run would not match the constraint file
        text = exc.report.text(header)
        report_path.write_text(text, encoding="utf-8")
        return InstanceResult(model_name, "REJECTED", wmod_path, report_path, exc.report, text,
                              f"{exc}; report in '{report_path}'" + (f"; {note}" if note else ""))

    if report is None:
        text = "Generation report\n\n" + "".join(f"  {k:<13} : {v}\n" for k, v in header.items()) + \
               f"  result        : .wmod written: {wmod_path}\n\nNo constraint file: plants and precedences only.\n"
    else:
        text = report.text(header)
    report_path.write_text(text, encoding="utf-8")
    return InstanceResult(model_name, "GENERATED", wmod_path, report_path, report, text, note)

def run_single(json_filepath, constraints_filepath, out_dir, robustness=False, force=False, pure=False):
    """``generate_instance`` with the report printed; exit code 0 (generated), 1 (rejected), 2 (refused)."""
    res = generate_instance(json_filepath, constraints_filepath, out_dir, robustness, force, pure=pure)
    if res.text:
        print(res.text)
    if res.message:
        print(f"ERROR: {res.message}")
    return {"GENERATED": 0, "REJECTED": 1, "REFUSED": 2}[res.status]

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate Supremica .wmod modules (task plants, precedences and, optionally, the SPEC "
                    "automata of a constraint file). Without --json: batch over --base-dir, as before.")
    parser.add_argument("--json", help="single instance: the instance JSON")
    parser.add_argument("--constraints", help="single instance: constraint file (constraint_language_spec.md)")
    parser.add_argument("--robustness", action="store_true",
                        help="generate constraints that fail the admissibility checks, labelled ROBUSTNESS")
    parser.add_argument("--pure", action="store_true",
                        help="pure framework: the MILP rules (admissibility checks, check 4.4) do not reject "
                             "constraints; only syntax and semantic errors do")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR,
                        help=f"single instance: output root, files in <out-dir>/<NAME>/ (default: {DEFAULT_OUT_DIR})")
    parser.add_argument("--force", action="store_true",
                        help="single instance: replace a NAME.wmod not written by this script")
    parser.add_argument("--base-dir", default=DEFAULT_BASE_DIR, help="batch: folder searched for JSON files")
    parser.add_argument("--wmod-dir", default=DEFAULT_WMOD_DIR, help=f"batch: output folder (default: {DEFAULT_WMOD_DIR})")
    args = parser.parse_args(argv)

    if args.json is None:
        if args.constraints or args.robustness or args.force or args.pure:
            parser.error("--constraints, --robustness, --pure and --force need --json")
        return run_batch(args.base_dir, args.wmod_dir)
    if (args.robustness or args.pure) and not args.constraints:
        parser.error("--robustness and --pure need --constraints")
    if args.robustness and args.pure:
        parser.error("--robustness and --pure cannot be used together")
    return run_single(args.json, args.constraints, args.out_dir, args.robustness, args.force, args.pure)

if __name__ == "__main__":
    sys.exit(main())
