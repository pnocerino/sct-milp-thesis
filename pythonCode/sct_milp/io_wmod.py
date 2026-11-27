"""@package sct_milp.io_wmod
@brief Parser for Supremica / Waters ``.wmod`` modules (SPEC §3).

@details Reading rules:
- every ``SimpleComponent`` whose ``Kind`` is in ``kinds`` is read, other kinds (e.g. PROPERTY) are ignored;
- states come from ``SimpleNode`` elements; the initial state has ``Initial="true"``;
  a state is marked iff its ``EventList`` contains the proposition ``:accepting``;
- one ``Edge`` is created per label of an edge ``LabelBlock``; edges of an XML ``Edge`` with several labels
  are recorded in ``Automaton.multi_label`` (Supremica exports a single guard for such an XML edge);
- the alphabet is the set of edge events plus the *blocked events*, i.e. the events listed in the
  graph-level ``LabelBlock`` (a direct child of ``Graph``), which is how Waters declares events of a
  component that have no transitions (open point P1: none of the current case-study models uses it).

There are no fallbacks: every unexpected construct raises an exception.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from .model_types import Automaton, Edge

NS = "{http://waters.sourceforge.net/xsd/module}"
ACCEPTING = ":accepting"
KNOWN_KINDS = ("PLANT", "SPEC", "SUPERVISOR", "PROPERTY")


def _local(tag: str) -> str:
    """Strip the XML namespace from a tag."""
    return tag.split("}", 1)[1] if "}" in tag else tag


def _label_names(label_block: ET.Element, where: str) -> list[str]:
    """Return the event names of a ``LabelBlock``; only ``SimpleIdentifier`` labels are supported."""
    names: list[str] = []
    for child in label_block:
        tag = _local(child.tag)
        if tag == "LabelGeometry":
            continue
        if tag != "SimpleIdentifier":
            raise NotImplementedError(f"{where}: unsupported label element <{tag}> (only SimpleIdentifier is supported)")
        name = child.get("Name")
        if not name:
            raise ValueError(f"{where}: SimpleIdentifier without a Name")
        names.append(name)
    return names


def _parse_component(comp: ET.Element, name: str, kind: str, declared_events: set[str]) -> Automaton:
    graph = comp.find(f"{NS}Graph")
    if graph is None:
        raise ValueError(f"automaton '{name}': component has no <Graph>")

    for child in graph:
        if _local(child.tag) not in ("NodeList", "EdgeList", "LabelBlock"):
            raise NotImplementedError(f"automaton '{name}': unsupported graph element <{_local(child.tag)}>")

    # --- States ---
    states: list[str] = []
    initial: list[str] = []
    marked: set[str] = set()
    node_list = graph.find(f"{NS}NodeList")
    if node_list is not None:
        for node in node_list:
            tag = _local(node.tag)
            if tag != "SimpleNode":
                raise NotImplementedError(f"automaton '{name}': unsupported node element <{tag}>")
            state = node.get("Name")
            if not state:
                raise ValueError(f"automaton '{name}': SimpleNode without a Name")
            if state in states:
                raise ValueError(f"automaton '{name}': duplicate state '{state}'")
            states.append(state)
            initial_attr = node.get("Initial", "false").lower()
            if initial_attr not in ("true", "false"):
                raise ValueError(f"automaton '{name}', state '{state}': invalid Initial attribute '{node.get('Initial')}'")
            if initial_attr == "true":
                initial.append(state)
            event_list = node.find(f"{NS}EventList")
            if event_list is not None:
                for prop in _label_names(event_list, f"automaton '{name}', state '{state}'"):
                    if prop != ACCEPTING:
                        raise ValueError(f"automaton '{name}', state '{state}': unsupported proposition '{prop}' "
                                         f"(only '{ACCEPTING}' is supported)")
                    marked.add(state)

    if len(initial) != 1:
        raise ValueError(f"automaton '{name}': expected exactly one initial state, found {len(initial)} {initial}")
    if not marked:
        # Open point P2: the Supremica convention for automata without ':accepting' is not confirmed.
        raise ValueError(f"automaton '{name}': no marked state (no node carries '{ACCEPTING}')")

    # --- Edges: one Edge per label ---
    edges: list[Edge] = []
    multi_label: dict[Edge, frozenset[str]] = {}
    edge_list = graph.find(f"{NS}EdgeList")
    if edge_list is not None:
        for xml_edge in edge_list:
            if _local(xml_edge.tag) != "Edge":
                raise NotImplementedError(f"automaton '{name}': unsupported edge element <{_local(xml_edge.tag)}>")
            src, dst = xml_edge.get("Source"), xml_edge.get("Target")
            where = f"automaton '{name}', edge {src} -> {dst}"
            if src is None or dst is None:
                raise ValueError(f"{where}: missing Source or Target")
            if xml_edge.find(f"{NS}GuardActionBlock") is not None:
                raise NotImplementedError(f"{where}: GuardActionBlock found; extended finite automata are out of scope")
            for endpoint in (src, dst):
                if endpoint not in states:
                    raise ValueError(f"{where}: endpoint '{endpoint}' is not a declared state")
            label_block = xml_edge.find(f"{NS}LabelBlock")
            labels = _label_names(label_block, where) if label_block is not None else []
            if not labels:
                raise ValueError(f"{where}: edge without event labels")
            for event in labels:
                if event == ACCEPTING:
                    raise ValueError(f"{where}: proposition '{ACCEPTING}' used as an edge label")
                edges.append(Edge(src, event, dst))
                if len(set(labels)) > 1:
                    edge = edges[-1]
                    multi_label[edge] = multi_label.get(edge, frozenset()) | frozenset(labels)

    # --- Blocked events: graph-level LabelBlock ---
    blocked: set[str] = set()
    graph_labels = graph.find(f"{NS}LabelBlock")
    if graph_labels is not None:
        for event in _label_names(graph_labels, f"automaton '{name}', graph LabelBlock"):
            if event == ACCEPTING:
                raise ValueError(f"automaton '{name}': proposition '{ACCEPTING}' in the graph LabelBlock")
            blocked.add(event)

    alphabet = {e.event for e in edges} | blocked
    for event in alphabet:
        if event not in declared_events:
            raise ValueError(f"automaton '{name}': event '{event}' is not declared in the EventDeclList")

    # --- Determinism (A1) ---
    targets: dict[tuple[str, str], str] = {}
    for e in edges:
        key = (e.src, e.event)
        if key in targets and targets[key] != e.dst:
            raise ValueError(f"automaton '{name}' is non-deterministic: state '{e.src}' has edges labelled "
                             f"'{e.event}' to '{targets[key]}' and to '{e.dst}'")
        targets[key] = e.dst
    # Exact duplicates (same src, event, dst) are the same transition.
    unique_edges = tuple(dict.fromkeys(edges))

    return Automaton(name=name, kind=kind, states=frozenset(states), initial=initial[0],
                     marked=frozenset(marked), edges=unique_edges, alphabet=frozenset(alphabet),
                     multi_label=multi_label)


def parse_wmod(path: str, kinds: tuple[str, ...] = ("PLANT", "SPEC", "SUPERVISOR")) -> dict[str, Automaton]:
    """
    @brief Parse a ``.wmod`` file.
    @param path Path of the module.
    @param kinds Component kinds to read; the others are ignored.
    @return Dictionary automaton name -> Automaton.
    """
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"cannot parse XML file '{path}': {exc}") from exc
    if _local(root.tag) != "Module":
        raise ValueError(f"'{path}': root element is <{_local(root.tag)}>, expected <Module>")

    declared_events: set[str] = set()
    decl_list = root.find(f"{NS}EventDeclList")
    if decl_list is not None:
        for decl in decl_list:
            if _local(decl.tag) != "EventDecl":
                raise NotImplementedError(f"'{path}': unsupported event declaration <{_local(decl.tag)}>")
            if decl.get("Kind") != "PROPOSITION":
                declared_events.add(decl.get("Name"))

    comp_list = root.find(f"{NS}ComponentList")
    if comp_list is None:
        raise ValueError(f"'{path}': no <ComponentList>")

    automata: dict[str, Automaton] = {}
    for comp in comp_list:
        if _local(comp.tag) != "SimpleComponent":
            raise NotImplementedError(f"'{path}': unsupported component element <{_local(comp.tag)}>")
        name, kind = comp.get("Name"), comp.get("Kind")
        if not name:
            raise ValueError(f"'{path}': SimpleComponent without a Name")
        if kind not in KNOWN_KINDS:
            raise ValueError(f"'{path}': component '{name}' has unknown Kind '{kind}'")
        if kind not in kinds:
            continue
        if name in automata:
            raise ValueError(f"'{path}': duplicate component name '{name}'")
        automata[name] = _parse_component(comp, name, kind, declared_events)

    if not automata:
        raise ValueError(f"'{path}': no component of kind {kinds}")
    return automata


def parse_event_kinds(path: str) -> dict[str, str]:
    """
    @brief Kind of every event declared in the ``EventDeclList`` of a ``.wmod``.
    @return Event name -> "CONTROLLABLE" | "UNCONTROLLABLE" (propositions are left out).
    """
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"cannot parse XML file '{path}': {exc}") from exc
    decl_list = root.find(f"{NS}EventDeclList")
    if decl_list is None:
        raise ValueError(f"'{path}': no <EventDeclList>")
    kinds: dict[str, str] = {}
    for decl in decl_list:
        kind, name = decl.get("Kind"), decl.get("Name")
        if kind == "PROPOSITION":
            continue
        if kind not in ("CONTROLLABLE", "UNCONTROLLABLE"):
            raise ValueError(f"'{path}': event '{name}' has unsupported Kind '{kind}'")
        kinds[name] = kind
    return kinds


def compare_components(base: dict[str, Automaton], other: dict[str, Automaton]) -> list[str]:
    """
    @brief Check that every component of ``base`` is present in ``other`` unchanged (SPEC_batch §3.3).
    @details Kind, states, initial state, marked states, edges and alphabet (edges plus blocked events)
             must be identical. Components of ``other`` that are not in ``base`` are not checked.
    @return One message per difference; an empty list means that the check passes.
    """
    diffs: list[str] = []
    for name, a in base.items():
        b = other.get(name)
        if b is None:
            diffs.append(f"component '{name}' is missing")
            continue
        if a.kind != b.kind:
            diffs.append(f"component '{name}': kind {a.kind} != {b.kind}")
        if a.initial != b.initial:
            diffs.append(f"component '{name}': initial state '{a.initial}' != '{b.initial}'")
        for attr in ("states", "marked", "alphabet"):
            va, vb = getattr(a, attr), getattr(b, attr)
            if va != vb:
                diffs.append(f"component '{name}': {attr} differ (only in base: {sorted(va - vb)}, "
                             f"only in other: {sorted(vb - va)})")
        ea, eb = set(a.edges), set(b.edges)
        if ea != eb:
            diffs.append(f"component '{name}': edges differ (only in base: {sorted(map(str, ea - eb))}, "
                         f"only in other: {sorted(map(str, eb - ea))})")
    return diffs
