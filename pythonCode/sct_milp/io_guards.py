"""@package sct_milp.io_guards
@brief Guard export parser, expression grammar and translation to forbidden conjunctions
(SPEC §4, report §5.6 and §7.2).

@details Grammar (any other token or construct raises ``ValueError``):

    expr    := orexpr
    orexpr  := andexpr ( "|" andexpr )*
    andexpr := unary ( "&" unary )*
    unary   := "!" unary | "(" expr ")" | atom | "TRUE" | "FALSE"
    atom    := IDENT "_curr" ( "==" | "!=" ) IDENT

The forbidding condition NOT(guard) is converted to negation normal form and then to disjunctive
normal form; every disjunct becomes one ForbiddenConjunction, i.e. one family of constraints (15).
"""

from __future__ import annotations

import csv
import re
from itertools import product

from .model_types import Automaton, Edge, ForbiddenConjunction, Literal

COL_AUTOMATON = "Automaton"
COL_EDGE = "Edge <source, event, target>"
COL_GUARD = "Guard expression"
EDGE_RE = re.compile(r"^<\s*([^,<>]+?)\s*,\s*([^,<>]+?)\s*,\s*([^,<>]+?)\s*>$")
TOKEN_RE = re.compile(r"(==|!=|&|\||!|\(|\))|([A-Za-z0-9_]+)")
CURR = "_curr"
DEFAULT_MAX_DNF_TERMS = 1000    # used when CAMPAIGN/config/campaign.cfg or its key V2_MAX_DNF_TERMS is missing


def configured_max_dnf_terms() -> int:
    """Largest DNF of a negated guard read by V2: key V2_MAX_DNF_TERMS of CAMPAIGN/config/campaign.cfg (default 1000)."""
    from pathlib import Path
    cfg = Path(__file__).resolve().parents[2] / "config" / "campaign.cfg"
    if cfg.is_file():
        for raw in cfg.read_text(encoding="utf-8").splitlines():
            key, sep, value = raw.strip().partition("=")
            if sep and key.strip() == "V2_MAX_DNF_TERMS":
                return int(value.strip())
    return DEFAULT_MAX_DNF_TERMS


# --------------------------------------------------------------------------- expression parser

def _tokenize(expr: str) -> list[str]:
    tokens, pos = [], 0
    while pos < len(expr):
        if expr[pos].isspace():
            pos += 1
            continue
        match = TOKEN_RE.match(expr, pos)
        if match is None:
            raise ValueError(f"guard '{expr}': unsupported token at position {pos}: '{expr[pos:]}'")
        tokens.append(match.group(0))
        pos = match.end()
    return tokens


class _Parser:
    def __init__(self, expr: str, automata: dict[str, Automaton]):
        self.expr, self.automata = expr, automata
        self.tokens, self.i = _tokenize(expr), 0

    def error(self, msg: str) -> ValueError:
        return ValueError(f"guard '{self.expr}': {msg}")

    def peek(self) -> str | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> str:
        tok = self.peek()
        if tok is None:
            raise self.error("unexpected end of expression")
        self.i += 1
        return tok

    def parse(self):
        if not self.tokens:
            raise self.error("empty expression")
        node = self.orexpr()
        if self.peek() is not None:
            raise self.error(f"unexpected token '{self.peek()}'")
        return node

    def orexpr(self):
        terms = [self.andexpr()]
        while self.peek() == "|":
            self.take()
            terms.append(self.andexpr())
        return terms[0] if len(terms) == 1 else ("or", terms)

    def andexpr(self):
        terms = [self.unary()]
        while self.peek() == "&":
            self.take()
            terms.append(self.unary())
        return terms[0] if len(terms) == 1 else ("and", terms)

    def unary(self):
        tok = self.take()
        if tok == "!":
            return ("not", self.unary())
        if tok == "(":
            node = self.orexpr()
            if self.take() != ")":
                raise self.error("missing ')'")
            return node
        if tok == "TRUE":
            return ("const", True)
        if tok == "FALSE":
            return ("const", False)
        return self.atom(tok)

    def atom(self, ident: str):
        if not re.fullmatch(r"[A-Za-z0-9_]+", ident):
            raise self.error(f"unexpected token '{ident}'")
        if not ident.endswith(CURR) or len(ident) == len(CURR):
            raise self.error(f"'{ident}' is not of the form <automaton>{CURR}")
        aut = ident[: -len(CURR)]
        op = self.take()
        if op not in ("==", "!="):
            raise self.error(f"expected '==' or '!=' after '{ident}', found '{op}'")
        state = self.take()
        if not re.fullmatch(r"[A-Za-z0-9_]+", state) or state in ("TRUE", "FALSE"):
            raise self.error(f"expected a state name after '{ident} {op}', found '{state}'")
        if aut not in self.automata:
            raise self.error(f"unknown automaton '{aut}'")
        if state not in self.automata[aut].states:
            raise self.error(f"unknown state '{state}' of automaton '{aut}'")
        return ("lit", Literal(aut, state, op == "=="))


def parse_guard(expr: str, automata: dict[str, Automaton]):
    """Parse a guard expression into an AST; names are checked against ``automata``."""
    return _Parser(expr, automata).parse()


# --------------------------------------------------------------------------- DNF of the negation

