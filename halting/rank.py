"""Rank and path reasoning: integer bounds along a path, strictly
decreasing/increasing rank proofs, size-change graphs and the SCC
scheduler for the structural and mutual-termination proofs."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _app_parts, _canonical_uid, _const_int, _const_value, _strip_alias, _var_uid
from halting.facts import _INT_MAX, _INT_MIN, _MIRROR_OP, _MatchArmFact, _NEGATE_OP, _collect_calls, _collect_calls_with_paths, _comparison, _if_fact, _pattern_key


def _root_vars(node: Node, seen: Optional[Set[int]] = None) -> List[Var]:
    """Variables a bound expression ultimately depends on.

    Local definitions are inlined (with a cycle guard), so a bound such as
    ``lim = (+ i 1)`` is recognised as depending on ``i`` instead of being
    treated as an opaque variable that happens to be stable.
    """

    if seen is None:
        seen = set()
    out: List[Var] = []
    for n in walk(node):
        if not isinstance(n, Var):
            continue
        binding = n.binding
        if binding is not None and binding.kind == LOCAL_DEF:
            if binding.uid in seen:
                # Already inlined once; its dependencies were checked there.
                continue
            def_node = binding.def_node
            value = getattr(def_node, "value", None) if def_node is not None else None
            if value is not None and value is not n:
                seen.add(binding.uid)
                out.extend(_root_vars(value, seen))
                continue
        out.append(n)
    return out

def _stable_limit(limit: Node, call: App, lam: Lam) -> bool:
    """Whether every variable in *limit* is unchanged by *call*.

    A variable that is not a parameter of *lam* is fixed for the duration of
    the call: it is either an outer parameter captured by the lambda, a
    top-level definition, or a primitive.
    """

    positions = {b.uid: i for i, b in enumerate(lam.param_bindings)}
    for var in _root_vars(limit):
        binding = var.binding
        if binding is None:
            return False
        pos = positions.get(binding.uid)
        if pos is None:
            if binding.kind == LOCAL_DEF:
                # Only an alias cycle is left here; treat it as unstable.
                return False
            continue
        if pos >= len(call.args):
            continue
        if _var_uid(_strip_alias(call.args[pos])) != binding.uid:
            return False
    return True

def _step_delta(arg: Node, uid: int) -> int:
    """Signed step of *arg* relative to parameter *uid*: +k, -k, or 0."""
    b, args = _app_parts(_strip_alias(arg))
    if b is None or b.kind != PRIM or len(args) != 2:
        return 0
    if _var_uid(_strip_alias(args[0])) != uid:
        return 0
    k = _const_value(args[1])
    if k is None or k < 1:
        return 0
    if b.name == "+":
        return k
    if b.name == "-":
        return -k
    return 0

def _tail_of(arg: Node, uid: int) -> bool:
    b, args = _app_parts(_strip_alias(arg))
    return (b is not None and b.kind == PRIM and b.name == "tail"
            and len(args) == 1 and _var_uid(_strip_alias(args[0])) == uid)

def _path_bounds(param_uid: int, path: list):
    """Return (lower, upper, list_nonempty) facts implied by *path*.

    Literal ``match`` arms contribute an equality bound; a catch-all arm's
    negated equality contributes none (``n != 0`` bounds nothing).
    """

    lower = None
    upper = None
    nonempty = False
    for fact, truth in _expand_path(path):
        if isinstance(fact, _MatchArmFact):
            if not truth or _canonical_uid(fact.subject) != param_uid:
                continue
            if isinstance(fact.pattern, Lit):
                if _const_int(fact.pattern) is not None:
                    lower = upper = fact.pattern
            continue
        b, args = _app_parts(fact)
        if (b is not None and b.kind == PRIM and b.name == "empty?"
                and len(args) == 1 and _canonical_uid(args[0]) == param_uid):
            if not truth:
                nonempty = True
            continue
        cmp = _comparison(fact)
        if cmp is None:
            continue
        op, left, right = cmp
        p_left = _canonical_uid(left) == param_uid
        p_right = _canonical_uid(right) == param_uid
        if p_left and not p_right:
            limit = right
        elif p_right and not p_left:
            limit = left
            op = _MIRROR_OP[op]
        else:
            continue
        if op == "==":
            if truth:
                lower = upper = limit
            continue
        if not truth:
            op = _NEGATE_OP[op]
        if op in (">", ">="):
            lower = limit
        else:
            upper = limit
    return lower, upper, nonempty

def _strict_comparison_bounds(op: str, truth: bool, limit: Node):
    """Strict lower/upper bound entries for ``param op limit``.

    Each entry is ``(expression, offset)``: the bound is ``param > expr+offset``
    for a lower entry and ``param < expr+offset`` for an upper entry, so a
    non-strict comparison becomes a strict one shifted by a constant.  The
    shift is skipped when it would leave the machine-int range (the case where
    an overflowing step can keep the loop alive).
    """

    if not truth:
        op = _NEGATE_OP[op]
    const = _const_value(limit)
    lowers: List[Tuple[Node, int]] = []
    uppers: List[Tuple[Node, int]] = []
    if op == "<":
        uppers.append((limit, 0))
    elif op == ">":
        lowers.append((limit, 0))
    elif op == "<=":
        if const is not None:
            if const < _INT_MAX:
                uppers.append((limit, 1))
        else:
            # ``p <= lim`` is ``p < lim + 1``.  The rank proof works in the
            # mathematical integers, so the shifted bound need not be built
            # as an expression; it is only used to keep the rank above zero.
            uppers.append((limit, 1))
    elif op == ">=":
        if const is not None:
            if const > _INT_MIN:
                lowers.append((limit, -1))
        else:
            # Non-strict lower bounds are only accepted for one-step walks
            # once the bound is stable (see _common_stable_bound); the shift
            # itself cannot make a lower bound wrap because a decreasing walk
            # with ``k == 1`` never steps below the bound.
            lowers.append((limit, -1))
    elif op == "==":
        if const is not None:
            if const > _INT_MIN:
                lowers.append((limit, -1))
            if const < _INT_MAX:
                uppers.append((limit, 1))
    return lowers, uppers

def _string_at_parts(node: Node):
    """Return (string_expr, index_expr, length_prim) for an indexed read."""
    node = _strip_alias(node)
    b, args = _app_parts(node)
    if (b is None or b.kind != PRIM or len(args) != 2):
        return None
    if b.name == "str-char-at":
        return args[0], args[1], "str-codepoint-length"
    if b.name == "str-codepoint-at":
        return args[0], args[1], "str-codepoint-length"
    if b.name == "str-byte-at":
        return args[0], args[1], "str-byte-length"
    return None

def _length_expr(string: Node, prim_name: str, loc) -> Node:
    fn = Var(prim_name, loc)
    fn.binding = Binding(prim_name, PRIM, loc=loc)
    return App(fn, [string], loc)

def _expand_path(path: list) -> list:
    """Flatten conjunctive boolean guards (``and``/``or``/``not``) in *path*."""
    out: list = []
    stack = list(reversed(path))
    while stack:
        fact, truth = stack.pop()
        if isinstance(fact, Node):
            b, args = _app_parts(_strip_alias(fact))
            if b is not None and b.kind == PRIM:
                if b.name == "and" and truth and len(args) == 2:
                    stack.append((args[1], True))
                    stack.append((args[0], True))
                    continue
                if b.name == "or" and not truth and len(args) == 2:
                    stack.append((args[1], False))
                    stack.append((args[0], False))
                    continue
                if b.name == "not" and len(args) == 1:
                    stack.append((args[0], not truth))
                    continue
        out.append((fact, truth))
    return out

def _expr_min_value(expr: Node, path: list) -> Optional[int]:
    """Conservative concrete lower bound for *expr* along *path*."""
    expr = _strip_alias(expr)
    const = _const_value(expr)
    if const is not None:
        return const
    b, args = _app_parts(expr)
    if (b is not None and b.kind == PRIM and len(args) == 1
            and b.name in ("str-byte-length", "str-codepoint-length",
                           "str-len", "arrayf-length", "arrayi-length",
                           "arrayb-length")):
        return 0
    if isinstance(expr, Var) and expr.binding is not None:
        lowers, _uppers, _nonempty = _path_rank_bounds(expr.binding.uid, path)
        best: Optional[int] = None
        for lexpr, loff in lowers:
            lc = _const_value(lexpr)
            if lc is not None:
                val = lc + loff + 1
                best = val if best is None else max(best, val)
        return best
    if b is not None and b.kind == PRIM and len(args) == 2:
        c = _const_value(args[1])
        base = _expr_min_value(args[0], path)
        if base is not None and c is not None:
            if b.name == "+":
                return base + c
            if b.name == "-":
                return base - c
    return None

def _expr_max_value(expr: Node, path: list) -> Optional[int]:
    """Conservative concrete upper bound for *expr* along *path*."""
    expr = _strip_alias(expr)
    const = _const_value(expr)
    if const is not None:
        return const
    b, args = _app_parts(expr)
    if (b is not None and b.kind == PRIM and len(args) == 1
            and b.name in ("str-byte-length", "str-codepoint-length",
                           "str-len", "arrayf-length", "arrayi-length",
                           "arrayb-length")):
        return _INT_MAX
    if isinstance(expr, Var) and expr.binding is not None:
        _lowers, uppers, _nonempty = _path_rank_bounds(expr.binding.uid, path)
        best: Optional[int] = None
        for uexpr, uoff in uppers:
            uc = _const_value(uexpr)
            if uc is not None:
                val = uc + uoff - 1
                best = val if best is None else min(best, val)
        return best
    if b is not None and b.kind == PRIM and len(args) == 2:
        c = _const_value(args[1])
        base = _expr_max_value(args[0], path)
        if base is not None and c is not None:
            if b.name == "+":
                return base + c
            if b.name == "-":
                return base - c
    return None

def _path_rank_bounds(param_uid: int, path: list):
    """Strict bound entries for *param_uid* along *path*.

    Returns ``(lowers, uppers, list_nonempty)``; see
    :func:`_strict_comparison_bounds` for the entry format.
    """

    lowers: List[Tuple[Node, int]] = []
    uppers: List[Tuple[Node, int]] = []
    nonempty = False
    for fact, truth in _expand_path(path):
        if isinstance(fact, _MatchArmFact):
            if not truth or _canonical_uid(fact.subject) != param_uid:
                continue
            if isinstance(fact.pattern, Lit):
                value = fact.pattern.value
                if isinstance(value, int) and not isinstance(value, bool):
                    if _INT_MIN <= value - 1 <= _INT_MAX:
                        lowers.append((fact.pattern, -1))
                    if _INT_MIN <= value + 1 <= _INT_MAX:
                        uppers.append((fact.pattern, 1))
            continue
        b, args = _app_parts(fact)
        if (b is not None and b.kind == PRIM and b.name == "empty?"
                and len(args) == 1 and _canonical_uid(args[0]) == param_uid):
            if not truth:
                nonempty = True
            continue
        cmp = _comparison(fact)
        if cmp is None:
            continue
        op, left, right = cmp
        # Primitive summary for `s[i]`: a non-negative character result means
        # the codepoint index is below the string length.  This is the
        # boundary fact needed by EOF-aware readers.
        at = _string_at_parts(left)
        at_right = _string_at_parts(right)
        if at is not None and _const_value(right) == 0:
            at_info, zero_on_right = at, True
        elif at_right is not None and _const_value(left) == 0:
            at_info, zero_on_right = at_right, False
        else:
            at_info = None
        if at_info is not None:
            at_op = op if zero_on_right else _MIRROR_OP[op]
            effective = at_op if truth else _NEGATE_OP[at_op]
            string_expr, index_expr, length_prim = at_info
            if _var_uid(_strip_alias(index_expr)) == param_uid and effective in (
                    ">", ">=", "=="):
                uppers.append((_length_expr(string_expr, length_prim, fact.loc), 0))
            continue
        p_left = _canonical_uid(left) == param_uid
        p_right = _canonical_uid(right) == param_uid
        if p_left and not p_right:
            limit = right
        elif p_right and not p_left:
            limit = left
            op = _MIRROR_OP[op]
        else:
            continue
        bound_lowers, bound_uppers = _strict_comparison_bounds(
            op, truth, _strip_alias(limit))
        lowers.extend(bound_lowers)
        uppers.extend(bound_uppers)
    return lowers, uppers, nonempty

def _path_satisfiable(path: list) -> bool:
    """Conservative satisfiability check for a path.

    Only contradictions that are certain are recognised: numeric bounds and
    equalities on one variable, match-tag contradictions on one subject, and
    ``empty?`` both ways.  Anything the analysis does not understand is treated
    as satisfiable, so an infeasible call is only ever dropped when that is
    provably justified.
    """

    lowers: Dict[int, Tuple[int, bool]] = {}
    uppers: Dict[int, Tuple[int, bool]] = {}
    equals: Dict[int, int] = {}
    disequals: Set[Tuple[int, int]] = set()
    empty_state: Dict[int, bool] = {}
    matched: Dict[int, Set[tuple]] = {}
    negated: Dict[int, Set[tuple]] = {}
    # Two-variable difference constraints over ordered pairs (u, v) with u < v,
    # representing bounds on ``u - v``.
    rel_lowers: Dict[Tuple[int, int], Tuple[int, bool]] = {}
    rel_uppers: Dict[Tuple[int, int], Tuple[int, bool]] = {}
    rel_equals: Dict[Tuple[int, int], int] = {}
    rel_disequals: Set[Tuple[int, int, int]] = set()

    def add_rel_lower(u: int, v: int, delta: int, strict: bool) -> None:
        if u < v:
            pair = (u, v)
            cur = rel_lowers.get(pair)
            if (cur is None or delta > cur[0]
                    or (delta == cur[0] and strict and not cur[1])):
                rel_lowers[pair] = (delta, strict)
        else:
            pair = (v, u)
            nd = -delta
            cur = rel_uppers.get(pair)
            if (cur is None or nd < cur[0]
                    or (nd == cur[0] and strict and not cur[1])):
                rel_uppers[pair] = (nd, strict)

    def add_rel_upper(u: int, v: int, delta: int, strict: bool) -> None:
        if u < v:
            pair = (u, v)
            cur = rel_uppers.get(pair)
            if (cur is None or delta < cur[0]
                    or (delta == cur[0] and strict and not cur[1])):
                rel_uppers[pair] = (delta, strict)
        else:
            pair = (v, u)
            nd = -delta
            cur = rel_lowers.get(pair)
            if (cur is None or nd > cur[0]
                    or (nd == cur[0] and strict and not cur[1])):
                rel_lowers[pair] = (nd, strict)

    def record_rel(u: int, v: int, rop: str, delta: int) -> bool:
        """Record ``u rop v + delta``; return False on immediate clash."""
        if rop == "<":
            add_rel_upper(u, v, delta, True)
        elif rop == "<=":
            add_rel_upper(u, v, delta, False)
        elif rop == ">":
            add_rel_lower(u, v, delta, True)
        elif rop == ">=":
            add_rel_lower(u, v, delta, False)
        elif rop == "==":
            pair = (u, v) if u < v else (v, u)
            val = delta if u < v else -delta
            if pair in rel_equals and rel_equals[pair] != val:
                return False
            rel_equals[pair] = val
        elif rop == "!=":
            pair = (u, v) if u < v else (v, u)
            val = delta if u < v else -delta
            if pair in rel_equals and rel_equals[pair] == val:
                return False
            rel_disequals.add((pair[0], pair[1], val))
        return True

    def add_lower(uid: int, value: int, strict: bool) -> None:
        current = lowers.get(uid)
        if (current is None or value > current[0]
                or (value == current[0] and strict and not current[1])):
            lowers[uid] = (value, strict)

    def add_upper(uid: int, value: int, strict: bool) -> None:
        current = uppers.get(uid)
        if (current is None or value < current[0]
                or (value == current[0] and strict and not current[1])):
            uppers[uid] = (value, strict)

    for fact, truth in path:
        if isinstance(fact, _MatchArmFact):
            uid = _canonical_uid(fact.subject)
            key = _pattern_key(fact.pattern)
            if uid is None or key is None:
                continue
            (matched if truth else negated).setdefault(uid, set()).add(key)
            continue
        b, args = _app_parts(fact)
        if (b is not None and b.kind == PRIM and b.name == "empty?"
                and len(args) == 1):
            uid = _canonical_uid(args[0])
            if uid is not None:
                state = not truth
                if uid in empty_state and empty_state[uid] != state:
                    return False
                empty_state[uid] = state
            continue
        cmp = _comparison(fact)
        if cmp is None:
            continue
        op, left, right = cmp
        lu = _canonical_uid(left)
        ru = _canonical_uid(right)
        lc = _const_value(left)
        rc = _const_value(right)
        if lu is not None and ru is not None and lu != ru:
            rop = op if truth else _NEGATE_OP[op]
            if not record_rel(lu, ru, rop, 0):
                return False
            continue
        # Two-variable affine comparison: ``u op (v +/- c)`` or ``(u +/- c) op v``.
        handled_rel = False
        for side_a, side_b, flip in ((left, right, False), (right, left, True)):
            ua = _canonical_uid(side_a)
            b_prim, b_args = _app_parts(_strip_alias(side_b))
            if (ua is not None and b_prim is not None and b_prim.kind == PRIM
                    and b_prim.name in ("+", "-") and len(b_args) == 2):
                ub = _canonical_uid(b_args[0])
                kc = _const_value(b_args[1])
                if ub is not None and ub != ua and kc is not None:
                    delta = kc if b_prim.name == "+" else -kc
                    rop = _MIRROR_OP[op] if flip else op
                    if not truth:
                        rop = _NEGATE_OP[rop]
                    if not record_rel(ua, ub, rop, delta):
                        return False
                    handled_rel = True
                    break
        if handled_rel:
            continue
        if lu is not None and rc is not None and lu != ru:
            uid, value = lu, rc
        elif ru is not None and lc is not None and lu != ru:
            uid, value = ru, lc
            op = _MIRROR_OP[op]
        else:
            continue
        if not truth:
            op = _NEGATE_OP[op]
        if op == "<":
            add_upper(uid, value, True)
        elif op == "<=":
            add_upper(uid, value, False)
        elif op == ">":
            add_lower(uid, value, True)
        elif op == ">=":
            add_lower(uid, value, False)
        elif op == "==":
            if uid in equals and equals[uid] != value:
                return False
            equals[uid] = value
        elif op == "!=":
            if uid in equals and equals[uid] == value:
                return False
            disequals.add((uid, value))

    for uid, value in equals.items():
        if (uid, value) in disequals:
            return False
        if value < _INT_MIN or value > _INT_MAX:
            return False
        lower = lowers.get(uid)
        upper = uppers.get(uid)
        if lower is not None and (value < lower[0]
                                  or (value == lower[0] and lower[1])):
            return False
        if upper is not None and (value > upper[0]
                                  or (value == upper[0] and upper[1])):
            return False
    for uid, (value, strict) in lowers.items():
        if value > _INT_MAX or (strict and value == _INT_MAX):
            return False
        upper = uppers.get(uid)
        if upper is not None:
            # Effective integer ranges: strict ``p > L`` means ``p >= L + 1``
            # and strict ``p < U`` means ``p <= U - 1``.
            lower_eff = value + (1 if strict else 0)
            upper_eff = upper[0] - (1 if upper[1] else 0)
            if lower_eff > upper_eff:
                return False
    for uid, (value, strict) in uppers.items():
        if value < _INT_MIN or (strict and value == _INT_MIN):
            return False
    # A disequality contradicts only when the other facts force the variable to
    # exactly that value (``n != 0`` with ``0 <= n <= 0``).
    for uid, value in disequals:
        if uid in equals:
            continue
        lower_eff = _INT_MIN
        upper_eff = _INT_MAX
        lower = lowers.get(uid)
        upper = uppers.get(uid)
        if lower is not None:
            lower_eff = lower[0] + (1 if lower[1] else 0)
        if upper is not None:
            upper_eff = upper[0] - (1 if upper[1] else 0)
        if lower_eff == upper_eff == value:
            return False
    for uid, keys in matched.items():
        if len(keys) > 1:
            return False
        if keys & negated.get(uid, set()):
            return False
    for pair, val in rel_equals.items():
        if (pair[0], pair[1], val) in rel_disequals:
            return False
        lo = rel_lowers.get(pair)
        hi = rel_uppers.get(pair)
        if lo is not None and (val < lo[0] or (val == lo[0] and lo[1])):
            return False
        if hi is not None and (val > hi[0] or (val == hi[0] and hi[1])):
            return False
    for pair, (lo_val, lo_strict) in rel_lowers.items():
        hi = rel_uppers.get(pair)
        if hi is not None:
            lo_eff = lo_val + (1 if lo_strict else 0)
            hi_eff = hi[0] - (1 if hi[1] else 0)
            if lo_eff > hi_eff:
                return False
    for u, v, val in rel_disequals:
        pair = (u, v)
        if pair in rel_equals:
            continue
        lo = rel_lowers.get(pair)
        hi = rel_uppers.get(pair)
        if lo is not None and hi is not None:
            lo_eff = lo[0] + (1 if lo[1] else 0)
            hi_eff = hi[0] - (1 if hi[1] else 0)
            if lo_eff == hi_eff == val:
                return False
    return True

def _expr_key(node: Node) -> tuple:
    """Structural identity used to compare bound expressions across calls."""
    node = _strip_alias(node)
    if isinstance(node, Lit):
        return ("lit", type(node.value).__name__, node.value)
    if isinstance(node, Var) and node.binding is not None:
        binding = node.binding
        if binding.kind == PRIM:
            return ("prim", binding.name)
        return ("var", binding.uid)
    if isinstance(node, App):
        return ("app", _expr_key(node.func),
                tuple(_expr_key(a) for a in node.args))
    if isinstance(node, Borrow):
        return ("borrow", _expr_key(node.value))
    return ("node", type(node).__name__, id(node))

def _const_beta(expr: Node, offset: int) -> Optional[int]:
    """Representable value of the strict bound ``expr + offset``."""
    const = _const_value(expr)
    if const is None:
        return None
    beta = const + offset
    if beta < _INT_MIN or beta > _INT_MAX:
        return None
    return beta

def _common_stable_bound(lam: Lam, calls: List[App], bounds_by_call, *,
                         decreasing: bool, steps: List[int],
                         paths: Optional[List[list]] = None) -> bool:
    """One stable bound expression shared by every call.

    In the mathematical integers a walk that always moves towards a fixed
    bound terminates.  The bound expression must have the same value at every
    recursive call (a stable expression), which is what makes it a single
    well-founded rank.

    To stay sound under 64-bit signed machine arithmetic:
    * Decreasing walks with step ``-k`` (``k >= 1``) and bound
      ``p > expr + offset`` are safe whenever ``k == 1 and offset == 0`` or
      ``expr`` has a known lower bound ``min_val`` satisfying
      ``min_val + offset + 1 - k >= INT_MIN``.
    * Increasing walks with step ``k > 1`` and bound ``p < expr + offset``
      require ``expr`` to have a known upper bound ``max_val`` satisfying
      ``max_val + offset - 1 + k <= INT_MAX``.
    """

    if decreasing:
        if any(step >= 0 for step in steps):
            return False
    elif any(step <= 0 for step in steps):
        return False
    per_call = []
    call_paths = paths if paths is not None else [[] for _ in calls]
    for call, bounds, step, path in zip(calls, bounds_by_call, steps, call_paths):
        found = {}
        for expr, offset in bounds:
            if _const_value(expr) is not None:
                continue
            expr = _strip_alias(expr)
            if not _stable_limit(expr, call, lam):
                continue
            if decreasing:
                k = -step
                if not (k == 1 and offset == 0):
                    min_val = _expr_min_value(expr, path)
                    if min_val is None or min_val + offset + 1 - k < _INT_MIN:
                        continue
            else:
                k = step
                if k > 1:
                    max_val = _expr_max_value(expr, path)
                    if max_val is None or max_val + offset - 1 + k > _INT_MAX:
                        continue
            found[_expr_key(expr)] = expr
        if not found:
            return False
        per_call.append(found)
    common = set(per_call[0])
    for found in per_call[1:]:
        common &= set(found)
    return bool(common)

def _decreasing_proof(lam: Lam, calls: List[App], steps: List[int],
                      lowers_by_call,
                      paths: Optional[List[list]] = None) -> bool:
    """Prove termination when every call strictly decreases the parameter."""

    # Constant bounds: choose one floor below which the descending walk cannot
    # fall.  The floor also guarantees that the stepped value is representable,
    # so the walk cannot wrap around and keep going.
    floors: List[int] = []
    all_constant = True
    for lowers in lowers_by_call:
        best = None
        for expr, offset in lowers:
            beta = _const_beta(expr, offset)
            if beta is not None and (best is None or beta < best):
                best = beta
        if best is None:
            all_constant = False
            break
        floors.append(best)
    if all_constant:
        base = min(beta + 1 + step for beta, step in zip(floors, steps))
        if base >= _INT_MIN:
            return True

    # Stable non-constant bounds: rank is ``p - lo`` and the call passes every
    # variable of ``lo`` unchanged, so the rank drops by ``-step`` per call.
    return _common_stable_bound(lam, calls, lowers_by_call, decreasing=True,
                                steps=steps, paths=paths)

def _increasing_proof(lam: Lam, calls: List[App], steps: List[int],
                      uppers_by_call,
                      paths: Optional[List[list]] = None) -> bool:
    """Prove termination when every call strictly increases the parameter."""

    ceilings: List[int] = []
    all_constant = True
    for uppers in uppers_by_call:
        best = None
        for expr, offset in uppers:
            beta = _const_beta(expr, offset)
            if beta is not None and (best is None or beta > best):
                best = beta
        if best is None:
            all_constant = False
            break
        ceilings.append(best)
    if all_constant:
        # Rank is ``ceiling - p``; a value >= ceiling means ``ceil`` is beyond
        # the machine range and the ascending walk could wrap.
        ceiling = max(beta + step - 1 for beta, step in zip(ceilings, steps))
        if ceiling <= _INT_MAX:
            return True

    return _common_stable_bound(lam, calls, uppers_by_call, decreasing=False,
                                steps=steps, paths=paths)

def _pattern_child(arg: Node, param_uid: int, path: list) -> bool:
    """Whether *arg* is a pattern-bound inductive subterm of *param*.

    For a match arm ``Node v l r``, the expressions ``l`` and ``r`` are
    structurally smaller than the matched value.  This is the first
    size-change/size-decrease case; it proves direct structural recursion such
    as `rsum` without needing a numeric rank.
    """
    if not isinstance(arg, Var) or arg.binding is None:
        return False
    arg_uid = arg.binding.uid
    for fact, truth in path:
        if not truth or not isinstance(fact, _MatchArmFact):
            continue
        if not isinstance(fact.subject, Var) or fact.subject.binding is None:
            continue
        if fact.subject.binding.uid != param_uid:
            continue
        if any(b is not None and b.uid == arg_uid for b in fact.binders):
            st = prune(fact.subject.type) if fact.subject.type is not None else None
            if isinstance(st, TAdt):
                info = st.variant(str(fact.pattern))
                if info is None:
                    continue
                tag, fields = info
                for (fname, ftype), binder in zip(fields, fact.binders):
                    if binder is None or binder.uid != arg_uid:
                        continue
                    ft = prune(ftype)
                    if isinstance(ft, TAdt) and ft.name == st.name:
                        return True
            # Boolean/list patterns are not represented as ADT binders here;
            # the existing `tail` proof handles list recursion.
    return False

def _collect_foreign_calls(node: Node, path: list,
                           out: List[Tuple[App, list, int]]) -> None:
    """Collect calls to any named function, with path facts."""
    if isinstance(node, Lam):
        return
    if isinstance(node, App):
        b = node.func.binding if isinstance(node.func, Var) else None
        if b is not None and b.kind in (TOP_DEF, LOCAL_DEF):
            out.append((node, list(path), b.uid))
        _collect_foreign_calls(node.func, path, out)
        for a in node.args:
            _collect_foreign_calls(a, path, out)
        return
    if isinstance(node, Block):
        for d in node.defs:
            _collect_foreign_calls(d.value, path, out)
        _collect_foreign_calls(node.body, path, out)
    elif isinstance(node, If):
        _collect_foreign_calls(node.cond, path, out)
        _collect_foreign_calls(node.then, path + [(_if_fact(node.cond, True))], out)
        _collect_foreign_calls(node.else_, path + [(_if_fact(node.cond, False))], out)
    elif isinstance(node, Match):
        _collect_foreign_calls(node.subject, path, out)
        specific = [(pat, arm) for pat, arm in node.arms
                    if _pattern_key(pat) is not None]
        for arm_idx, (pat, arm) in enumerate(node.arms):
            binders = (node.arm_bindings[arm_idx]
                       if arm_idx < len(node.arm_bindings) else ())
            if _pattern_key(pat) is None:
                facts = [(_MatchArmFact(node.subject, other), False)
                         for other, _arm in specific]
            else:
                facts = [(_MatchArmFact(node.subject, pat, binders), True)]
            _collect_foreign_calls(arm, path + facts, out)
    elif isinstance(node, Borrow):
        _collect_foreign_calls(node.value, path, out)

def _function_edges(uid: int, funcs: Dict[int, Lam]) -> Set[int]:
    lam = funcs.get(uid)
    if lam is None:
        return set()
    calls: List[Tuple[App, list, int]] = []
    _collect_foreign_calls(lam.body, [], calls)
    return {target for _call, _path, target in calls
            if target in funcs and target != uid}

def _mutual_structural_proved(lam: Lam, uid: int,
                              funcs: Dict[int, Lam]) -> bool:
    """Prove a mutually recursive single-argument structural SCC."""
    calls: List[Tuple[App, list, int]] = []
    _collect_foreign_calls(lam.body, [], calls)
    if not calls:
        return False
    member = {uid} | {cu for _call, _path, cu in calls if cu in funcs}
    changed = True
    while changed:
        changed = False
        for cu in list(member):
            if cu not in funcs:
                continue
            inner: List[Tuple[App, list, int]] = []
            _collect_foreign_calls(funcs[cu].body, [], inner)
            for _call, _path, target in inner:
                if target in funcs and target not in member:
                    member.add(target)
                    changed = True
    if len(member) < 2:
        return False
    structural = True
    for mu in member:
        ml = funcs.get(mu)
        if ml is None or not ml.param_bindings:
            return False
        m_calls: List[Tuple[App, list, int]] = []
        _collect_foreign_calls(ml.body, [], m_calls)
        for call, path, target in m_calls:
            if target not in member:
                continue
            if len(call.args) < len(ml.param_bindings):
                structural = False
                break
            descended = False
            for pidx, param in enumerate(ml.param_bindings):
                arg = _strip_alias(call.args[pidx])
                if _var_uid(arg) == param.uid:
                    continue
                if _pattern_child(arg, param.uid, path):
                    descended = True
                    continue
                if _tail_of(arg, param.uid):
                    _lower, _upper, nonempty = _path_bounds(param.uid, path)
                    if nonempty:
                        descended = True
                        continue
                structural = False
                break
            if not structural:
                break
            if not descended:
                structural = False
                break
    if structural:
        return True
    # Numeric mutual descent at the same argument position: prove each call
    # moves a bounded rank in one direction.  A call that does not change the
    # argument cannot be part of this proof.
    for mu in member:
        ml = funcs.get(mu)
        if ml is None or len(ml.param_bindings) != 1:
            return False
        param = ml.param_bindings[0]
        m_calls: List[Tuple[App, list, int]] = []
        _collect_foreign_calls(ml.body, [], m_calls)
        member_calls: List[App] = []
        steps: List[int] = []
        lowers_by_call = []
        uppers_by_call = []
        for call, path, target in m_calls:
            if target not in member:
                continue
            step = _step_delta(call.args[0], param.uid)
            if step == 0:
                return False
            lowers, uppers, _nonempty = _path_rank_bounds(param.uid, path)
            member_calls.append(call)
            steps.append(step)
            lowers_by_call.append(lowers)
            uppers_by_call.append(uppers)
        if not member_calls:
            continue
        if all(step < 0 for step in steps):
            if not _decreasing_proof(ml, member_calls, steps, lowers_by_call):
                return False
        elif all(step > 0 for step in steps):
            if not _increasing_proof(ml, member_calls, steps, uppers_by_call):
                return False
        else:
            return False
    return True

_SC_EQ = 1

_SC_STRICT = 2

def _measure_kind(type_or_node) -> Optional[tuple]:
    """A comparable structural measure for a parameter, or None.

    Two positions are comparable only when they have the same kind: structural
    sizes of different data types are still natural numbers, but keeping the
    kinds equal avoids relating a list to an unrelated ADT whose size notion is
    not defined here.
    """
    t = type_or_node
    if t is None:
        return None
    if not isinstance(t, (TCon, TList, TAdt, TVar, TNumVar)):
        t = getattr(t, "type", t)
    if t is None:
        return None
    try:
        t = prune(t)
    except Exception:  # pragma: no cover - defensive: malformed types
        return None
    if isinstance(t, TAdt):
        return ("adt", t.name)
    if isinstance(t, TList):
        return ("list",)
    return None

def _param_measure(lam: Lam, index: int) -> Optional[tuple]:
    if index >= len(lam.param_bindings):
        return None
    return _measure_kind(lam.param_bindings[index].type)

def _root_position(lam: Lam, uid: int) -> Optional[int]:
    for i, binding in enumerate(lam.param_bindings):
        if binding is not None and binding.uid == uid:
            return i
    return None

def _call_graph_edges(caller: Lam, callee: Lam, call: App, path: list) -> dict:
    """Size-change edges for one intra-SCC call site."""
    edges: dict = {}
    targets = callee.param_bindings
    if len(call.args) < len(targets):
        raise ValueError("short application")
    for j, target in enumerate(targets):
        if target is None:
            continue
        target_kind = _measure_kind(target.type)
        if target_kind is None:
            continue
        arg = _strip_alias(call.args[j])
        # Identity edge: the same variable is passed straight through.
        if (isinstance(arg, Var) and arg.binding is not None
                and arg.field_name is None):
            src = _root_position(caller, arg.binding.uid)
            if src is not None and _param_measure(caller, src) == target_kind:
                edges[(src, j)] = _SC_EQ
                continue
        # Strict edge: a pattern-bound ADT field or a non-empty list tail.
        for i, param in enumerate(caller.param_bindings):
            if param is None or _param_measure(caller, i) != target_kind:
                continue
            if _pattern_child(arg, param.uid, path):
                edges[(i, j)] = _SC_STRICT
                break
            if _tail_of(arg, param.uid):
                _lower, _upper, nonempty = _path_bounds(param.uid, path)
                if nonempty:
                    edges[(i, j)] = _SC_STRICT
                    break
    return edges

def _compose_sc_graphs(g1: Tuple[int, int, dict],
                       g2: Tuple[int, int, dict]) -> Tuple[int, int, dict]:
    """Compose ``f -> g`` with ``g -> h`` (returns ``f -> h``)."""
    src, mid, e1 = g1
    mid2, dst, e2 = g2
    assert mid == mid2
    edges: dict = {}
    for (i, k), label1 in e1.items():
        for (k2, j), label2 in e2.items():
            if k != k2:
                continue
            label = _SC_STRICT if (label1 == _SC_STRICT or label2 == _SC_STRICT) \
                else _SC_EQ
            old = edges.get((i, j))
            if old is None or (old == _SC_EQ and label == _SC_STRICT):
                edges[(i, j)] = label
    return (src, dst, edges)

def _graph_key(graph: Tuple[int, int, dict]) -> tuple:
    src, dst, edges = graph
    return (src, dst, tuple(sorted(edges.items())))

def _size_change_terminates(graphs: List[Tuple[int, int, dict]]) -> bool:
    """The size-change termination criterion over one SCC's call graphs."""
    seen = {_graph_key(g): g for g in graphs}
    queue = list(graphs)
    # Composition closure.  Small SCCs reach their closure quickly; the cap is
    # a safety valve so a pathological arity can never make compilation slow.
    limit = 4000
    by_key = {_graph_key(g): g for g in graphs}
    while queue:
        g1 = queue.pop()
        for g2 in list(by_key.values()):
            if g1[1] != g2[0]:
                continue
            composed = _compose_sc_graphs(g1, g2)
            key = _graph_key(composed)
            if key in by_key:
                continue
            if len(by_key) >= limit:
                return False
            by_key[key] = composed
            queue.append(composed)
    # Every idempotent graph in the closure must contain a strict self-edge.
    for (src, dst, edges) in by_key.values():
        if src != dst:
            continue
        square = _compose_sc_graphs((src, dst, edges), (src, dst, edges))
        if _graph_key(square) != _graph_key((src, dst, edges)):
            continue
        if not any(i == j and label == _SC_STRICT
                   for (i, j), label in edges.items()):
            return False
    return bool(by_key)

