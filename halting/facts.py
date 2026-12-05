"""Symbolic path facts: match-arm equalities, branch guards and the
call sites collected with the branch facts in scope."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _app_parts


_INT_MIN = -(2 ** 63)

_INT_MAX = 2 ** 63 - 1

_MIRROR_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}

_NEGATE_OP = {"<": ">=", "<=": ">", ">": "<=", ">=": "<", "==": "!=", "!=": "=="}

class _MatchArmFact:
    """Path fact contributed by one ``match`` arm.

    ``subject`` is the matched expression and ``pattern`` is the arm's pattern:
    a variant name string, or a literal value.  A path entry ``(fact, truth)``
    asserts that the subject equals the pattern; ``truth=False`` (used for the
    expansion of a ``_``/default arm) asserts that it differs.  Literal matches
    are lowered by the parser to an ``==`` chain, so their arms normally arrive
    as ``if`` facts; handling both forms keeps the analysis independent of that
    lowering.
    """

    __slots__ = ("subject", "pattern", "binders")

    def __init__(self, subject: Node, pattern, binders=()) -> None:
        self.subject = subject
        self.pattern = pattern
        self.binders = tuple(binders)

def _pattern_key(pattern) -> Optional[tuple]:
    """Identity of a match arm's pattern for path facts and contradictions."""
    if isinstance(pattern, Lit):
        return ("literal", type(pattern.value).__name__, pattern.value)
    if isinstance(pattern, str) and pattern not in ("_", "default"):
        return ("variant", pattern)
    return None

def _if_fact(cond: Node, truth: bool) -> tuple:
    return (cond, truth)

def _collect_calls_with_paths(node: Node, uid: int, path: list,
                              out: List[Tuple[App, list]],
                              ctx: Optional[dict] = None) -> None:
    """Collect direct self-calls with the branch conditions on their path.

    ``path`` entries are ``(fact, truth)`` pairs.  A fact is either an ``if``
    condition expression or a :class:`_MatchArmFact`; ``truth`` says whether
    the branch asserts the fact or its negation.  When *ctx* is given, local
    definitions holding summarised call results may contribute
    :class:`_DiffFact` entries to the continuation's path (PR-7).
    """

    if isinstance(node, Lam):
        return
    if isinstance(node, App):
        b = node.func.binding if isinstance(node.func, Var) else None
        if b is not None and b.uid == uid:
            out.append((node, list(path)))
        _collect_calls_with_paths(node.func, uid, path, out, ctx)
        for a in node.args:
            _collect_calls_with_paths(a, uid, path, out, ctx)
        return
    if isinstance(node, Block):
        extra: list = []
        def_facts = ctx.get("def_facts") if ctx is not None else None
        for d in node.defs:
            _collect_calls_with_paths(d.value, uid, path + extra, out, ctx)
            if def_facts is not None:
                extra.extend(def_facts(d, list(path) + extra))
        _collect_calls_with_paths(node.body, uid, path + extra, out, ctx)
    elif isinstance(node, If):
        _collect_calls_with_paths(node.cond, uid, path, out, ctx)
        _collect_calls_with_paths(node.then, uid,
                                  path + [(_if_fact(node.cond, True))], out, ctx)
        _collect_calls_with_paths(node.else_, uid,
                                  path + [(_if_fact(node.cond, False))], out, ctx)
    elif isinstance(node, Match):
        _collect_calls_with_paths(node.subject, uid, path, out, ctx)
        specific = [(pat, arm) for pat, arm in node.arms
                    if _pattern_key(pat) is not None]
        for arm_idx, (pat, arm) in enumerate(node.arms):
            binders = (node.arm_bindings[arm_idx]
                       if arm_idx < len(node.arm_bindings) else ())
            if _pattern_key(pat) is None:
                # A catch-all arm differs from every explicit pattern in the
                # same match (the parser/type checker lower a ``_`` arm to the
                # missing variants, so this is mainly the pre-lowering form).
                facts = [(_MatchArmFact(node.subject, other), False)
                         for other, _arm in specific]
            else:
                facts = [(_MatchArmFact(node.subject, pat, binders), True)]
            _collect_calls_with_paths(arm, uid, path + facts, out, ctx)
    elif isinstance(node, Borrow):
        _collect_calls_with_paths(node.value, uid, path, out, ctx)

def _comparison(cond: Node) -> Optional[Tuple[str, Node, Node]]:
    b, args = _app_parts(cond)
    if b is None or b.kind != PRIM or len(args) != 2:
        return None
    if b.name not in ("<", "<=", ">", ">=", "=="):
        return None
    return b.name, args[0], args[1]

def _collect_calls(node: Node, uid: int, out: List[App]) -> None:
    """Backward-compatible call collection helper (no path information)."""
    pairs: List[Tuple[App, list]] = []
    _collect_calls_with_paths(node, uid, [], pairs)
    out.extend(call for call, _path in pairs)
