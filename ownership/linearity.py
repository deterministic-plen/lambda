"""Linear array/world use checker: detects duplicate consumption,
use-after-consume and escaping reads."""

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
from ownership.arena_rc import _anonymous_consumption, _array_consumption_map, _callee_consumes, _capture_effects, _function_defs, _is_array_type, _recursive_function_uids, _uid_of


class _LinearState:
    """Flow state: handles consumed on this path and in this statement."""

    __slots__ = ("dead", "pending")

    def __init__(self, dead: Optional[Set[int]] = None,
                 pending: Optional[Set[int]] = None) -> None:
        self.dead: Set[int] = set(dead or ())
        self.pending: Set[int] = set(pending or ())

    def copy(self) -> "_LinearState":
        return _LinearState(self.dead, self.pending)

    def commit(self) -> None:
        self.dead |= self.pending
        self.pending.clear()

def check_linearity(program: Node) -> int:
    """Reject typed-mode use-after-consume and mutable-array aliases.

    The analysis is flow sensitive inside a function: consumption is committed
    at statement boundaries (reads in later arguments of the same expression
    are tolerated, matching Lambda's evaluation-order contract and the existing
    vector/bigint code) and branches start from independent copies of the
    incoming state.  It is interprocedural through the ownership fixpoint,
    which also covers recursive and mutually recursive function groups.

    Nested closures are handled by capture effects: a closure that only reads
    its captured array is accepted while every use of the closure happens
    before the array is consumed; a closure used after the consume (or one that
    consumes/stores the captured handle) is rejected.  Closures that escape
    into a higher-order call are conservative: they are rejected when the
    captured array is consumed anywhere in the enclosing function.
    """
    checked = 0
    funcs = _function_defs(program)
    consumption = _array_consumption_map(program, funcs)
    anonymous = _anonymous_consumption(program, funcs, consumption)
    recursive = _recursive_function_uids(funcs)
    effect_cache: Dict[int, Tuple[frozenset, frozenset, frozenset]] = {}
    consumed_cache: Dict[int, frozenset] = {}

    def capture_effects(lam: Lam):
        return _capture_effects(lam, funcs, consumption, anonymous,
                                effect_cache)

    def array_captures(lam: Lam) -> Dict[int, str]:
        return {b.uid: b.name
                for b in (getattr(lam, "captures", ()) or ())
                if _is_array_type(getattr(b, "type", None))}

    def callee_lam(func: Node) -> Optional[Lam]:
        if isinstance(func, Var) and func.binding is not None:
            entry = funcs.get(func.binding.uid)
            if entry is not None:
                return entry[1]
        if isinstance(func, Lam):
            return func
        return None

    def consumed_at_level(enclosing: Lam) -> frozenset:
        """uids consumed anywhere at this function's statement level.

        Used to reject an *escaping* closure whose captured array is later
        consumed: the closure's call time is unknown, so any consumption in the
        enclosing function is treated as outliving it.  Nested lambda bodies
        are excluded (their own captures are checked separately).
        """
        key = id(enclosing)
        cached = consumed_cache.get(key)
        if cached is not None:
            return cached
        found: Set[int] = set()

        def is_consuming(func: Node, i: int) -> bool:
            return _callee_consumes(func, i, consumption, anonymous)

        def scan(node: Node) -> None:
            if isinstance(node, App):
                for i, arg in enumerate(node.args):
                    uid = _uid_of(arg)
                    if uid is not None and is_consuming(node.func, i):
                        found.add(uid)
                    else:
                        scan(arg)
                scan(node.func)
                return
            if isinstance(node, Lam):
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
            if isinstance(node, Borrow):
                scan(node.value)
                return
            args = getattr(node, "args", None)
            if args is not None:
                for a in args:
                    scan(a)

        scan(enclosing.body)
        consumed_cache[key] = frozenset(found)
        return consumed_cache[key]

    def check_closure_value(lam: Lam, st: _LinearState, mode: str,
                            loc, consumed_here: frozenset) -> None:
        """mode: 'define' (bound, no use yet), 'call', or 'escape'."""
        caps = array_captures(lam)
        if not caps:
            return
        read, consume, escape = capture_effects(lam)
        for uid in sorted(consume):
            raise TypeError_(
                f"closure captures linear array '{caps[uid]}' and consumes "
                f"it; clone it for a snapshot or pass it as an argument",
                loc)
        for uid in sorted(escape):
            raise TypeError_(
                f"closure captures linear array '{caps[uid]}' and lets it "
                f"escape (stores or returns it); keep the handle owned by "
                f"the enclosing function", loc)
        for uid in sorted(read):
            name = caps[uid]
            if uid in st.dead:
                raise TypeError_(
                    f"closure captures linear array '{name}' and is used "
                    f"after '{name}' was consumed; move the consume after "
                    f"the last use of the closure or clone the array", loc)
            if mode == "escape":
                if uid in st.pending:
                    raise TypeError_(
                        f"closure captures linear array '{name}' and escapes "
                        f"while '{name}' is consumed; clone the array or keep "
                        f"the closure local", loc)
                if uid in consumed_here:
                    raise TypeError_(
                        f"closure captures linear array '{name}', which is "
                        f"consumed elsewhere in the enclosing function while "
                        f"the closure escapes; clone the array or keep the "
                        f"closure local", loc)

    def check_direct_call(func: Node, st: _LinearState, loc) -> None:
        lam = callee_lam(func)
        if lam is None:
            return
        caps = array_captures(lam)
        if not caps:
            return
        read, consume, escape = capture_effects(lam)
        for uid in sorted(consume | escape):
            raise TypeError_(
                f"closure captures linear array '{caps[uid]}' and consumes "
                f"or escapes it; clone it or keep it read-only", loc)
        for uid in sorted(read):
            if uid in st.dead:
                raise TypeError_(
                    f"closure captures linear array '{caps[uid]}' and is "
                    f"called after '{caps[uid]}' was consumed; move the "
                    f"consume after the last call or clone the array", loc)

    def check_function(lam: Lam, fn_uid: int) -> None:
        nonlocal checked
        in_recursive_group = fn_uid in recursive
        consumed_here = consumed_at_level(lam)

        def use(node: Var, st: _LinearState) -> None:
            uid = node.binding.uid
            if uid in st.dead and _is_array_type(node.type):
                raise TypeError_(
                    f"'{node.binding.name}' was consumed by a destructive "
                    f"array update and cannot be used again; use *-clone "
                    f"for a persistent copy", node.loc)

        def consume(st: _LinearState, uid: int, handle: str, loc,
                    *, in_call: bool) -> None:
            nonlocal checked
            if uid in st.dead:
                raise TypeError_(
                    "array '" + handle + "' is consumed more than once; use "
                    "*-clone for a separate handle", loc)
            if uid in st.pending:
                raise TypeError_(
                    "array '" + handle + "' is consumed more than once"
                    + (" in one call" if in_call else "")
                    + "; use *-clone for a separate handle", loc)
            st.pending.add(uid)
            checked += 1

        def visit(node: Node, st: _LinearState) -> None:
            if isinstance(node, Var):
                if node.binding is not None:
                    uid = node.binding.uid
                    if uid in funcs:
                        entry = funcs[uid]
                        if array_captures(entry[1]):
                            # A closure used as a plain value escapes.
                            check_closure_value(entry[1], st, "escape",
                                                node.loc, consumed_here)
                    use(node, st)
                return
            if isinstance(node, App):
                func = node.func
                consuming_positions: Dict[int, int] = {}
                for i, arg in enumerate(node.args):
                    uid = _uid_of(arg)
                    if uid is None or arg.binding is None:
                        continue
                    if (_is_array_type(getattr(arg, "type", None))
                            and _callee_consumes(func, i, consumption,
                                                anonymous)):
                        consuming_positions[i] = uid
                # Same handle in a consuming position and another argument of
                # the same call is an alias.  Recursive in-place libraries
                # (bigint's `(bi-add! b b)`) rely on the move+borrow form, so
                # this call-site alias rule is only enforced outside recursive
                # function groups; the second-consume rule still applies.
                if not in_recursive_group:
                    for i, uid in consuming_positions.items():
                        for j, other in enumerate(node.args):
                            if j != i and _uid_of(other) == uid:
                                handle = other.binding.name
                                raise TypeError_(
                                    "array '" + handle + "' is consumed "
                                    "more than once in one call; use *-clone "
                                    "for a separate handle", node.loc)
                for i, arg in enumerate(node.args):
                    if i in consuming_positions:
                        uid = consuming_positions[i]
                        consume(st, uid, arg.binding.name, node.loc,
                                in_call=True)
                        continue
                    visit(arg, st)
                if isinstance(func, Lam):
                    check_closure_value(func, st, "call", node.loc,
                                        consumed_here)
                elif isinstance(func, Var):
                    check_direct_call(func, st, node.loc)
                else:
                    visit(func, st)
                return
            if isinstance(node, Lam):
                check_closure_value(node, st, "escape", node.loc,
                                    consumed_here)
                return
            if isinstance(node, Block):
                for d in node.defs:
                    if (isinstance(d.value, Var)
                            and _is_array_type(getattr(d.value, "type", None))):
                        raise TypeError_(
                            f"'{d.name}' aliases a mutable array; use *-clone "
                            f"for a separate handle", d.loc)
                    if isinstance(d.value, Lam):
                        check_closure_value(d.value, st, "define", d.loc,
                                            consumed_here)
                    else:
                        visit(d.value, st)
                    st.commit()
                visit(node.body, st)
                return
            if isinstance(node, If):
                visit(node.cond, st)
                base = st.copy()
                then_state = base.copy()
                visit(node.then, then_state)
                else_state = base.copy()
                visit(node.else_, else_state)
                merge_branch_states(st, base, then_state, else_state)
                return
            if isinstance(node, Match):
                visit(node.subject, st)
                base = st.copy()
                states: List[_LinearState] = []
                for _, arm in node.arms:
                    arm_state = base.copy()
                    visit(arm, arm_state)
                    states.append(arm_state)
                merge_branch_states(st, base, *states)
                return
            if isinstance(node, Borrow):
                visit(node.value, st)
                return
            args = getattr(node, "args", None)
            if args is not None:
                for a in args:
                    visit(a, st)

        def merge_branch_states(target: _LinearState, base: _LinearState,
                                *branches: _LinearState) -> None:
            target.dead = set(base.dead)
            pending: Set[int] = set(base.pending)
            for b in branches:
                pending |= b.pending
                pending |= (b.dead - base.dead)
            target.pending = pending

        visit(lam.body, _LinearState())

    for node in _iter_defs(program):
        if (isinstance(node, Def) and isinstance(node.value, Lam)
                and node.binding is not None):
            check_function(node.value, node.binding.uid)
    return checked