def _scc_of_func(uid: int, funcs: Dict[int, Lam]) -> List[int]:
    """The SCC (including singletons) of *uid* in the direct-call graph."""
    edges = {u: _function_edges(u, funcs) | ({u} if _self_recursive(u, funcs) else set())
             for u in funcs}
    forward: Set[int] = set()
    stack = [uid]
    while stack:
        cur = stack.pop()
        for nxt in edges.get(cur, ()):
            if nxt not in forward:
                forward.add(nxt)
                stack.append(nxt)
    reverse: Dict[int, Set[int]] = {u: set() for u in funcs}
    for src, dsts in edges.items():
        for dst in dsts:
            reverse.setdefault(dst, set()).add(src)
    backward: Set[int] = set()
    stack = [uid]
    while stack:
        cur = stack.pop()
        for nxt in reverse.get(cur, ()):
            if nxt not in backward:
                backward.add(nxt)
                stack.append(nxt)
    return sorted((forward & backward) | {uid})

def _self_recursive(uid: int, funcs: Dict[int, Lam]) -> bool:
    lam = funcs.get(uid)
    if lam is None:
        return False
    calls: List[App] = []
    _collect_calls(lam.body, uid, calls)
    return bool(calls)

def _scc_calls(members: List[int], funcs: Dict[int, Lam]):
    """All intra-SCC call sites with their path conditions."""
    member_set = set(members)
    out = []
    for uid in members:
        lam = funcs.get(uid)
        if lam is None:
            continue
        calls: List[Tuple[App, list, int]] = []
        _collect_foreign_calls(lam.body, [], calls)
        for call, path, target in calls:
            if target in member_set:
                out.append((uid, call, path, target))
    return out

