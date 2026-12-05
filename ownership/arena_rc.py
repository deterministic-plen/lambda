"""Array/arena ownership effects: which primitives consume an
array, per-function consumption maps, anonymous-lambda capture
effects and recursive-function detection used by linearity."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _iter_defs
from ownership.borrow import READONLY_PRIMS


ARRAY_CONSUMING_PRIMS = frozenset({"arrayf-set", "arrayi-set", "arrayb-set"})

_ARRAY_READ_PRIMS = frozenset({
    "arrayf-get", "arrayi-get", "arrayb-get",
    "arrayf-get-ro", "arrayi-get-ro", "arrayb-get-ro",
    "arrayf-get-unchecked",
    "arrayf-length", "arrayi-length", "arrayb-length",
    "arrayf-sum", "arrayi-sum",
    "arrayf-clone", "arrayi-clone", "arrayb-clone",
})

def _is_array_type(t) -> bool:
    t = prune(t) if t is not None else None
    if isinstance(t, TCon) and t.name in ("ArrayF", "ArrayI", "ArrayB"):
        return True
    return t is not None and type(t).__name__ == "TArrayG"

def _uid_of(node: Node) -> Optional[int]:
    if isinstance(node, Var) and node.binding is not None:
        return node.binding.uid
    return None

def _function_defs(program: Node) -> Dict[int, Tuple[str, Lam]]:
    """Every function definition, top level or nested (name, lambda)."""
    funcs: Dict[int, Tuple[str, Lam]] = {}
    for node in _iter_defs(program):
        if (isinstance(node, Def) and isinstance(node.value, Lam)
                and node.binding is not None):
            funcs[node.binding.uid] = (node.name, node.value)
    return funcs

def _callee_consumes(func: Node, index: int,
                     consumption: Dict[Tuple[int, int], bool],
                     anonymous: Dict[int, Set[int]]) -> bool:
    """Whether arg *index* of the application of *func* is taken by the callee.

    Primitive setters consume position 0.  User and local functions consume
    according to the ownership fixpoint.  Immediately applied lambdas consume
    the parameters their body consumes.
    """
    if isinstance(func, Var) and func.binding is not None:
        b = func.binding
        if b.kind == PRIM:
            return b.name in ARRAY_CONSUMING_PRIMS and index == 0
        return consumption.get((b.uid, index), False)
    if isinstance(func, Lam):
        return index in anonymous.get(id(func), ())
    return False

def _scan_param_consumption(body: Node, params: Dict[int, int],
                            is_consuming) -> Set[int]:
    """Positions of *params* that the expression consumes (syntactic).

    The scan follows non-consuming arguments and descends into nested lambdas:
    a parameter captured by a nested closure that consumes it has been
    transferred to that closure.  ``is_consuming(func_node, index)`` decides
    whether the argument at *index* is consumed by the callee.
    """

    positions: Set[int] = set()

    def scan(node: Node) -> None:
        if isinstance(node, App):
            for i, arg in enumerate(node.args):
                uid = _uid_of(arg)
                pos = params.get(uid) if uid is not None else None
                if pos is not None and is_consuming(node.func, i):
                    positions.add(pos)
                else:
                    scan(arg)
            scan(node.func)
            return
        if isinstance(node, If):
            scan(node.cond)
            scan(node.then)
            scan(node.else_)
            return
        if isinstance(node, Match):
            scan(node.subject)
            for _, arm in node.arms:
                scan(arm)
            return
        if isinstance(node, Block):
            for d in node.defs:
                scan(d.value)
            scan(node.body)
            return
        if isinstance(node, Lam):
            scan(node.body)
            return
        if isinstance(node, Borrow):
            scan(node.value)
            return
        args = getattr(node, "args", None)
        if args is not None:
            for a in args:
                scan(a)

    scan(body)
    return positions

def _array_consumption_map(program: Node,
                           funcs: Optional[Dict[int, Tuple[str, Lam]]] = None,
                           ) -> Dict[Tuple[int, int], bool]:
    """Interprocedural ownership fixpoint: which parameters are consumed.

    A parameter is consumed when it is (a) passed to a destructive array
    primitive, (b) passed to a consuming parameter of another function, or
    (c) returned from the function.  The fixpoint covers recursive and
    mutually recursive groups, so callers of recursive helpers know their
    ownership behaviour without inlining the recursion.
    """
    if funcs is None:
        funcs = _function_defs(program)
    consumed: Dict[Tuple[int, int], bool] = {}
    changed = True
    while changed:
        changed = False
        for uid, (_, lam) in funcs.items():
            params = {b.uid: i for i, b in enumerate(lam.param_bindings)
                      if b is not None}
            if not params:
                continue
            positions = _scan_param_consumption(
                lam.body, params,
                lambda func, index: _callee_consumes(func, index, consumed, {}))
            if isinstance(lam.body, Var) and lam.body.binding is not None:
                pos = params.get(lam.body.binding.uid)
                if pos is not None:
                    positions.add(pos)
            for pos in positions:
                key = (uid, pos)
                if not consumed.get(key, False):
                    consumed[key] = True
                    changed = True
    return consumed

def _anonymous_consumption(program: Node,
                           funcs: Dict[int, Tuple[str, Lam]],
                           consumption: Dict[Tuple[int, int], bool],
                           ) -> Dict[int, Set[int]]:
    """Consumed parameter positions for immediately applied lambdas."""
    anonymous: Dict[int, Set[int]] = {}

    def get(lam: Lam) -> Set[int]:
        key = id(lam)
        if key in anonymous:
            return anonymous[key]
        anonymous[key] = set()  # cycle guard; anonymous lambdas cannot self-reference
        params = {b.uid: i for i, b in enumerate(lam.param_bindings)
                  if b is not None}
        positions = _scan_param_consumption(
            lam.body, params,
            lambda func, index: _callee_consumes(
                func, index, consumption, anonymous))
        if isinstance(lam.body, Var) and lam.body.binding is not None:
            pos = params.get(lam.body.binding.uid)
            if pos is not None:
                positions.add(pos)
        anonymous[key] = positions
        return positions

    for n in walk(program):
        if isinstance(n, Lam):
            get(n)
    return anonymous

def _recursive_function_uids(funcs: Dict[int, Tuple[str, Lam]]) -> Set[int]:
    """uids of functions in a recursive SCC of the direct-call graph."""
    graph: Dict[int, Set[int]] = {uid: set() for uid in funcs}
    for uid, (_, lam) in funcs.items():
        for n in walk(lam.body):
            if (isinstance(n, App) and isinstance(n.func, Var)
                    and n.func.binding is not None
                    and n.func.binding.uid in funcs):
                graph[uid].add(n.func.binding.uid)
    index: Dict[int, int] = {}
    low: Dict[int, int] = {}
    on_stack: Dict[int, bool] = {}
    stack: List[int] = []
    recursive: Set[int] = set()
    counter = 0

    def strongconnect(root: int) -> None:
        nonlocal counter
        # Iterative Tarjan to stay safe on deeply nested call graphs.
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack[root] = True
        while work:
            node, it = work[-1]
            advanced = False
            for succ in it:
                if succ not in index:
                    index[succ] = low[succ] = counter
                    counter += 1
                    stack.append(succ)
                    on_stack[succ] = True
                    work.append((succ, iter(sorted(graph[succ]))))
                    advanced = True
                    break
                if on_stack.get(succ):
                    low[node] = min(low[node], index[succ])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component: List[int] = []
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1:
                    recursive.update(component)
                elif node in graph.get(node, ()):
                    recursive.add(node)

    for uid in sorted(funcs):
        if uid not in index:
            strongconnect(uid)
    return recursive

def _capture_effects(lam: Lam, funcs: Dict[int, Tuple[str, Lam]],
                     consumption: Dict[Tuple[int, int], bool],
                     anonymous: Dict[int, Set[int]],
                     cache: Dict[int, Tuple[frozenset, frozenset, frozenset]],
                     ) -> Tuple[frozenset, frozenset, frozenset]:
    key = id(lam)
    cached = cache.get(key)
    if cached is not None:
        return cached
    cache[key] = (frozenset(), frozenset(), frozenset())  # cycle guard
    caps: Dict[int, str] = {}
    for b in getattr(lam, "captures", ()) or ():
        if _is_array_type(getattr(b, "type", None)):
            caps[b.uid] = b.name
    read: Set[int] = set()
    consume: Set[int] = set()
    escape: Set[int] = set()
    if not caps:
        cache[key] = (frozenset(), frozenset(), frozenset())
        return cache[key]

    def mark_capture(uid: int, kind: str) -> None:
        if kind == "read":
            read.add(uid)
        elif kind == "consume":
            consume.add(uid)
        else:
            escape.add(uid)

    def classify_arg(func: Node, i: int, uid: int) -> None:
        if isinstance(func, Var) and func.binding is not None:
            b = func.binding
            if b.kind == PRIM:
                if b.name in ARRAY_CONSUMING_PRIMS:
                    mark_capture(uid, "consume" if i == 0 else "escape")
                elif b.name in _ARRAY_READ_PRIMS or b.name in READONLY_PRIMS:
                    mark_capture(uid, "read")
                else:
                    mark_capture(uid, "escape")
                return
            callee = funcs.get(b.uid)
            if callee is not None:
                if consumption.get((b.uid, i), False):
                    mark_capture(uid, "consume")
                elif (i < len(callee[1].param_borrows)
                      and callee[1].param_borrows[i]):
                    mark_capture(uid, "read")
                else:
                    # The callee neither consumes nor borrows the argument:
                    # it may store it, so treat it as escaping.
                    mark_capture(uid, "escape")
                return
            mark_capture(uid, "escape")
            return
        if isinstance(func, Lam):
            if i in anonymous.get(id(func), ()):
                mark_capture(uid, "consume")
            else:
                mark_capture(uid, "read")
            return
        mark_capture(uid, "escape")

    def scan(node: Node, tail: bool) -> None:
        uid = _uid_of(node)
        if uid is not None and uid in caps:
            mark_capture(uid, "escape" if tail else "read")
            return
        if isinstance(node, App):
            for i, arg in enumerate(node.args):
                arg_uid = _uid_of(arg)
                if arg_uid is not None and arg_uid in caps:
                    classify_arg(node.func, i, arg_uid)
                else:
                    scan(arg, False)
            scan(node.func, False)
            return
        if isinstance(node, If):
            scan(node.cond, False)
            scan(node.then, tail)
            scan(node.else_, tail)
            return
        if isinstance(node, Match):
            scan(node.subject, False)
            for _, arm in node.arms:
                scan(arm, tail)
            return
        if isinstance(node, Block):
            for d in node.defs:
                scan(d.value, False)
            scan(node.body, tail)
            return
        if isinstance(node, Lam):
            sub_read, sub_consume, sub_escape = _capture_effects(
                node, funcs, consumption, anonymous, cache)
            for sub in sub_read:
                if sub in caps:
                    read.add(sub)
            for sub in sub_consume:
                if sub in caps:
                    consume.add(sub)
            for sub in sub_escape:
                if sub in caps:
                    escape.add(sub)
            return
        if isinstance(node, Borrow):
            sub_uid = _uid_of(node.value)
            if sub_uid is not None and sub_uid in caps:
                read.add(sub_uid)
            else:
                scan(node.value, tail)
            return
        args = getattr(node, "args", None)
        if args is not None:
            for a in args:
                sub_uid = _uid_of(a)
                if sub_uid is not None and sub_uid in caps:
                    escape.add(sub_uid)
                else:
                    scan(a, False)

    scan(lam.body, True)
    result = (frozenset(read), frozenset(consume), frozenset(escape))
    cache[key] = result
    return result