def _nnf(node, negate: bool):
    kind = node[0]
    if kind == "lit":
        lit = node[1]
        return ("lit", Literal(lit.automaton, lit.state, lit.positive != negate))
    if kind == "const":
        return ("const", node[1] != negate)
    if kind == "not":
        return _nnf(node[1], not negate)
    op = {"and": "or", "or": "and"}[kind] if negate else kind
    return (op, [_nnf(child, negate) for child in node[1]])


def _contradictory(conj: frozenset[Literal]) -> bool:
    positive: dict[str, str] = {}
    for lit in conj:
        if lit.positive:
            if positive.setdefault(lit.automaton, lit.state) != lit.state:
                return True
            if Literal(lit.automaton, lit.state, False) in conj:
                return True
    return False


def _dnf(node) -> list[frozenset[Literal]]:
    kind = node[0]
    if kind == "lit":
        return [frozenset([node[1]])]
    if kind == "const":
        return [frozenset()] if node[1] else []
    parts = [_dnf(child) for child in node[1]]
    if kind == "or":
        terms = [t for part in parts for t in part]
    else:
        terms = [frozenset().union(*combo) for combo in product(*parts)]
    terms = [t for t in terms if not _contradictory(t)]
    return list(dict.fromkeys(terms))


def to_forbidden_conjunctions(automaton: str, edge: Edge, ast,
                              max_dnf_terms: int | None = None) -> list[ForbiddenConjunction]:
    """
    @brief DNF of NOT(ast); one ForbiddenConjunction per disjunct.
    @details Guard FALSE gives one conjunction without literals (edge always forbidden, (16));
             guard TRUE gives no conjunction. ``max_dnf_terms`` None: ``configured_max_dnf_terms()``.
    """
    max_dnf_terms = max_dnf_terms or configured_max_dnf_terms()
    terms = _dnf(_nnf(ast, negate=True))
    if len(terms) > max_dnf_terms:
        raise ValueError(f"guard of edge {edge} of '{automaton}': DNF of the negation has {len(terms)} "
                         f"conjunctions (> max_dnf_terms = {max_dnf_terms}); a Tseitin encoding is not implemented")
    key = lambda l: (l.automaton, l.state, not l.positive)
    return [ForbiddenConjunction(automaton, edge, tuple(sorted(t, key=key))) for t in terms]


# --------------------------------------------------------------------------- guard export file

def load_guards(path: str, automata: dict[str, Automaton], max_dnf_terms: int | None = None,
                encoding: str = "utf-8") -> tuple[list[ForbiddenConjunction], dict[str, int]]:
    """
    @brief Read the Supremica guard export (tab-separated text, even with extension ``.xls``).
    @return (forbidden conjunctions, counts {"num_forbidden_edges", "num_conditional_conjunctions", "num_rows",
            "ambiguous_rows"}).
    @details ``ambiguous_rows`` lists the rows whose edge comes from an XML edge with several events: Supremica
             stores one guard per XML edge, so the guard of a row may belong to another event of that edge
             (seen on MERTENS). The rows are still used; split the edges of the .wmod (``split_edges``) and
             run the synthesis again to remove the ambiguity.
    """
    with open(path, "r", encoding=encoding, newline="") as fh:
        rows = list(csv.reader(fh, delimiter="\t"))
    if not rows:
        raise ValueError(f"'{path}': empty guard file")
    header = [h.strip() for h in rows[0]]
    for col in (COL_AUTOMATON, COL_EDGE, COL_GUARD):
        if col not in header:
            raise ValueError(f"'{path}': missing column '{col}' (found {header})")
    i_aut, i_edge, i_guard = header.index(COL_AUTOMATON), header.index(COL_EDGE), header.index(COL_GUARD)

    conjunctions: list[ForbiddenConjunction] = []
    ambiguous: list[str] = []
    n_rows = 0
    for line_no, row in enumerate(rows[1:], start=2):
        if all(not cell.strip() for cell in row):
            continue
        if len(row) < len(header):
            raise ValueError(f"'{path}', line {line_no}: expected {len(header)} columns, found {len(row)}")
        aut, edge_str, guard = row[i_aut].strip(), row[i_edge].strip(), row[i_guard].strip()
        where = f"'{path}', line {line_no}"
        match = EDGE_RE.match(edge_str)
        if match is None:
            raise ValueError(f"{where}: edge '{edge_str}' does not match <source, event, target>")
        edge = Edge(*match.groups())
        if aut not in automata:
            raise ValueError(f"{where}: unknown automaton '{aut}'")
        if edge not in automata[aut].edges:
            raise ValueError(f"{where}: edge {edge} does not exist in automaton '{aut}'")
        n_rows += 1
        shared = automata[aut].multi_label.get(edge)
        if shared is not None:
            ambiguous.append(f"{aut} {edge} = {guard or 'TRUE'} (XML edge labelled {sorted(shared)})")
        if guard == "" or guard == "TRUE":
            continue
        try:
            ast = parse_guard(guard, automata)
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
        conjunctions.extend(to_forbidden_conjunctions(aut, edge, ast, max_dnf_terms))

    counts = {
        "num_rows": n_rows,
        "num_forbidden_edges": sum(1 for c in conjunctions if not c.literals),
        "num_conditional_conjunctions": sum(1 for c in conjunctions if c.literals),
        "ambiguous_rows": ambiguous,
    }
    return conjunctions, counts