def _scc_size_change_proved(uid: int, funcs: Dict[int, Lam]) -> bool:
    """Prove the whole SCC containing *uid* with size-change graphs."""
    members = _scc_of_func(uid, funcs)
    if len(members) == 1 and not _self_recursive(members[0], funcs):
        return False
    graphs: List[Tuple[int, int, dict]] = []
    for caller_uid, call, path, target in _scc_calls(members, funcs):
        if not _path_satisfiable(path):
            # The call cannot run; it contributes no transition.
            continue
        caller = funcs.get(caller_uid)
        callee = funcs.get(target)
        if caller is None or callee is None:
            return False
        try:
            edges = _call_graph_edges(caller, callee, call, path)
        except ValueError:
            # Partial application / arity mismatch: a real call we cannot
            # model.  Refusing to prove is the only sound answer.
            return False
        graphs.append((caller_uid, target, edges))
    if not graphs:
        return False
    return _size_change_terminates(graphs)

def _proved_param(lam: Lam, pidx: int, param: Binding,
                  pairs: List[Tuple[App, list]]) -> bool:
    """Whether *param* is a rank variable for every call in *pairs*."""

    # Structural list recursion: the parameter is known non-empty on the path
    # and the recursive argument is its tail.
    structural = True
    for call, path in pairs:
        if pidx >= len(call.args):
            structural = False
            break
        arg = call.args[pidx]
        if _tail_of(arg, param.uid):
            _lower, _upper, nonempty = _path_bounds(param.uid, path)
            if not nonempty:
                structural = False
                break
            continue
        if _pattern_child(arg, param.uid, path):
            continue
        structural = False
        break
    if structural:
        return True

    steps: List[int] = []
    lowers_by_call = []
    uppers_by_call = []
    calls: List[App] = []
    call_paths: List[list] = []
    for call, path in pairs:
        if pidx >= len(call.args):
            return False
        step = _step_delta(call.args[pidx], param.uid)
        if step == 0:
            return False
        lowers, uppers, _nonempty = _path_rank_bounds(param.uid, path)
        calls.append(call)
        call_paths.append(path)
        steps.append(step)
        lowers_by_call.append(lowers)
        uppers_by_call.append(uppers)
    if all(step < 0 for step in steps):
        return _decreasing_proof(lam, calls, steps, lowers_by_call, call_paths)
    if all(step > 0 for step in steps):
        return _increasing_proof(lam, calls, steps, uppers_by_call, call_paths)
    # Calls that move the parameter in both directions cannot share one rank;
    # this is also the shape of a two-branch cycle.
    return False

