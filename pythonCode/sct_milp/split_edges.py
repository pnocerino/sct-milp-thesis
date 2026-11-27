"""@package sct_milp.split_edges
@brief Rewrite a ``.wmod`` so that every XML ``Edge`` carries a single event.

@details Supremica stores one guard per XML edge: when an edge is labelled with several events (e.g. a
self-loop ``{start_7, start_3}``), the exported guard of one event is reported for the other events too
(seen on MERTENS: ``<S0, start_7, S0>`` got the guard FALSE of ``start_3``). Splitting the edge into one
edge per event before the synthesis removes the ambiguity.

The rewrite works on the text of the file: only the ``<Edge>`` blocks with several labels change; each is
replaced by one copy per label (same source, target and geometry). The automata read by ``parse_wmod``
are unchanged, and this is checked after the rewrite.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from .io_wmod import compare_components, parse_wmod

EDGE_BLOCK_RE = re.compile(r"<Edge\b[^>]*>.*?</Edge>", re.DOTALL)
LABEL_BLOCK_RE = re.compile(r"(<LabelBlock>)(.*?)(</LabelBlock>)", re.DOTALL)
IDENT_RE = re.compile(r"[ \t]*<SimpleIdentifier\b[^>]*/>[ \t]*\r?\n?")
GEOMETRY_RE = re.compile(r"[ \t]*<LabelGeometry\b.*?</LabelGeometry>[ \t]*\r?\n?", re.DOTALL)
ENCODING = "latin-1"   # byte-transparent: the file is written back with the same bytes outside the edited blocks


def _split_block(block: str, path: Path) -> list[str]:
    """One copy of the XML edge ``block`` per label; the label geometry is kept in every copy."""
    matches = list(LABEL_BLOCK_RE.finditer(block))
    if len(matches) != 1:
        raise ValueError(f"'{path}': edge with {len(matches)} LabelBlock elements:\n{block}")
    m = matches[0]
    content = m.group(2)
    idents = IDENT_RE.findall(content)
    rest = GEOMETRY_RE.sub("", IDENT_RE.sub("", content))
    if rest.strip():
        raise NotImplementedError(f"'{path}': unsupported content in an edge LabelBlock: {rest.strip()!r}")
    if len(set(i.strip() for i in idents)) <= 1:
        return [block]
    lead = content[:len(content) - len(content.lstrip())]
    geometry = "".join(GEOMETRY_RE.findall(content))
    return [block[:m.start(2)] + lead + ident + geometry + block[m.end(2):] for ident in idents]


def split_multi_label_edges(path: str | Path, backup: bool = True) -> int:
    """
    @brief Rewrite ``path`` in place with one event per XML edge.
    @param backup Keep the original file as ``<path>.orig`` (an existing backup is never overwritten).
    @return Number of XML edges that were split (0: the file is left untouched).
    """
    path = Path(path)
    before = parse_wmod(str(path))
    text = path.read_bytes().decode(ENCODING)

    n_split = 0

    def replace(match: re.Match) -> str:
        nonlocal n_split
        copies = _split_block(match.group(0), path)
        if len(copies) > 1:
            n_split += 1
        newline = "\r\n" if "\r\n" in match.group(0) else "\n"
        return newline.join(copies)

    new_text = EDGE_BLOCK_RE.sub(replace, text)
    if n_split == 0:
        return 0

    if backup:
        orig = path.with_name(path.name + ".orig")
        if not orig.exists():
            shutil.copy2(path, orig)
    path.write_bytes(new_text.encode(ENCODING))

    after = parse_wmod(str(path))
    diffs = compare_components(before, after) + compare_components(after, before)
    left = [f"{m}: {sorted(map(str, a.multi_label))}" for m, a in after.items() if a.multi_label]
    if diffs or left:
        raise RuntimeError(f"'{path}': the rewrite changed the automata or left edges with several events "
                           f"(restore the backup): {diffs + left}")
    return n_split
