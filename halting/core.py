"""Shared program-traversal and term helpers used by the halting
and ownership analyses (definitions, aliases, atoms, integer types)."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_




def _iter_defs(program: Node):
    """Yield every ``Def`` in the program.

    ``walk`` deliberately visits definition *values*, not the ``Def`` wrapper
    (the resolver only needs the values), so definition-level analyses need
    their own traversal over every block.
    """

    for node in walk(program):
        if isinstance(node, Block):
            for d in node.defs:
                yield d

def _reachable_defs(program: Node) -> Set[int]:
    """Binding uids of definitions that can run from program entry.

    Every non-function top-level definition is evaluated at startup, and the
    final expression runs, so both are roots.  A function is included when a
    reached expression refers to it; this keeps warnings about unused library
    loops out of a user program's output.
    """

    defs = {d.binding.uid: d for d in _iter_defs(program) if d.binding is not None}
    roots: List[Node] = []
    if isinstance(program, Block):
        roots.append(program.body)
        for d in program.defs:
            if not isinstance(d.value, Lam):
                roots.append(d.value)
    else:
        roots.append(program)
    reached: Set[int] = set()
    queue: List[int] = []

    def scan(node: Node) -> None:
        for n in walk(node):
            if isinstance(n, Var) and n.binding is not None:
                uid = n.binding.uid
                if uid in defs and uid not in reached:
                    reached.add(uid)
                    queue.append(uid)

    for r in roots:
        scan(r)
    while queue:
        uid = queue.pop()
        d = defs[uid]
        scan(d.value)
    return reached

def _app_parts(node: Node) -> Tuple[Optional[Binding], List[Node]]:
    if isinstance(node, App) and isinstance(node.func, Var):
        return node.func.binding, node.args
    return None, []

def _const_int(node: Node) -> Optional[int]:
    if isinstance(node, Lit) and isinstance(node.value, int) and not isinstance(
            node.value, bool):
        return node.value
    return None

def _var_uid(node: Node) -> Optional[int]:
    if isinstance(node, Var) and node.binding is not None:
        return node.binding.uid
    return None

def _strip_alias(node: Node) -> Node:
    """Follow ``name = value`` aliases to the underlying expression.

    CSE introduces local definitions for repeated subexpressions (including
    the ``(+ i 1)`` arguments of tail-recursive loops); seeing through them is
    what lets the rank analysis recognise the real step.  Lambda is immutable,
    so substituting a local definition's value is sound.
    """

    seen: Set[int] = set()
    while isinstance(node, Var) and node.binding is not None:
        binding = node.binding
        if binding.kind != LOCAL_DEF or binding.uid in seen:
            break
        def_node = binding.def_node
        value = getattr(def_node, "value", None) if def_node is not None else None
        if value is None or value is node:
            break
        seen.add(binding.uid)
        node = value
    return node

def _canonical_uid(node: Node) -> Optional[int]:
    """Binding uid of the variable a (possibly aliased) expression denotes."""
    node = _strip_alias(node)
    if isinstance(node, Var) and node.binding is not None:
        return node.binding.uid
    return None

def _const_value(node: Node) -> Optional[int]:
    node = _strip_alias(node)
    return _const_int(node)

def _is_int_type(t) -> bool:
    try:
        t = prune(t) if t is not None else None
    except Exception:  # pragma: no cover - defensive
        return False
    return isinstance(t, TCon) and t.name == "Int"