def _structural_tuple_proved(lam: Lam, pairs: List[Tuple[App, list]]) -> bool:
    """Prove calls by non-increasing arguments with one proper subterm step.

    Each recursive call must keep every argument the same or pass a
    pattern-bound/tail subterm, and at least one argument must strictly
    descend.  The sum of the finite structural sizes then strictly decreases.
    This covers multi-argument and alternating-parameter recursion.
    """
    if not pairs or not lam.param_bindings:
        return False
    for call, path in pairs:
        if len(call.args) < len(lam.param_bindings):
            return False
        descended = False
        for pidx, param in enumerate(lam.param_bindings):
            arg = _strip_alias(call.args[pidx])
            if _var_uid(arg) == param.uid:
                continue
            if _pattern_child(arg, param.uid, path):
                descended = True
                continue
            if _tail_of(arg, param.uid):
                _lower, _upper, nonempty = _path_bounds(param.uid, path)
                if nonempty:
                    descended = True
                    continue
            return False
        if not descended:
            return False
    return True

def _proved_for(lam: Lam, uid: int) -> Tuple[bool, Optional[str]]:
    pairs: List[Tuple[App, list]] = []
    _collect_calls_with_paths(lam.body, uid, [], pairs)
    pairs = [(call, path) for call, path in pairs
             if _path_satisfiable(path)]
    if not pairs:
        return True, None
    for pidx, param in enumerate(lam.param_bindings):
        if _proved_param(lam, pidx, param, pairs):
            return True, param.name
    if _structural_tuple_proved(lam, pairs):
        return True, "structurally decreasing arguments"
    return False, "recursive argument does not strictly decrease a bounded rank"

def _tarjan_function_sccs(funcs: Dict[int, Lam]) -> List[List[int]]:
    """Strongly connected components, callees before callers.

    Iterative Tarjan; emitted in reverse topological order, which for the
    caller -> callee edge direction means sinks (callees) are emitted first.
    """
    edges = {u: sorted(_function_edges(u, funcs)) for u in funcs}
    index: Dict[int, int] = {}
    low: Dict[int, int] = {}
    on_stack: Set[int] = set()
    stack: List[int] = []
    result: List[List[int]] = []
    counter = 0
    for root in sorted(funcs):
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: List[tuple] = [(root, iter(edges.get(root, ())))]
        while work:
            node, iterator = work[-1]
            advanced = False
            for nxt in iterator:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(edges.get(nxt, ()))))
                    advanced = True
                    break
                if nxt in on_stack and index[nxt] < low[node]:
                    low[node] = index[nxt]
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                if low[node] < low[parent]:
                    low[parent] = low[node]
            if low[node] == index[node]:
                comp: List[int] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp.append(member)
                    if member == node:
                        break
                result.append(sorted(comp))
    return result
