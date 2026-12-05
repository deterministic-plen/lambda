"""Borrow inference: marks parameters that are only inspected as
borrowed so callers keep ownership."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _iter_defs, _var_uid
from halting.facts import _collect_calls


READONLY_PRIMS = {
    "arrayf-get", "arrayi-get", "arrayb-get", "arrayf-get-ro",
    "arrayi-get-ro", "arrayb-get-ro", "arrayf-length", "arrayi-length",
    "arrayb-length", "arrayf-sum", "arrayi-sum",
    "head", "tail", "empty?",
    "str-len", "str-byte-at", "str-byte-length", "str-utf8-at",
    "str-codepoint-at", "str-codepoint-length", "str-valid-utf8",
    "str->utf16le", "str->list", "str->arrayb", "str->utf16le-bytes",
    "str->int", "str->float", "str-append", "arrayb->str",
    "utf16le->str", "utf16le-bytes->str",
    "+", "-", "*", "/", "%", "==", "<", "<=", ">", ">=",
    "not", "and", "or", "bit-and", "bit-or", "bit-xor", "shl", "shr",
    "popcount", "abs", "int->float", "float->int",
}

STORING_PRIMS = {
    "cons", "arrayf-set", "arrayi-set", "arrayb-set", "array-set",
    "array-of", "array-new", "write-file", "write-bytes", "write-f64s",
    "write-i64s", "fix", "immortalize",
}

def _param_uid_uses(lam: Lam, uid: int) -> Tuple[bool, Set[Tuple[int, int]]]:
    """Return (escapes, (callee_uid, position) pairs it is passed to)."""
    escapes = False
    forwarded: Set[Tuple[int, int]] = set()

    def visit(node: Node, tail: bool, nested: bool) -> None:
        nonlocal escapes
        if isinstance(node, Var):
            if node.binding is not None and node.binding.uid == uid:
                if tail or nested:
                    escapes = True
            return
        if isinstance(node, Lam):
            # Any reference inside a nested lambda would become a capture.
            for n in walk(node.body):
                if isinstance(n, Var) and n.binding is not None and n.binding.uid == uid:
                    escapes = True
                    return
            return
        if isinstance(node, App):
            target = node.func.binding if isinstance(node.func, Var) else None
            for i, arg in enumerate(node.args):
                if _var_uid(arg) == uid:
                    if target is None:
                        escapes = True
                    elif target.kind == PRIM:
                        if target.name not in READONLY_PRIMS:
                            escapes = True
                    else:
                        forwarded.add((target.uid, i))
                else:
                    visit(arg, False, nested)
            visit(node.func, False, nested)
            return
        if isinstance(node, If):
            visit(node.cond, False, nested)
            visit(node.then, tail, nested)
            visit(node.else_, tail, nested)
            return
        if isinstance(node, Match):
            visit(node.subject, False, nested)
            for _, arm in node.arms:
                visit(arm, tail, nested)
            return
        if isinstance(node, Block):
            for d in node.defs:
                visit(d.value, False, nested)
            visit(node.body, tail, nested)
            return
        if isinstance(node, (Borrow,)):
            visit(node.value, tail, nested)
            return
        # Constructors (Record/Sum/Data/List) store their arguments.
        args = getattr(node, "args", None)
        if args is not None:
            for a in args:
                if _var_uid(a) == uid:
                    escapes = True
                else:
                    visit(a, False, nested)

    visit(lam.body, True, False)
    return escapes, forwarded

def infer_borrows(program: Node) -> int:
    """Infer non-consuming parameters; return the number inferred.

    The analysis is a greatest fixed point: start by assuming every candidate
    parameter is borrowed, then demote any parameter that escapes or is passed
    to a parameter that was demoted.  Explicit ``&`` parameters are never
    demoted; ``: linear`` parameters are never candidates.
    """

    funcs: Dict[int, Tuple[Def, Lam]] = {}
    binding_uses: Dict[int, int] = {}
    for node in _iter_defs(program):
        if isinstance(node, Def) and isinstance(node.value, Lam) and node.binding:
            funcs[node.binding.uid] = (node, node.value)
    for node in walk(program):
        if isinstance(node, Var) and node.binding is not None:
            binding_uses[node.binding.uid] = binding_uses.get(node.binding.uid, 0) + 1

    # A function used as a value (not just applied) cannot carry borrowed
    # parameters: the current ABI rejects first-class functions with borrows.
    first_class: Set[int] = set()
    direct_uses: Dict[int, int] = {}
    for node in walk(program):
        if isinstance(node, App) and isinstance(node.func, Var) and node.func.binding is not None:
            direct_uses[node.func.binding.uid] = direct_uses.get(node.func.binding.uid, 0) + 1
    for uid, count in binding_uses.items():
        if uid in funcs and count > direct_uses.get(uid, 0):
            first_class.add(uid)

    borrowed: Dict[Tuple[int, int], bool] = {}
    explicit: Dict[Tuple[int, int], bool] = {}
    linear: Dict[Tuple[int, int], bool] = {}
    for uid, (d, lam) in funcs.items():
        for i, b in enumerate(lam.param_bindings):
            if b is None:
                continue
            if uid in first_class:
                borrowed[(uid, i)] = False
            else:
                borrowed[(uid, i)] = True
            explicit[(uid, i)] = bool(
                i < len(lam.param_borrows) and lam.param_borrows[i])
            if i < len(getattr(lam, "param_linear", [])) and lam.param_linear[i]:
                linear[(uid, i)] = True
                borrowed[(uid, i)] = False
            if explicit[(uid, i)]:
                borrowed[(uid, i)] = True

    # Tail calls with a temporary argument cannot use ``musttail`` when the
    # callee parameter is borrowed: the temporary needs a caller-side release,
    # which a tail call cannot perform.  Demote such parameters so recursive
    # functions keep constant-stack behaviour (e.g. string/list accumulators).
    forced_consume: Set[Tuple[int, int]] = set()
    for uid, (d, lam) in funcs.items():
        calls: List[App] = []
        _collect_calls(lam.body, uid, calls)
        for call in calls:
            for pos, arg in enumerate(call.args):
                if pos < len(lam.param_bindings) and not isinstance(arg, Var):
                    forced_consume.add((uid, pos))
    for key in forced_consume:
        borrowed[key] = False

    changed = True
    while changed:
        changed = False
        for uid, (d, lam) in funcs.items():
            if uid in first_class:
                continue
            for i, b in enumerate(lam.param_bindings):
                key = (uid, i)
                if not borrowed.get(key) or explicit.get(key):
                    continue
                esc, forwarded = _param_uid_uses(lam, b.uid)
                if esc:
                    borrowed[key] = False
                    changed = True
                    continue
                for callee_uid, pos in forwarded:
                    if callee_uid in funcs and not borrowed.get((callee_uid, pos), True):
                        borrowed[key] = False
                        changed = True
                        break

    count = 0
    for uid, (d, lam) in funcs.items():
        for i, b in enumerate(lam.param_bindings):
            ptype = prune(b.type) if b.type is not None else None
            # Auto-borrow only the representations whose non-owning ABI is
            # well-tested: flat arrays, strings and lists.  Aggregate data
            # values are matched/destructured and explicit `&` remains the
            # user's tool there.
            boxed = False
            if ptype is not None and not isinstance(ptype, (TVar, TNumVar)):
                if isinstance(ptype, TList):
                    boxed = True
                elif isinstance(ptype, TCon) and ptype.name in (
                        "ArrayF", "ArrayI", "ArrayB", "String"):
                    boxed = True
            if borrowed.get((uid, i)) and not explicit.get((uid, i)):
                if not boxed:
                    continue
                if i < len(lam.param_borrows):
                    lam.param_borrows[i] = True
                b.borrowed = True
                count += 1
            elif explicit.get((uid, i)):
                if i < len(lam.param_borrows):
                    lam.param_borrows[i] = True
                b.borrowed = True
    return count
