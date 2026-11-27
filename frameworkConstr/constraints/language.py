"""@package constraints.language
@brief Syntax of the constraint language (spec §2): AST, lexer and parser.

@details A file is a sequence of statements. A statement starts with ``RULE``, ``RESOURCE`` or ``CASCADE``
at the beginning of a line. A rule fits on one line; the clauses of a resource may be on the same line
(separated by commas) or on the following lines. ``CASCADE`` is reserved (spec §2.4) and always an error.

Syntax errors raise ``ConstraintSyntaxError`` with the line number. The parser does not look at the
instance: task existence and admissibility are checked in ``checks``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Union

KEYWORDS = frozenset({"RULE", "RESOURCE", "CASCADE", "holds", "recalibrate", "cycles",
                      "if", "and", "or", "not", "true", "false"})
ATOM_KINDS = ("started", "done", "executing")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
EVENT_RE = re.compile(r"^(start|done)_([A-Za-z0-9_]+)$")
CASCADE_RE = re.compile(r"^\s*CASCADE\b")     # checked before tokenizing: the rest of the line is not parsed
TOKEN_RE = re.compile(r"\s*(?:(->)|([:,{}()])|([A-Za-z_][A-Za-z0-9_]*)|(\d+)|(\S))")


class ConstraintSyntaxError(ValueError):
    """Syntax error in a constraint file; the message starts with the line number."""

    def __init__(self, line: int, message: str):
        super().__init__(f"line {line}: {message}")
        self.line = line


# --------------------------------------------------------------------------- AST

@dataclass(frozen=True)
class Atom:
    kind: str       # "started" | "done" | "executing"
    task: str
    line: int

    def __str__(self) -> str:
        return f"{self.kind}({self.task})"


@dataclass(frozen=True)
class Const:
    value: bool

    def __str__(self) -> str:
        return "true" if self.value else "false"


@dataclass(frozen=True)
class Not:
    arg: "Condition"

    def __str__(self) -> str:
        return f"not {_wrap(self.arg)}"


@dataclass(frozen=True)
class And:
    args: tuple["Condition", ...]

    def __str__(self) -> str:
        return " and ".join(_wrap(a, Or) for a in self.args)


@dataclass(frozen=True)
class Or:
    args: tuple["Condition", ...]

    def __str__(self) -> str:
        return " or ".join(str(a) for a in self.args)


Condition = Union[Atom, Const, Not, And, Or]


def _wrap(node: Condition, *needs_parens: type) -> str:
    if isinstance(node, (And, Or)) and (not needs_parens or isinstance(node, needs_parens)):
        return f"({node})"
    return str(node)


def atoms(node: Condition) -> list[Atom]:
    """Atoms of a condition, in order of appearance."""
    if isinstance(node, Atom):
        return [node]
    if isinstance(node, Not):
        return atoms(node.arg)
    if isinstance(node, (And, Or)):
        return [a for arg in node.args for a in atoms(arg)]
    return []


@dataclass(frozen=True)
class Rule:
    name: str
    line: int
    events: tuple[str, ...]        # guarded events, e.g. ("start_7",)
    condition: Condition

    kind = "RULE"


@dataclass(frozen=True)
class Hold:
    take: str        # i: start_i takes the resource
    release: str     # j: done_j releases it
    line: int

    def __str__(self) -> str:
        return f"{self.take} -> {self.release}"


@dataclass(frozen=True)
class Resource:
    name: str
    line: int
    holds: tuple[Hold, ...]
    recalibrate: str | None
    cycles: int | None
    cycles_line: int | None = None

    kind = "RESOURCE"


Constraint = Union[Rule, Resource]


# --------------------------------------------------------------------------- lexer

@dataclass(frozen=True)
class Token:
    kind: str    # "ARROW" | "PUNCT" | "IDENT" | "INT" | "END"
    text: str
    line: int


def _tokenize_line(text: str, line: int) -> list[Token]:
    text = text.split("#", 1)[0]
    tokens: list[Token] = []
    pos = 0
    while pos < len(text):
        if not text[pos:].strip():
            break
        m = TOKEN_RE.match(text, pos)
        arrow, punct, ident, integer, other = m.groups()
        if other is not None:
            raise ConstraintSyntaxError(line, f"unexpected character '{other}'")
        if arrow is not None:
            tokens.append(Token("ARROW", arrow, line))
        elif punct is not None:
            tokens.append(Token("PUNCT", punct, line))
        elif ident is not None:
            tokens.append(Token("IDENT", ident, line))
        else:
            tokens.append(Token("INT", integer, line))
        pos = m.end()
    return tokens


# --------------------------------------------------------------------------- parser

class _Parser:
    def __init__(self, tokens: list[Token], last_line: int):
        self.tokens = tokens + [Token("END", "end of statement", last_line)]
        self.pos = 0

    @property
    def tok(self) -> Token:
        return self.tokens[self.pos]

    def next(self) -> Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def error(self, message: str, tok: Token | None = None) -> ConstraintSyntaxError:
        tok = tok or self.tok
        return ConstraintSyntaxError(tok.line, message)

    def found(self, tok: Token | None = None) -> str:
        tok = tok or self.tok
        return "end of statement" if tok.kind == "END" else f"'{tok.text}'"

    def is_(self, text: str) -> bool:
        return self.tok.kind in ("PUNCT", "ARROW", "IDENT") and self.tok.text == text

    def expect(self, text: str) -> Token:
        if not self.is_(text):
            raise self.error(f"expected '{text}', found {self.found()}")
        return self.next()

    def name(self, what: str) -> Token:
        tok = self.next()
        if tok.kind != "IDENT" or tok.text in KEYWORDS or not NAME_RE.match(tok.text):
            raise self.error(f"invalid {what} name {self.found(tok)}: letters, digits and '_', "
                             f"starting with a letter, not a keyword", tok)
        return tok

    def task(self) -> Token:
        tok = self.next()
        if tok.kind not in ("INT", "IDENT") or tok.text in KEYWORDS:
            raise self.error(f"expected a task id, found {self.found(tok)}", tok)
        return tok

    def end(self) -> None:
        if self.tok.kind != "END":
            raise self.error(f"unexpected {self.found()}")

    # --- RULE <name>: e1, e2 if <condition>
    def rule(self) -> Rule:
        head = self.expect("RULE")
        name = self.name("rule")
        self.expect(":")
        events: list[str] = []
        while True:
            tok = self.next()
            if tok.kind != "IDENT" or not EVENT_RE.match(tok.text):
                raise self.error(f"expected an event start_<task> or done_<task>, found {self.found(tok)}", tok)
            if tok.text in events:
                raise self.error(f"event '{tok.text}' listed twice", tok)
            events.append(tok.text)
            if not self.is_(","):
                break
            self.next()
        self.expect("if")
        condition = self.condition()
        self.end()
        return Rule(name=name.text, line=head.line, events=tuple(events), condition=condition)

    def condition(self) -> Condition:
        args = [self.and_expr()]
        while self.is_("or"):
            self.next()
            args.append(self.and_expr())
        return args[0] if len(args) == 1 else Or(tuple(args))

    def and_expr(self) -> Condition:
        args = [self.not_expr()]
        while self.is_("and"):
            self.next()
            args.append(self.not_expr())
        return args[0] if len(args) == 1 else And(tuple(args))

    def not_expr(self) -> Condition:
        if self.is_("not"):
            self.next()
            return Not(self.not_expr())
        return self.primary()

    def primary(self) -> Condition:
        tok = self.tok
        if self.is_("true") or self.is_("false"):
            self.next()
            return Const(tok.text == "true")
        if self.is_("("):
            self.next()
            node = self.condition()
            self.expect(")")
            return node
        if tok.kind == "IDENT" and tok.text in ATOM_KINDS:
            self.next()
            self.expect("(")
            task = self.task()
            self.expect(")")
            return Atom(tok.text, task.text, tok.line)
        raise self.error(f"expected started(<task>), done(<task>), executing(<task>), true, false or '(', "
                         f"found {self.found()}")

    # --- RESOURCE <name>: holds {...}, recalibrate C, cycles n
    def resource(self) -> Resource:
        head = self.expect("RESOURCE")
        name = self.name("resource")
        self.expect(":")
        seen: dict[str, int] = {}
        holds: list[Hold] = []
        recalibrate: str | None = None
        cycles: int | None = None
        cycles_line: int | None = None
        prev_line: int | None = None
        while True:
            tok = self.tok
            if tok.kind == "END":
                if prev_line is None:
                    raise self.error("expected a clause holds / recalibrate / cycles")
                break
            if prev_line is not None:
                if self.is_(","):
                    self.next()
                    tok = self.tok
                elif tok.line == prev_line:
                    raise self.error(f"expected ',' between clauses, found {self.found()}")
            if tok.kind != "IDENT" or tok.text not in ("holds", "recalibrate", "cycles"):
                raise self.error(f"expected a clause holds / recalibrate / cycles, found {self.found()}")
            if tok.text in seen:
                raise self.error(f"clause '{tok.text}' given twice (first at line {seen[tok.text]})")
            seen[tok.text] = tok.line
            self.next()
            if tok.text == "holds":
                holds = self.holds()
            elif tok.text == "recalibrate":
                recalibrate = self.task().text
            else:
                n = self.next()
                if n.kind != "INT":
                    raise self.error(f"expected an integer after 'cycles', found {self.found(n)}", n)
                cycles, cycles_line = int(n.text), n.line
            prev_line = self.tokens[self.pos - 1].line
        if "holds" not in seen:
            raise ConstraintSyntaxError(head.line, f"resource '{name.text}': the clause 'holds' is required")
        return Resource(name=name.text, line=head.line, holds=tuple(holds), recalibrate=recalibrate,
                        cycles=cycles, cycles_line=cycles_line)

    def holds(self) -> list[Hold]:
        self.expect("{")
        if self.is_("}"):
            raise self.error("'holds' needs at least one element i -> j")
        holds: list[Hold] = []
        while True:
            take = self.task()
            self.expect("->")
            release = self.task()
            holds.append(Hold(take.text, release.text, take.line))
            if self.is_("}"):
                self.next()
                return holds
            self.expect(",")


def parse_constraints(text: str) -> list[Constraint]:
    """
    @brief Parse the text of a constraint file.
    @return The constraints in file order.
    @throws ConstraintSyntaxError on the first syntax error.
    """
    statements: list[tuple[str, list[Token], int]] = []   # (keyword, tokens, last line)
    for line_no, line in enumerate(text.splitlines(), start=1):
        if CASCADE_RE.match(line):
            raise ConstraintSyntaxError(line_no, "CASCADE not supported in version 1")
        tokens = _tokenize_line(line, line_no)
        if not tokens:
            continue
        first = tokens[0]
        if first.kind == "IDENT" and first.text in ("RULE", "RESOURCE"):
            statements.append((first.text, tokens, line_no))
            continue
        if statements and statements[-1][0] == "RESOURCE":
            keyword, prev, _ = statements[-1]
            statements[-1] = (keyword, prev + tokens, line_no)
            continue
        if statements:
            raise ConstraintSyntaxError(line_no, f"a rule must fit on one line; expected RULE or RESOURCE, "
                                                 f"found '{first.text}'")
        raise ConstraintSyntaxError(line_no, f"expected RULE or RESOURCE, found '{first.text}'")

    constraints: list[Constraint] = []
    names: dict[str, int] = {}
    for keyword, tokens, last_line in statements:
        parser = _Parser(tokens, last_line)
        c = parser.rule() if keyword == "RULE" else parser.resource()
        if c.name in names:
            raise ConstraintSyntaxError(c.line, f"name '{c.name}' already used at line {names[c.name]}")
        names[c.name] = c.line
        constraints.append(c)
    return constraints
