"""Optional program analyses for termination and borrow inference.

These analyses are deliberately conservative and *warnings-first*:

* :func:`check_halting` proves the common structural/numeric recursion pattern
  with a bounded, strictly decreasing rank variable (PR-5/6), size-change
  graphs for structural, mutual and permuting recursion (PR-8), restricted
  callee summaries for the cursor-reader pattern (PR-7), and one-sided integer
  preconditions checked at every visible call site (PR-9).  When it cannot
  prove termination it prints a warning that the program *may* not halt, with
  the recursive call site and, when a bounded concrete replay can confirm it, a
  recurrent input state.  It never turns a program into an error and never
  claims a proof from an unchecked assumption about the initial arguments.
* :func:`infer_borrows` turns a parameter that is inspected but never escapes
  into a borrow.  Explicit ``&`` annotations always win; ``: linear`` forces a
  parameter to stay consuming.

Both passes run after name resolution (and borrow inference after type
inference) so bindings and representation types are available.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

# Primitives that only inspect their arguments.  A parameter passed to one of
# these does not escape the callee.  Scalar arithmetic/comparison is included;
# boxed values cannot reach those operations after type checking.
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

# Primitives that build a new aggregate from their arguments (so passing a
# parameter to them stores it).
STORING_PRIMS = {
    "cons", "arrayf-set", "arrayi-set", "arrayb-set", "array-set",
    "array-of", "array-new", "write-file", "write-bytes", "write-f64s",
    "write-i64s", "fix", "immortalize",
}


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


# ---------------------------------------------------------------------------
# Halting / rank analysis
# ---------------------------------------------------------------------------
# The analysis runs per SCC of the direct-call graph, callees before callers.
# A recursive function is accepted when every direct self-call is either on an
# infeasible path or strictly decreases one common rank.  Paths are symbolic:
# a ``then`` branch adds the guard, the ``else`` branch adds its negation, and
# a ``match`` arm adds "the subject equals this pattern" (a catch-all adds
# "differs from each of the other patterns").  The path conditions serve two
# purposes: infeasible call sites are pruned, and feasible ones contribute the
# bounds of the rank argument.
#
# Rank proofs are unconditional -- no assumption about the initial arguments is
# made -- and they are wrap-safe.  A one-step walk towards a strict bound
# (``p > lo`` with ``p - 1`` and ``lo`` unchanged by the call) cannot overflow
# out of the interval it is approaching, so it is accepted for any stable bound
# expression.  Larger constant steps are accepted only when the implied floor
# or ceiling is representable; non-strict comparisons are shifted to strict ones
# without introducing a step that could wrap.
#
# Values bound by a ``match`` pattern (payload binders, list tails) are not rank
# variables of this simple prover: structural recursion is handled by the
# size-change graphs below (PR-8), which is what makes mutual and permuting
# recursion provable.  A may-not-halt warning is always cheaper than a false
# proof, so unsupported fragments fall back to warnings.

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


def _increments(arg: Node, uid: int) -> bool:
    return _step_delta(arg, uid) > 0


def _decrements(arg: Node, uid: int) -> bool:
    return _step_delta(arg, uid) < 0


def _tail_of(arg: Node, uid: int) -> bool:
    b, args = _app_parts(_strip_alias(arg))
    return (b is not None and b.kind == PRIM and b.name == "tail"
            and len(args) == 1 and _var_uid(_strip_alias(args[0])) == uid)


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


def _path_bounds(param_uid: int, path: list):
    """Return (lower, upper, list_nonempty) facts implied by *path*.

    Literal ``match`` arms contribute an equality bound; a catch-all arm's
    negated equality contributes none (``n != 0`` bounds nothing).
    """

    lower = None
    upper = None
    nonempty = False
    for fact, truth in path:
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


def _path_rank_bounds(param_uid: int, path: list):
    """Strict bound entries for *param_uid* along *path*.

    Returns ``(lowers, uppers, list_nonempty)``; see
    :func:`_strict_comparison_bounds` for the entry format.
    """

    lowers: List[Tuple[Node, int]] = []
    uppers: List[Tuple[Node, int]] = []
    nonempty = False
    for fact, truth in path:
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
                         decreasing: bool, steps: List[int]) -> bool:
    """One stable bound expression shared by every call.

    In the mathematical integers a walk that always moves towards a fixed
    bound terminates.  The bound expression must have the same value at every
    recursive call (a stable expression), which is what makes it a single
    well-founded rank.  Decreasing walks additionally need a *strict* bound
    (``p > lo``): that is the direction where wrapping below the bound must be
    impossible, and a one-step walk from ``p > lo`` never leaves the integers
    between ``lo`` and ``p``.
    """

    if decreasing:
        if any(step != -1 for step in steps):
            return False
    elif any(step <= 0 for step in steps):
        return False
    per_call = []
    for call, bounds in zip(calls, bounds_by_call):
        found = {}
        for expr, offset in bounds:
            if decreasing and offset != 0:
                continue
            if _const_value(expr) is not None:
                continue
            expr = _strip_alias(expr)
            if not _stable_limit(expr, call, lam):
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
                      lowers_by_call) -> bool:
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
    # variable of ``lo`` unchanged, so the rank drops by one per call.
    return _common_stable_bound(lam, calls, lowers_by_call, decreasing=True,
                                steps=steps)


def _increasing_proof(lam: Lam, calls: List[App], steps: List[int],
                      uppers_by_call) -> bool:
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
                                steps=steps)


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


def _mutual_scc(uid: int, funcs: Dict[int, Lam]) -> Set[int]:
    """Return the multi-function SCC containing *uid* (empty if none)."""
    edges = {u: _function_edges(u, funcs) for u in funcs}
    forward: Set[int] = set()
    stack = [uid]
    while stack:
        cur = stack.pop()
        for nxt in edges.get(cur, ()):
            if nxt not in forward:
                forward.add(nxt)
                stack.append(nxt)
    if uid not in forward:
        return set()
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
    scc = (forward & backward) | {uid}
    return scc if len(scc) > 1 else set()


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


# ---------------------------------------------------------------------------
# Size-change graphs (PR-8)
# ---------------------------------------------------------------------------
# The rank proofs above need one decreasing measure shared by every recursive
# call.  Structural, mutual and permuting recursion often has no such single
# measure but is still terminating: the classic size-change termination
# criterion covers it.  A size-change graph for a call site has one row per
# caller parameter and one column per callee parameter; entry ``i -> j`` says
# the value passed to parameter *j* of the callee is no larger (``_SC_EQ``) or
# strictly smaller (``_SC_STRICT``) than the caller's parameter *i*.  Graphs
# compose, and the SCC terminates when every idempotent graph in the
# transitive closure contains a strict self-edge.
#
# Only *structural* measures take part: ADT pattern children and list tails are
# proper subterms (finite depth), so they are well founded without a
# precondition.  Integer positions do not have a bound-free well-founded
# measure (``0, -1, -2, ...`` is infinite), so no graph edge is drawn for them;
# bounded integer recursion is handled by the rank prover instead.  Parameters
# whose type has no structural measure (String, Float, arrays, ...) are only
# related to themselves, which no terminating proof can use, so they are left
# out too.  A call whose argument list is shorter than the callee's arity makes
# the SCC unproved: dropping a real call would be unsound.
#
# Missing edges only lose precision; every real (feasible) intra-SCC call site
# contributes a graph, so the criterion cannot miss a recursive call.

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


# ---------------------------------------------------------------------------
# Function summaries (PR-7, restricted fragment)
# ---------------------------------------------------------------------------
# A summary is a set of *rules* about one function's return value:
#
#   ``ret_field  >= param + offset``   (or the exact ``==`` relation)
#
# valid whenever a guard (a conjunction of comparisons between one parameter
# and a constant or a length atom) holds.  The documented target is the
# cursor-reader pattern:
#
#   read_signed_no s ptr ... =
#       if ptr >= len(s)  then Ret ptr ...
#       else match byte ... Ret (ptr+1) ... | _ -> read_signed_no s (ptr+1) ...
#
# whose summary has the rows ``ptr >= len(s) -> newptr = ptr`` and
# ``ptr < len(s) -> newptr >= ptr + 1``.  A caller can then use the second row
# to prove ``compute_password``'s rank (``len(s) - ptr``) decreases even though
# its recursive argument is ``result_newptr``, a projection of a call result.
#
# This is *not* the full difference-constraint summary domain of the mission
# design.  Deliberately restricted:
#
# * only cursor parameters (``Int``) related to constants or length atoms
#   (``str-byte-length`` / ``str-codepoint-length`` / ``array*-length``);
# * offsets are small (|k| <= 1) and only accepted when the increment is
#   provably free of machine-integer wrap (a strict length/constant bound on
#   the cursor along the same path), so the mathematical relation also holds
#   for the machine value;
# * only single-function SCCs get summaries; mutual-recursion summaries are
#   not computed and callers of such functions simply warn (conservative);
# * a rule is only accepted after a greatest-fixpoint verification: every
#   candidate rule is re-checked on all return paths while the candidate set
#   itself is assumed at recursive calls.  If the iteration does not converge
#   the function gets no summary at all.
#
# Summaries are relational *partial-correctness* facts: they hold whenever the
# function returns.  A caller may only use them for a termination proof when
# the callee's own termination has already been proved unconditionally; the
# caller code below enforces that.
_LEN_PRIMS = frozenset({
    "str-byte-length", "str-codepoint-length", "str-len",
    "arrayf-length", "arrayi-length", "arrayb-length",
})
_SUMMARY_MAX_RULES = 12
_SUMMARY_MAX_OUTCOMES = 48
_SUMMARY_MAX_DEPTH = 120


class _SummaryLimit(Exception):
    """The restricted fragment gave up (too many paths / rules)."""


def _is_int_type(t) -> bool:
    try:
        t = prune(t) if t is not None else None
    except Exception:  # pragma: no cover - defensive
        return False
    return isinstance(t, TCon) and t.name == "Int"


def _limit_key(limit) -> tuple:
    if limit[0] == "const":
        return ("const", limit[1])
    return ("len", limit[1], limit[2])


class _GuardFact:
    """``param >= limit + offset`` or ``param <= limit + offset``.

    ``limit`` is ``("const", value)`` or ``("len", string_param_uid, prim)``.
    """

    __slots__ = ("param_uid", "direction", "limit", "offset")

    def __init__(self, param_uid, direction, limit, offset) -> None:
        self.param_uid = param_uid
        self.direction = direction
        self.limit = limit
        self.offset = offset

    def key(self) -> tuple:
        return (self.param_uid, self.direction, _limit_key(self.limit),
                self.offset)

    def __eq__(self, other) -> bool:
        return isinstance(other, _GuardFact) and self.key() == other.key()

    def __hash__(self) -> int:
        return hash(self.key())

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"_GuardFact({self.param_uid} {self.direction} " \
               f"{self.limit}{self.offset:+d})"


def _negate_guard(fact: _GuardFact) -> _GuardFact:
    if fact.direction == ">=":
        return _GuardFact(fact.param_uid, "<=", fact.limit, fact.offset - 1)
    return _GuardFact(fact.param_uid, ">=", fact.limit, fact.offset + 1)


def _facts_feasible(facts) -> bool:
    """Cheap feasibility for a conjunction of guard facts."""
    lower: Dict[tuple, int] = {}
    upper: Dict[tuple, int] = {}
    for fact in facts:
        key = (fact.param_uid, _limit_key(fact.limit))
        if fact.direction == ">=":
            old = lower.get(key)
            if old is None or fact.offset > old:
                lower[key] = fact.offset
        else:
            old = upper.get(key)
            if old is None or fact.offset < old:
                upper[key] = fact.offset
    for key, low in lower.items():
        high = upper.get(key)
        if high is not None and low > high:
            return False
    return True


def _facts_imply(facts, guard) -> bool:
    """Whether *facts* imply every fact of *guard*."""
    extra = tuple(_negate_guard(g) for g in guard)
    return not _facts_feasible(tuple(facts) + extra)


def _facts_refute(facts, guard) -> bool:
    return not _facts_feasible(tuple(facts) + tuple(guard))


def _guard_limit_max(limit) -> Optional[int]:
    """A representable upper bound for a constant/length limit, if known."""
    if limit[0] == "const":
        return limit[1]
    # A string/array length is a non-negative machine Int no larger than the
    # addressable range, i.e. at most INT_MAX.
    if limit[2] in _LEN_PRIMS:
        return _INT_MAX
    return None


def _guard_wrap_safe(rule: _SummaryRule) -> bool:
    """Whether the summary offset cannot be produced by machine overflow.

    A rule ``ret = param + 1`` is only trusted when its guard keeps the
    parameter strictly below a representable ceiling (so ``param + 1`` cannot
    wrap past ``INT_MAX``); the symmetric condition applies to ``-1``.  Zero
    offsets need no bound.  Without this check a caller could use a relation
    that only holds in the mathematical integers, which would be unsound for
    machine arithmetic.
    """
    if rule.offset == 0:
        return True
    if rule.offset > 0:
        for fact in rule.guard:
            if fact.direction != "<=" or fact.offset > -1:
                continue
            # p <= limit + off with off <= -1 means p < limit, so
            # p + 1 <= limit, which is representable when limit <= INT_MAX.
            ceiling = _guard_limit_max(fact.limit)
            if ceiling is not None and ceiling <= _INT_MAX:
                return True
        return False
    # Negative offset: need p - 1 to stay representable from below.
    for fact in rule.guard:
        if fact.direction != ">=":
            continue
        if fact.limit[0] == "const":
            if fact.limit[1] + fact.offset > _INT_MIN:
                return True
        else:
            # limit is a non-negative length; len + off > INT_MIN holds for
            # any off > INT_MIN.
            if fact.offset > _INT_MIN:
                return True
    return False


def _affine_of(node: Node, param_uids: Set[int]):
    """``base + offset`` for a parameter expression, else None.

    Returns ``(uid, offset)`` (``uid is None`` for a constant).
    """
    node = _strip_alias(node)
    if isinstance(node, Lit) and isinstance(node.value, int) and not isinstance(
            node.value, bool):
        return (None, node.value)
    if isinstance(node, Var) and node.binding is not None:
        if node.binding.uid in param_uids and node.field_name is None:
            return (node.binding.uid, 0)
        return None
    b, args = _app_parts(node)
    if b is not None and b.kind == PRIM and len(args) == 2:
        inner = _affine_of(args[0], param_uids)
        const = _const_value(args[1])
        if inner is not None and const is not None:
            if b.name == "+":
                return (inner[0], inner[1] + const)
            if b.name == "-":
                return (inner[0], inner[1] - const)
    return None


def _limit_of(node: Node, param_uids: Set[int]):
    """``(limit, offset)`` for a constant or a length atom, else None."""
    node = _strip_alias(node)
    const = _const_value(node)
    if const is not None:
        return (("const", const), 0)
    b, args = _app_parts(node)
    if b is not None and b.kind == PRIM and len(args) == 1:
        inner = _strip_alias(args[0])
        if (b.name in _LEN_PRIMS and isinstance(inner, Var)
                and inner.binding is not None
                and inner.binding.uid in param_uids):
            return (("len", inner.binding.uid, b.name), 0)
        return None
    if b is not None and b.kind == PRIM and len(args) == 2:
        base = _limit_of(args[0], param_uids)
        const = _const_value(args[1])
        if base is not None and const is not None and base[0][0] == "len":
            if b.name == "+":
                return (base[0], base[1] + const)
            if b.name == "-":
                return (base[0], base[1] - const)
    return None


def _guards_from_condition(cond: Node, positive: bool,
                           param_uids: Set[int]) -> tuple:
    """Guard facts implied by ``cond`` being true (or false)."""
    cond = _strip_alias(cond)
    b, args = _app_parts(cond)
    if b is not None and b.kind == PRIM:
        if b.name == "and" and positive and len(args) == 2:
            return (_guards_from_condition(args[0], True, param_uids)
                    + _guards_from_condition(args[1], True, param_uids))
        if b.name == "and" and not positive and len(args) == 2:
            return ()
        if b.name == "or" and not positive and len(args) == 2:
            return (_guards_from_condition(args[0], False, param_uids)
                    + _guards_from_condition(args[1], False, param_uids))
        if b.name == "or" and positive and len(args) == 2:
            return ()
        if b.name == "not" and len(args) == 1:
            return _guards_from_condition(args[0], not positive, param_uids)
    cmp = _comparison(cond)
    if cmp is None:
        return ()
    op, left, right = cmp
    if not positive:
        op = _NEGATE_OP[op]
    left_aff = _affine_of(left, param_uids)
    right_aff = _affine_of(right, param_uids)
    left_lim = _limit_of(left, param_uids)
    right_lim = _limit_of(right, param_uids)
    if left_aff is not None and right_lim is not None:
        uid, aoff = left_aff
        limit, loff = right_lim
        if uid is None:
            return ()
        shift = loff - aoff
        return _guard_facts_for_op(uid, op, limit, shift)
    if right_aff is not None and left_lim is not None:
        uid, aoff = right_aff
        limit, loff = left_lim
        if uid is None:
            return ()
        op = _MIRROR_OP[op]
        shift = loff - aoff
        return _guard_facts_for_op(uid, op, limit, shift)
    return ()


def _guard_facts_for_op(uid, op, limit, shift) -> tuple:
    if op == ">=":
        return (_GuardFact(uid, ">=", limit, shift),)
    if op == ">":
        return (_GuardFact(uid, ">=", limit, shift + 1),)
    if op == "<=":
        return (_GuardFact(uid, "<=", limit, shift),)
    if op == "<":
        return (_GuardFact(uid, "<=", limit, shift - 1),)
    if op == "==":
        return (_GuardFact(uid, ">=", limit, shift),
                _GuardFact(uid, "<=", limit, shift))
    return ()


def _guard_facts_from_match(lam: Lam, arm_idx: int, node: Match,
                            positive: bool) -> tuple:
    """Facts for a ``match`` arm; only integer literal arms are supported."""
    if arm_idx >= len(node.arms):
        return ()
    pattern, _arm = node.arms[arm_idx]
    subject = _strip_alias(node.subject)
    if not (isinstance(subject, Var) and subject.binding is not None):
        return ()
    params = {b.uid for b in lam.param_bindings}
    if subject.binding.uid not in params:
        return ()
    if not positive:
        return ()
    if isinstance(pattern, Lit) and isinstance(pattern.value, int) and not \
            isinstance(pattern.value, bool):
        return (_GuardFact(subject.binding.uid, ">=", ("const", pattern.value), 0),
                _GuardFact(subject.binding.uid, "<=", ("const", pattern.value), 0))
    return ()


class _Aff:
    """Exact value ``base + offset`` (``base is None`` means a constant)."""

    __slots__ = ("base", "offset")

    def __init__(self, base, offset) -> None:
        self.base = base
        self.offset = offset


class _Ge:
    """Lower bound ``base + offset`` (base refers to a parameter)."""

    __slots__ = ("base", "offset")

    def __init__(self, base, offset) -> None:
        self.base = base
        self.offset = offset


class _Atom:
    """Opaque parameter identity (used to map length atoms through calls)."""

    __slots__ = ("uid",)

    def __init__(self, uid) -> None:
        self.uid = uid


class _Rec:
    __slots__ = ("fields",)

    def __init__(self, fields) -> None:
        self.fields = fields


_TOP: object = object()


class _SummaryRule:
    """One summary row."""

    __slots__ = ("field", "param_uid", "relation", "offset", "guard")

    def __init__(self, field, param_uid, relation, offset, guard) -> None:
        self.field = field
        self.param_uid = param_uid
        self.relation = relation
        self.offset = offset
        self.guard = tuple(guard)

    def key(self) -> tuple:
        return (self.field, self.param_uid, self.relation, self.offset,
                tuple(sorted(f.key() for f in self.guard)))

    def __eq__(self, other) -> bool:
        return isinstance(other, _SummaryRule) and self.key() == other.key()

    def __hash__(self) -> int:
        return hash(self.key())

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return (f"_SummaryRule({self.field!r} {self.relation} param "
                f"{self.param_uid}{self.offset:+d} under {list(self.guard)!r})")


def _meet_val(a, b):
    """Conservative upper approximation of two abstract values."""
    if a is _TOP or b is _TOP:
        return _TOP
    if isinstance(a, _Aff) and isinstance(b, _Aff):
        if a.base == b.base and a.offset == b.offset:
            return a
        if a.base is not None and a.base == b.base:
            return _Ge(a.base, min(a.offset, b.offset))
        return _TOP
    if isinstance(a, _Ge) and isinstance(b, _Ge):
        if a.base == b.base:
            return _Ge(a.base, min(a.offset, b.offset))
        return _TOP
    if isinstance(a, _Aff) and isinstance(b, _Ge):
        return _meet_val(b, a)
    return _TOP


def _field_val(value, field):
    if isinstance(value, _Rec):
        return value.fields.get(field, _TOP)
    if field is None:
        return value
    return _TOP


def _val_satisfies(value, rule: _SummaryRule) -> bool:
    value = _field_val(value, rule.field)
    if value is _TOP:
        return False
    if isinstance(value, (_Aff, _Ge)):
        if value.base != rule.param_uid:
            return False
        if rule.relation == "eq":
            return isinstance(value, _Aff) and value.offset == rule.offset
        return value.offset >= rule.offset
    return False


class _SummaryEngine:
    """Lazily computed, per-function restricted summaries."""
    def __init__(self, funcs: Dict[int, Lam],
                 mutual_members: Set[int]) -> None:
        self.funcs = funcs
        self.mutual_members = mutual_members
        self.memo: Dict[int, tuple] = {}
        self.in_progress: Set[int] = set()
        self.const_cache: Dict[int, tuple] = {}

    def rules_for(self, uid: int) -> tuple:
        if uid in self.mutual_members or uid not in self.funcs:
            return ()
        if uid in self.memo:
            return self.memo[uid]
        if uid in self.in_progress:
            return ()
        lam = self.funcs[uid]
        self.in_progress.add(uid)
        try:
            rules = self._compute(uid, lam)
        except _SummaryLimit:
            rules = ()
        finally:
            self.in_progress.discard(uid)
        self.memo[uid] = rules
        return rules

    # -- evaluation -----------------------------------------------------
    def _eval(self, node: Node, facts: tuple, ctx, depth: int = 0):
        """Evaluate to a list of ``(facts, abstract value)`` outcomes."""
        if depth > _SUMMARY_MAX_DEPTH:
            raise _SummaryLimit()
        uid = ctx["uid"]
        lam = ctx["lam"]
        param_uids = {b.uid for b in lam.param_bindings}
        env = ctx["env"]
        if isinstance(node, Lit):
            if isinstance(node.value, int) and not isinstance(node.value, bool):
                return [(facts, _Aff(None, node.value))]
            return [(facts, _TOP)]
        if isinstance(node, Var):
            return [(facts, self._eval_var(node, param_uids, env, facts))]
        if isinstance(node, App):
            return self._eval_app(node, facts, ctx, depth)
        if isinstance(node, If):
            pos = _guards_from_condition(node.cond, True, param_uids)
            neg = _guards_from_condition(node.cond, False, param_uids)
            out = []
            out.extend(self._eval(node.then, facts + pos, ctx, depth + 1))
            out.extend(self._eval(node.else_, facts + neg, ctx, depth + 1))
            return self._cap(out)
        if isinstance(node, Match):
            out = []
            for arm_idx, (_pattern, arm) in enumerate(node.arms):
                arm_facts = _guard_facts_from_match(lam, arm_idx, node, True)
                binders = (node.arm_bindings[arm_idx]
                           if arm_idx < len(node.arm_bindings) else ())
                env2 = dict(env)
                for binder in binders or ():
                    if binder is not None:
                        env2[binder.uid] = _TOP
                out.extend(self._eval(arm, facts + arm_facts,
                                      dict(ctx, env=env2), depth + 1))
            return self._cap(out)
        if isinstance(node, Block):
            states = [(facts, dict(env))]
            for d in node.defs:
                if isinstance(d.value, Lam):
                    continue
                if d.binding is None:
                    continue
                new_states = []
                for f, e in states:
                    for f2, v in self._eval(d.value, f,
                                            dict(ctx, env=e), depth + 1):
                        e2 = dict(e)
                        e2[d.binding.uid] = v
                        new_states.append((f2, e2))
                states = self._cap(states=new_states)
            out = []
            for f, e in states:
                out.extend(self._eval(node.body, f, dict(ctx, env=e),
                                      depth + 1))
            return self._cap(out)
        if isinstance(node, Borrow):
            return self._eval(node.value, facts, ctx, depth + 1)
        if isinstance(node, RecordLit):
            states = [(facts, ())]
            for a in node.args:
                new = []
                for f, vals in states:
                    for f2, v in self._eval(a, f, ctx, depth + 1):
                        new.append((f2, vals + (v,)))
                states = self._cap(states=new)
            out = []
            for f, vals in states:
                fields = {name: vals[i] if i < len(vals) else _TOP
                          for i, name in enumerate(node.field_names)}
                out.append((f, _Rec(fields)))
            return out
        if isinstance(node, RecordField):
            base_outs = self._eval(node.value, facts, ctx, depth + 1)
            out = []
            for f, v in base_outs:
                if isinstance(v, _Rec):
                    out.append((f, v.fields.get(node.field_name, _TOP)))
                else:
                    out.append((f, _TOP))
            return out
        return [(facts, _TOP)]

    def _eval_var(self, node: Var, param_uids: Set[int], env, facts):
        binding = node.binding
        if binding is None:
            return _TOP
        if binding.uid in env and node.field_name is None:
            return env[binding.uid]
        if binding.uid in param_uids:
            if node.field_name is not None:
                return _TOP
            if _is_int_type(binding.type):
                return _Aff(binding.uid, 0)
            return _Atom(binding.uid)
        base = env.get(binding.uid)
        if node.field_name is not None:
            if isinstance(base, _Rec):
                return base.fields.get(node.field_name, _TOP)
            return _TOP
        if base is not None:
            return base
        return _TOP

    def _cap(self, outcomes=None, states=None):
        seq = outcomes if outcomes is not None else states
        if len(seq) > _SUMMARY_MAX_OUTCOMES:
            raise _SummaryLimit()
        return seq

    def _eval_prim(self, name, args, facts, ctx, depth):
        states = [(facts, ())]
        for a in args:
            new = []
            for f, vals in states:
                for f2, v in self._eval(a, f, ctx, depth + 1):
                    new.append((f2, vals + (v,)))
            states = self._cap(states=new)
        out = []
        for f, vals in states:
            out.append((f, _prim_value(name, vals)))
            if len(out) > _SUMMARY_MAX_OUTCOMES:
                raise _SummaryLimit()
        return out

    def _eval_app(self, node: App, facts, ctx, depth):
        func = node.func
        lam = ctx["lam"]
        param_uids = {b.uid for b in lam.param_bindings}
        if isinstance(func, Var) and func.binding is not None:
            binding = func.binding
            if binding.kind == PRIM:
                return self._eval_prim(binding.name, node.args, facts, ctx,
                                       depth)
            if binding.uid in self.funcs:
                callee_lam = self.funcs[binding.uid]
                ctor = _constructor_fields(callee_lam)
                if ctor is not None:
                    states = [(facts, ())]
                    for a in node.args:
                        new = []
                        for f, vals in states:
                            for f2, v in self._eval(a, f, ctx, depth + 1):
                                new.append((f2, vals + (v,)))
                        states = self._cap(states=new)
                    out = []
                    for f, vals in states:
                        fields = {name: vals[i] if i < len(vals) else _TOP
                                  for i, name in enumerate(ctor)}
                        out.append((f, _Rec(fields)))
                    return out
                # Ordinary call: evaluate args, then apply the callee rules.
                states = [(facts, ())]
                for a in node.args:
                    new = []
                    for f, vals in states:
                        for f2, v in self._eval(a, f, ctx, depth + 1):
                            new.append((f2, vals + (v,)))
                    states = self._cap(states=new)
                out = []
                for f, arg_vals in states:
                    out.extend(self._apply_rules(binding.uid, arg_vals, f,
                                                 ctx))
                return self._cap(out)
            if binding.kind in (LOCAL_DEF, TOP_DEF):
                return [(facts, _TOP)]
        return [(facts, _TOP)]

    def _rules_for_ctx(self, callee_uid: int, ctx) -> tuple:
        if callee_uid == ctx["uid"]:
            return ctx["assumed"]
        return self.rules_for(callee_uid)

    def _apply_rules(self, callee_uid: int, arg_vals, facts, ctx):
        rules = self._rules_for_ctx(callee_uid, ctx)
        if not rules:
            return [(facts, _TOP)]
        callee_lam = self.funcs.get(callee_uid)
        if callee_lam is None:
            return [(facts, _TOP)]
        instantiated = []
        for rule in rules:
            mapped = _instantiate_rule(rule, callee_lam, arg_vals)
            if mapped is not None:
                instantiated.append(mapped)
        if not instantiated:
            return [(facts, _TOP)]
        # Apply rules one at a time; when a guard is undecided, split the path.
        states = [(facts, _Rec({}), False)]
        for guard, field, value in instantiated:
            new_states = []
            for f, rec, applied in states:
                if guard and not _facts_feasible(tuple(f) + tuple(guard)):
                    continue
                if not guard or _facts_imply(f, guard):
                    fields = dict(rec.fields)
                    fields[field] = _meet_val(fields.get(field, _TOP), value)
                    new_states.append((f, _Rec(fields), True))
                elif _facts_refute(f, guard):
                    new_states.append((f, rec, applied))
                else:
                    fields = dict(rec.fields)
                    fields[field] = _meet_val(fields.get(field, _TOP), value)
                    new_states.append((tuple(f) + tuple(guard), _Rec(fields),
                                       True))
                    neg = tuple(_negate_guard(g) for g in guard)
                    new_states.append((tuple(f) + neg, rec, applied))
            states = self._cap(states=new_states)
        out = []
        for f, rec, applied in states:
            out.append((f, rec if applied else _TOP))
        return self._cap(out)

    # -- candidate generation / verification ----------------------------
    def _candidates(self, uid: int, lam: Lam, assumed: tuple) -> Set[_SummaryRule]:
        ctx = {"uid": uid, "lam": lam, "assumed": assumed, "env": {}}
        outcomes = self._eval(lam.body, (), ctx)
        param_uids = {b.uid for b in lam.param_bindings}
        found: Set[_SummaryRule] = set()
        for facts, value in outcomes:
            facts = tuple(dict.fromkeys(facts))
            if not _facts_feasible(facts):
                continue
            for field, relations in _relations_of(value, lam):
                for relation, param_uid, offset in relations:
                    if param_uid not in param_uids:
                        continue
                    if abs(offset) > 1:
                        # The restricted fragment only summarises unit cursor
                        # advances; larger jumps are not wrap-checked here.
                        continue
                    if relation != "eq" and offset == 0 and not facts:
                        continue
                    guard = tuple(sorted(facts, key=lambda g: g.key()))
                    found.add(_SummaryRule(field, param_uid, relation, offset,
                                           guard))
        if len(found) > _SUMMARY_MAX_RULES:
            raise _SummaryLimit()
        return found

    def _verify(self, uid: int, lam: Lam, rule: _SummaryRule,
                assumed: tuple) -> bool:
        if not _facts_feasible(rule.guard):
            return False
        if not _guard_wrap_safe(rule):
            return False
        ctx = {"uid": uid, "lam": lam, "assumed": assumed, "env": {}}
        try:
            outcomes = self._eval(lam.body, tuple(rule.guard), ctx)
        except _SummaryLimit:
            return False
        if not outcomes:
            return False
        seen_return = False
        for facts, value in outcomes:
            if not _facts_feasible(facts):
                continue
            seen_return = True
            if not _val_satisfies(value, rule):
                return False
        return seen_return

    def _compute(self, uid: int, lam: Lam) -> tuple:
        # Universe of candidate rows: iterate candidate generation under the
        # candidates themselves so rows that only appear on recursive paths
        # are included.
        universe: Set[_SummaryRule] = set()
        assumed: tuple = ()
        for _round in range(4):
            produced = self._candidates(uid, lam, assumed)
            new = produced - universe
            universe |= produced
            assumed = tuple(sorted(universe, key=lambda r: r.key()))
            if not new:
                break
        if not universe or len(universe) > _SUMMARY_MAX_RULES:
            return ()
        # Greatest-fixpoint pruning: assume the whole universe, drop every row
        # that is not verified under the current set, and repeat until stable.
        current = assumed
        for _round in range(6):
            kept = tuple(r for r in current if self._verify(uid, lam, r, current))
            if kept == current:
                break
            current = kept
            if not current:
                return ()
        else:
            return ()
        return current


def _prim_value(name: str, vals):
    if name == "+" and len(vals) == 2:
        a, b = vals
        if isinstance(a, _Aff) and isinstance(b, _Aff):
            if a.base is None and b.base is None:
                return _Aff(None, a.offset + b.offset)
            if a.base is not None and b.base is None:
                return _Aff(a.base, a.offset + b.offset)
            return _TOP
        return _TOP
    if name == "-" and len(vals) == 2:
        a, b = vals
        if isinstance(a, _Aff) and isinstance(b, _Aff):
            if b.base is None and a.base is not None:
                return _Aff(a.base, a.offset - b.offset)
            if a.base is None and b.base is None:
                return _Aff(None, a.offset - b.offset)
            if a.base is not None and a.base == b.base:
                return _Aff(None, a.offset - b.offset)
        return _TOP
    return _TOP


def _constructor_fields(lam: Lam):
    """Field names when *lam* is a product constructor, else None."""
    body = lam.body
    if isinstance(body, Block):
        return None
    if isinstance(body, RecordLit):
        return list(body.field_names)
    return None


def _relations_of(value, lam: Lam):
    """Yield ``(field, [(relation, param_uid, offset)])`` for a value."""
    out = []
    if isinstance(value, _Rec):
        for name, fv in value.fields.items():
            for field, relations in _relations_of(fv, lam):
                out.append((name if field is None else field, relations))
    elif isinstance(value, _Aff):
        if value.base is not None:
            out.append((None, [("eq", value.base, value.offset),
                               ("ge", value.base, value.offset)]))
    elif isinstance(value, _Ge):
        out.append((None, [("ge", value.base, value.offset)]))
    return out


def _instantiate_rule(rule: _SummaryRule, callee_lam: Lam, arg_vals):
    """Map a rule of *callee_lam* onto a call's argument values.

    Returns ``(guard_facts, field, result_value)`` or None when the rule's
    guard cannot be expressed on the caller side.
    """
    index_of: Dict[int, int] = {}
    for i, b in enumerate(callee_lam.param_bindings):
        if b is not None:
            index_of[b.uid] = i
    guard: List[_GuardFact] = []
    for fact in rule.guard:
        idx = index_of.get(fact.param_uid)
        if idx is None or idx >= len(arg_vals):
            return None
        argv = arg_vals[idx]
        if not isinstance(argv, _Aff):
            return None
        if fact.limit[0] == "const":
            c = fact.limit[1]
            limit = ("const", c)
        else:
            sidx = index_of.get(fact.limit[1])
            if sidx is None or sidx >= len(arg_vals):
                return None
            sarg = arg_vals[sidx]
            if not isinstance(sarg, _Atom):
                return None
            limit = ("len", sarg.uid, fact.limit[2])
        if argv.base is None:
            # Constant actual argument: evaluate the guard directly.
            if limit[0] != "const":
                return None
            actual = argv.offset
            shift = fact.offset
            if fact.direction == ">=":
                if not actual >= limit[1] + shift:
                    return None
            else:
                if not actual <= limit[1] + shift:
                    return None
            continue
        guard.append(_GuardFact(argv.base, fact.direction, limit,
                                fact.offset - argv.offset))
    idx = index_of.get(rule.param_uid)
    if idx is None or idx >= len(arg_vals):
        return None
    argv = arg_vals[idx]
    if not isinstance(argv, (_Aff, _Ge)):
        return None
    if argv.base is None:
        if rule.relation != "eq":
            return None
        value = _Aff(None, argv.offset + rule.offset)
    elif rule.relation == "eq" and isinstance(argv, _Aff):
        value = _Aff(argv.base, argv.offset + rule.offset)
    else:
        value = _Ge(argv.base, argv.offset + rule.offset)
    # Wrap safety: a summary offset is only trusted when the callee rule was
    # derived on a strictly bounded cursor (see the module comment).
    return (tuple(guard), rule.field, value)


# ---------------------------------------------------------------------------
# Caller-side use of summaries and PR-9 preconditions
# ---------------------------------------------------------------------------
class _DiffFact:
    """``lhs - rhs >= k`` (or ``<=`` / ``=``) over caller value atoms.

    Atoms are ``(binding_uid, field_name_or_None)``.  These are attached to the
    *normal* path of a call site when a local definition holds a summarised
    call result, so the rank prover can see the argument's change even though
    it is a projection of a call result rather than a syntactic ``(+ p k)``.
    """

    __slots__ = ("lhs", "rhs", "k", "kind")

    def __init__(self, lhs, rhs, k, kind="ge") -> None:
        self.lhs = lhs
        self.rhs = rhs
        self.k = k
        self.kind = kind

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"_DiffFact({self.lhs} - {self.rhs} {self.kind} {self.k})"


def _value_atom(node: Node):
    """Identity of a value: parameter/local binding plus projected field."""
    if not isinstance(node, Var) or node.binding is None:
        return None
    if node.field_name is not None:
        return (node.binding.uid, node.field_name)
    # Plain aliases are followed, but a projection is a distinct value and is
    # returned above before the alias is inlined.
    stripped = _strip_alias(node)
    if isinstance(stripped, Var) and stripped.binding is not None:
        if stripped.field_name is not None:
            return (stripped.binding.uid, stripped.field_name)
        return (stripped.binding.uid, None)
    return None


def _diff_bounds_for(node: Node, param_uid: int, path: list):
    """Derived ``arg - param`` lower/upper bounds from summary diff facts."""
    atom = _value_atom(node)
    if atom is None:
        return None
    lowers: List[int] = []
    uppers: List[int] = []
    for fact, _truth in path:
        if not isinstance(fact, _DiffFact):
            continue
        if fact.lhs == atom and fact.rhs == (param_uid, None):
            if fact.kind in ("ge", "eq"):
                lowers.append(fact.k)
            if fact.kind in ("le", "eq"):
                uppers.append(fact.k)
        elif fact.rhs == atom and fact.lhs == (param_uid, None):
            if fact.kind in ("ge", "eq"):
                uppers.append(-fact.k)
            if fact.kind in ("le", "eq"):
                lowers.append(-fact.k)
    if not lowers and not uppers:
        return None
    return (min(lowers) if lowers else None, max(uppers) if uppers else None)


def _summary_def_facts(def_node: Def, path: list, ctx) -> list:
    """Diff facts contributed by ``name = (callee ...)`` local definitions."""
    if def_node.binding is None or not isinstance(def_node.value, App):
        return []
    call = def_node.value
    if not isinstance(call.func, Var) or call.func.binding is None:
        return []
    callee_uid = call.func.binding.uid
    engine: _SummaryEngine = ctx["engine"]
    if callee_uid in ctx["blocked"]:
        return []
    if ctx["require_proved"]:
        info = ctx["statuses"].get(callee_uid)
        if info is None or info.kind != "proved":
            return []
    rules = engine.rules_for(callee_uid)
    if not rules:
        return []
    callee_lam = engine.funcs.get(callee_uid)
    if callee_lam is None:
        return []
    param_uids = {b.uid for b in callee_lam.param_bindings}
    index_of: Dict[int, int] = {}
    for i, b in enumerate(callee_lam.param_bindings):
        if b is not None:
            index_of[b.uid] = i
    caller_param_uids = {b.uid for b in ctx["lam"].param_bindings}
    result = []
    for rule in rules:
        args_affine = []
        ok = True
        for j in range(len(callee_lam.param_bindings)):
            if j >= len(call.args):
                ok = False
                break
            arg = _strip_alias(call.args[j])
            # Length atoms need the actual argument to be the same string
            # variable; the affine/constant part is what the rule needs.
            args_affine.append(_affine_of(arg, caller_param_uids))
        if not ok:
            continue
        # Check the rule guard is implied by the caller's path.
        guard_ok = True
        for fact in rule.guard:
            idx = index_of.get(fact.param_uid)
            sidx = (index_of.get(fact.limit[1])
                    if fact.limit[0] == "len" else None)
            if idx is None or idx >= len(call.args):
                guard_ok = False
                break
            actual = args_affine[idx]
            if actual is None:
                guard_ok = False
                break
            if fact.limit[0] == "const":
                limit_key = ("const", fact.limit[1])
                limit_label = ("const", fact.limit[1])
            else:
                if sidx is None or sidx >= len(call.args):
                    guard_ok = False
                    break
                sarg = _strip_alias(call.args[sidx])
                satom = _value_atom(sarg)
                if satom is None or satom[1] is not None:
                    guard_ok = False
                    break
                limit_key = ("len", satom[0], fact.limit[2])
                limit_label = ("len", satom[0], fact.limit[2])
            if not _path_entails_guard(path, actual[0], actual[1], fact,
                                       limit_key, limit_label):
                guard_ok = False
                break
        if not guard_ok:
            continue
        rule_idx = index_of.get(rule.param_uid)
        if rule_idx is None or rule_idx >= len(call.args):
            continue
        actual = args_affine[rule_idx]
        if actual is None:
            continue
        lhs = (def_node.binding.uid, rule.field)
        rhs = (actual[0], None)
        total = actual[1] + rule.offset
        kind = "eq" if rule.relation == "eq" else "ge"
        fact = (_DiffFact(lhs, rhs, total, "eq")
                if kind == "eq" else _DiffFact(lhs, rhs, total, "ge"))
        result.append((fact, True))
    if result:
        used = ctx.get("used")
        if used is not None:
            used.add(callee_uid)
    return result


def _path_entails_guard(path: list, base_uid: int, affine_offset: int,
                        fact: _GuardFact, limit_key, limit_label) -> bool:
    """Whether *path* implies a summary guard mapped to a caller parameter.

    The guard is ``base + affine_offset DIR limit + offset``.  Only constant
    and length limits are supported.
    """
    direction = fact.direction
    limit_off = fact.offset - affine_offset
    lowers, uppers, _nonempty = _path_rank_bounds(base_uid, path)
    # A fact with a constant limit is compared after folding the constant into
    # the offset; a length limit is compared by expression identity.
    if limit_key is None:
        return False
    if limit_key[0] == "const":
        need = limit_key[1] + limit_off
        if direction == ">=":
            return _entries_imply_lower(lowers, None, need)
        return _entries_imply_upper(uppers, None, need)
    target_key = ("len", limit_key[1], limit_key[2])
    if direction == ">=":
        return _entries_imply_lower(lowers, target_key, limit_off)
    return _entries_imply_upper(uppers, target_key, limit_off)


def _entry_len_key(expr: Node) -> Optional[tuple]:
    """``("len", param_uid, prim)`` if *expr* is a length atom, else None."""
    node = _strip_alias(expr)
    b, args = _app_parts(node)
    if b is None or b.kind != PRIM or b.name not in _LEN_PRIMS or len(args) != 1:
        return None
    inner = _strip_alias(args[0])
    if isinstance(inner, Var) and inner.binding is not None:
        return ("len", inner.binding.uid, b.name)
    return None


def _entries_imply_lower(entries, target_key, need_off: int) -> bool:
    """Entries are strict lower bounds ``p > expr + entry_off``.

    ``target_key is None`` means a constant target: ``p >= need_off``.
    """
    for expr, entry_off in entries:
        const = _const_value(expr)
        if target_key is None:
            if const is not None:
                beta = const + entry_off
                if beta + 1 >= need_off:
                    return True
        else:
            if (_entry_len_key(expr) == target_key
                    and entry_off + 1 >= need_off):
                return True
    return False


def _entries_imply_upper(entries, target_key, need_off: int) -> bool:
    """Entries are strict upper bounds ``p < expr + entry_off``."""
    for expr, entry_off in entries:
        const = _const_value(expr)
        if target_key is None:
            if const is not None:
                beta = const + entry_off
                if beta - 1 <= need_off:
                    return True
        else:
            if (_entry_len_key(expr) == target_key
                    and entry_off - 1 <= need_off):
                return True
    return False


def _summary_based_proof(lam: Lam, uid: int, engine: _SummaryEngine,
                         statuses: dict, blocked: Set[int]):
    """Try a rank proof that reads callee summaries at local definitions.

    Returns ``(param_name, used_callee_uids)`` or None.  The summaries are
    partial-correctness relations, so collecting them does not require the
    callee to terminate; the caller decides whether to *claim* the proof based
    on the callees' termination status (one root cause -> one warning).
    """
    used: Set[int] = set()
    ctx = {"engine": engine, "lam": lam, "blocked": frozenset(blocked),
           "statuses": statuses, "require_proved": False, "used": used}
    ctx["def_facts"] = lambda d, path: _summary_def_facts(d, path, ctx)
    pairs: List[Tuple[App, list]] = []
    _collect_calls_with_paths(lam.body, uid, [], pairs, ctx=ctx)
    pairs = [(call, path) for call, path in pairs
             if _path_satisfiable(path)]
    if not pairs:
        return None
    try:
        reason = _summary_rank_proof(lam, pairs)
    except _SummaryLimit:
        return None
    if reason is None:
        return None
    return (reason, used)


def _summary_rank_proof(lam: Lam, pairs: List[Tuple[App, list]]) -> Optional[str]:
    """A rank proof whose steps come from summary difference facts.

    Only used after the syntactic rank prover failed, so every call's step is
    expected to be a summary-derived bound (``arg - p >= 1`` or
    ``arg - p <= -1``).  The measure is a path bound of the parameter (a
    length atom or a constant); termination follows because every call either
    leaves the bounded region (so the next call site is infeasible) or
    strictly decreases the rank.
    """
    if not pairs:
        return None
    for pidx, param in enumerate(lam.param_bindings):
        if not _is_int_type(param.type):
            continue
        calls: List[App] = []
        lowers_by_call = []
        uppers_by_call = []
        directions = []
        for call, path in pairs:
            if pidx >= len(call.args):
                directions = []
                break
            bounds = _diff_bounds_for(call.args[pidx], param.uid, path)
            if bounds is None or (bounds[0] is None and bounds[1] is None):
                directions = []
                break
            lo, hi = bounds
            if lo is not None and lo >= 1:
                directions.append("up")
            elif hi is not None and hi <= -1:
                directions.append("down")
            else:
                directions = []
                break
            lowers, uppers, _nonempty = _path_rank_bounds(param.uid, path)
            lowers_by_call.append(lowers)
            uppers_by_call.append(uppers)
            calls.append(call)
        if not directions:
            continue
        if all(d == "up" for d in directions):
            if _stable_bound_proof(lam, calls, uppers_by_call,
                                   decreasing=False):
                return param.name
        elif all(d == "down" for d in directions):
            if _stable_bound_proof(lam, calls, lowers_by_call,
                                   decreasing=True):
                return param.name
    return None


def _stable_bound_proof(lam: Lam, calls: List[App], bounds_by_call, *,
                        decreasing: bool) -> bool:
    """Constant-or-stable bound proof for summary-derived unit steps."""
    # A single stable non-constant bound shared by every call is the target
    # case: rank = bound - p (ascending) or p - bound (descending).
    if _common_stable_bound(lam, calls, bounds_by_call, decreasing=decreasing,
                            steps=[-1] * len(calls) if decreasing
                            else [1] * len(calls)):
        return True
    # Constant bounds: rank is above zero at every call and drops per call.
    bests: List[int] = []
    for bounds in bounds_by_call:
        best = None
        for expr, offset in bounds:
            beta = _const_beta(expr, offset)
            if beta is None:
                return False
            if best is None or (beta < best if decreasing else beta > best):
                best = beta
        if best is None:
            return False
        bests.append(best)
    if decreasing:
        return min(bests) >= _INT_MIN
    return max(bests) <= _INT_MAX


def _precondition_proof(lam: Lam, pairs: List[Tuple[App, list]]):
    """Prove termination under a one-sided precondition on one integer param.

    Returns ``(param, direction, threshold)`` where the precondition is
    ``param >= threshold`` (decreasing walk) or ``param <= threshold``
    (increasing walk), or None.  The proof is: on every recursive-call path,
    under the precondition, the parameter is at least one (or k) steps away
    from the threshold, so the measure stays non-negative and strictly
    decreases.
    """
    if not pairs:
        return None
    for pidx, param in enumerate(lam.param_bindings):
        if not _is_int_type(param.type):
            continue
        steps: List[int] = []
        for call, _path in pairs:
            if pidx >= len(call.args):
                steps = []
                break
            step = _step_delta(call.args[pidx], param.uid)
            if step == 0:
                steps = []
                break
            steps.append(step)
        if not steps:
            continue
        decreasing = all(step < 0 for step in steps)
        increasing = all(step > 0 for step in steps)
        if not decreasing and not increasing:
            continue
        candidates = _precondition_candidates(param.uid, [p for _c, p in pairs])
        # Try the weakest sufficient precondition first: the smallest lower
        # threshold for a descending walk, the largest upper threshold for an
        # ascending one.  This maximises the chance that call sites satisfy it.
        if decreasing:
            candidates = sorted(candidates)
        else:
            candidates = sorted(candidates, reverse=True)
        for threshold in candidates:
            if decreasing:
                ok = _decreasing_precondition_holds(param.uid, threshold, steps,
                                                    [p for _c, p in pairs])
                if ok:
                    return (param, "decreasing", threshold)
            else:
                ok = _increasing_precondition_holds(param.uid, threshold, steps,
                                                    [p for _c, p in pairs])
                if ok:
                    return (param, "increasing", threshold)
    return None


def _precondition_candidates(param_uid: int, paths: List[list]) -> List[int]:
    values: Set[int] = {0}
    for path in paths:
        for fact, truth in path:
            if isinstance(fact, _MatchArmFact):
                if (truth and isinstance(fact.pattern, Lit)
                        and _canonical_uid(fact.subject) == param_uid
                        and _const_int(fact.pattern) is not None):
                    values.add(_const_int(fact.pattern))
                continue
            cmp = _comparison(fact)
            if cmp is None:
                continue
            op, left, right = cmp
            if _canonical_uid(left) == param_uid:
                c = _const_value(right)
            elif _canonical_uid(right) == param_uid:
                c = _const_value(left)
            else:
                c = None
            if c is not None:
                values.add(c)
    out: Set[int] = set()
    for value in values:
        for delta in (-1, 0, 1):
            candidate = value + delta
            if _INT_MIN <= candidate <= _INT_MAX:
                out.add(candidate)
    return sorted(out)


def _comparison_node(op: str, left: Node, right: Node, loc=None) -> App:
    fn = Var(op, loc)
    fn.binding = Binding(op, PRIM, loc=loc)
    return App(fn, [left, right], loc)


def _param_var_node(binding: Binding) -> Var:
    var = Var(binding.name, binding.loc)
    var.binding = binding
    return var


def _decreasing_precondition_holds(param_uid: int, threshold: int,
                                   steps: List[int],
                                   paths: List[list]) -> bool:
    if threshold < _INT_MIN:
        return False
    for step, path in zip(steps, paths):
        k = -step
        # Invariant: the parameter is at least ``threshold``.  A call is only
        # well ranked when it happens at least ``k`` above the threshold, so
        # the violating region is [threshold, threshold + k - 1].  If that
        # region is reachable on the path, the candidate is rejected.
        need_binding = _param_binding_by_uid(path, param_uid)
        if need_binding is None:
            return False
        pvar = _param_var_node(need_binding)
        extra = [
            (_comparison_node(">=", pvar, Lit(threshold)), True),
            (_comparison_node("<=", pvar, Lit(threshold + k - 1)), True),
        ]
        if _path_satisfiable(list(path) + extra):
            return False
    return True


def _increasing_precondition_holds(param_uid: int, threshold: int,
                                   steps: List[int],
                                   paths: List[list]) -> bool:
    if threshold > _INT_MAX:
        return False
    for step, path in zip(steps, paths):
        k = step
        need_binding = _param_binding_by_uid(path, param_uid)
        if need_binding is None:
            return False
        pvar = _param_var_node(need_binding)
        extra = [
            (_comparison_node("<=", pvar, Lit(threshold)), True),
            (_comparison_node(">=", pvar, Lit(threshold - k + 1)), True),
        ]
        if _path_satisfiable(list(path) + extra):
            return False
    return True


def _param_binding_by_uid(path: List[list], param_uid: int) -> Optional[Binding]:
    """Recover a parameter binding from variables occurring on the path."""
    for fact, _truth in path:
        for node in walk(fact) if isinstance(fact, Node) else ():
            if (isinstance(node, Var) and node.binding is not None
                    and node.binding.uid == param_uid):
                return node.binding
        if isinstance(fact, _MatchArmFact):
            for node in walk(fact.subject):
                if (isinstance(node, Var) and node.binding is not None
                        and node.binding.uid == param_uid):
                    return node.binding
    return None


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
    for call, path in pairs:
        if pidx >= len(call.args):
            return False
        step = _step_delta(call.args[pidx], param.uid)
        if step == 0:
            return False
        lowers, uppers, _nonempty = _path_rank_bounds(param.uid, path)
        calls.append(call)
        steps.append(step)
        lowers_by_call.append(lowers)
        uppers_by_call.append(uppers)
    if all(step < 0 for step in steps):
        return _decreasing_proof(lam, calls, steps, lowers_by_call)
    if all(step > 0 for step in steps):
        return _increasing_proof(lam, calls, steps, uppers_by_call)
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


def _collect_calls(node: Node, uid: int, out: List[App]) -> None:
    """Backward-compatible call collection helper (no path information)."""
    pairs: List[Tuple[App, list]] = []
    _collect_calls_with_paths(node, uid, [], pairs)
    out.extend(call for call, _path in pairs)


class _SimUnsupported(Exception):
    """The concrete state simulator does not model this program fragment."""


_SIM_PRIMS = frozenset({
    "+", "-", "*", "%", "==", "!=", "<", "<=", ">", ">=", "and", "or", "not",
})


def _sim_int(value: int) -> int:
    """Wrap to the language's signed 64-bit Int, keeping the replay faithful."""
    value &= (1 << 64) - 1
    if value >= (1 << 63):
        value -= 1 << 64
    return value


def _sim_value(node: Node, env: Dict[int, object]):
    """Evaluate a pure integer/bool expression concretely."""
    if isinstance(node, Lit):
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            return _sim_int(node.value)
        return node.value
    if isinstance(node, Var):
        if node.binding is not None and node.binding.uid in env:
            return env[node.binding.uid]
        raise _SimUnsupported()
    if isinstance(node, Borrow):
        return _sim_value(node.value, env)
    if isinstance(node, If):
        cond = _sim_value(node.cond, env)
        if not isinstance(cond, bool):
            raise _SimUnsupported()
        return _sim_value(node.then if cond else node.else_, env)
    if isinstance(node, Block):
        local = dict(env)
        for d in node.defs:
            if isinstance(d.value, Lam):
                raise _SimUnsupported()
            local[d.binding.uid] = _sim_value(d.value, local)
        return _sim_value(node.body, local)
    if isinstance(node, Match):
        subject = _sim_value(node.subject, env)
        for arm_idx, (pattern, arm) in enumerate(node.arms):
            if isinstance(pattern, Lit):
                if pattern.value != subject:
                    continue
            elif pattern not in ("_", "default"):
                raise _SimUnsupported()
            local = dict(env)
            binders = (node.arm_bindings[arm_idx]
                       if arm_idx < len(node.arm_bindings) else ())
            if binders:
                raise _SimUnsupported()
            return _sim_value(arm, local)
        raise _SimUnsupported()
    if isinstance(node, App):
        if not isinstance(node.func, Var) or node.func.binding is None:
            raise _SimUnsupported()
        binding = node.func.binding
        if binding.kind != PRIM or binding.name not in _SIM_PRIMS:
            raise _SimUnsupported()
        args = [_sim_value(a, env) for a in node.args]
        return _apply_sim_prim(binding.name, args)
    raise _SimUnsupported()


def _apply_sim_prim(name: str, args):
    try:
        if name == "and":
            return bool(args[0]) and bool(args[1])
        if name == "or":
            return bool(args[0]) or bool(args[1])
        if name == "not":
            return not args[0]
        a, b = args[0], args[1]
        if name == "+":
            return _sim_int(a + b)
        if name == "-":
            return _sim_int(a - b)
        if name == "*":
            return _sim_int(a * b)
        if name == "%":
            # C-style (truncating) remainder, as the runtime's srem produces.
            remainder = a % b
            if remainder != 0 and (remainder < 0) != (b < 0):
                remainder -= b
            return _sim_int(remainder)
        if name == "==":
            return a == b
        if name == "!=":
            return a != b
        if name == "<":
            return a < b
        if name == "<=":
            return a <= b
        if name == ">":
            return a > b
        if name == ">=":
            return a >= b
    except (TypeError, ZeroDivisionError, OverflowError):
        raise _SimUnsupported()
    raise _SimUnsupported()


def _sim_step(node: Node, env: Dict[int, object], member_uids: Set[int],
              funcs: Dict[int, Lam]):
    """One concrete transition: ``("call", uid, args)`` or ``("value", v)``."""
    if isinstance(node, Lam):
        raise _SimUnsupported()
    if isinstance(node, App):
        if not isinstance(node.func, Var) or node.func.binding is None:
            raise _SimUnsupported()
        binding = node.func.binding
        if binding.uid in member_uids:
            args = []
            for a in node.args:
                args.append(_sim_value(a, env))
            return ("call", binding.uid, tuple(args))
        if binding.kind == PRIM and binding.name in _SIM_PRIMS:
            return ("value", _apply_sim_prim(
                binding.name, [_sim_value(a, env) for a in node.args]))
        raise _SimUnsupported()
    if isinstance(node, Block):
        local = dict(env)
        for d in node.defs:
            if isinstance(d.value, Lam):
                raise _SimUnsupported()
            local[d.binding.uid] = _sim_value(d.value, local)
        return _sim_step(node.body, local, member_uids, funcs)
    if isinstance(node, If):
        cond = _sim_value(node.cond, env)
        if not isinstance(cond, bool):
            raise _SimUnsupported()
        return _sim_step(node.then if cond else node.else_, env, member_uids,
                         funcs)
    if isinstance(node, Match):
        subject = _sim_value(node.subject, env)
        for arm_idx, (pattern, arm) in enumerate(node.arms):
            if isinstance(pattern, Lit):
                if pattern.value != subject:
                    continue
            elif pattern not in ("_", "default"):
                raise _SimUnsupported()
            binders = (node.arm_bindings[arm_idx]
                       if arm_idx < len(node.arm_bindings) else ())
            if binders:
                raise _SimUnsupported()
            return _sim_step(arm, dict(env), member_uids, funcs)
        raise _SimUnsupported()
    if isinstance(node, Borrow):
        return _sim_step(node.value, env, member_uids, funcs)
    raise _SimUnsupported()


def _recurrent_state_witness(funcs: Dict[int, Lam], uid: int,
                             members: List[int],
                             names: Optional[Dict[int, str]] = None
                             ) -> Optional[str]:
    """Bounded recurrent-set search: replay small integer states.

    Only fully concrete, all-integer SCCs are simulated.  When the deterministic
    state sequence returns to a previous state it is a *confirmed* divergence
    (the transition function is deterministic), so the warning can name the
    initial argument and the recurrent state.  Unsupported fragments and states
    that simply run past the step budget are silently skipped: they are not
    evidence either way.
    """
    member_uids = set(members)
    for mu in members:
        lam = funcs.get(mu)
        if lam is None:
            return None
        if not all(_is_int_type(b.type) for b in lam.param_bindings):
            return None
        if len(lam.param_bindings) > 2:
            return None
    arity = len(funcs[uid].param_bindings)
    if arity == 0 or arity > 2:
        return None
    if arity == 1:
        starts = [(v,) for v in range(-3, 4)]
    else:
        starts = [(a, b) for a in range(-2, 3) for b in range(-2, 3)]
    for start in starts:
        state = (uid, start)
        seen: Dict[tuple, int] = {}
        trace: List[tuple] = []
        try:
            for _step in range(24):
                if state in seen:
                    cycle = trace[seen[state]:]
                    return _format_state_witness(start, cycle, names)
                seen[state] = len(trace)
                trace.append(state)
                step_uid, step_args = state
                lam = funcs[step_uid]
                env = {}
                for binding, value in zip(lam.param_bindings, step_args):
                    env[binding.uid] = value
                outcome = _sim_step(lam.body, env, member_uids, funcs)
                if outcome[0] == "value":
                    break
                _kind, next_uid, next_args = outcome
                if len(next_args) != len(funcs[next_uid].param_bindings):
                    break
                state = (next_uid, tuple(next_args))
        except _SimUnsupported:
            continue
    return None


def _state_text(args) -> str:
    return "(" + ", ".join(str(a) for a in args) + ")"


def _format_state_witness(start, cycle: List[tuple],
                          names: Optional[Dict[int, str]] = None) -> str:
    multi = len({u for (u, _a) in cycle}) > 1

    def entry(uid, args) -> str:
        if multi and names:
            return f"{names.get(uid, '?')}{_state_text(args)}"
        return _state_text(args)

    parts = [entry(u, a) for (u, a) in cycle]
    first = parts[0]
    return ("recurrent state " + first + " -> "
            + " -> ".join(parts[1:] + [first])
            + f" (entered from initial state {_state_text(start)})")


def compute_halting_summaries(program: Node) -> Dict[str, List[dict]]:
    """Return the restricted PR-7 summaries computed for *program*.

    Exposed for tests and tools: maps a function name to a list of rows
    ``{"field", "relation", "param", "offset", "guard"}`` where a guard entry
    is ``{"param", "direction", "limit", "offset"}`` and ``limit`` is either
    ``{"const": n}`` or ``{"len": "<string param name>"}``.  Only rules whose
    guard already holds may be used; a caller additionally needs the callee to
    be proved terminating (the analysis enforces both).
    """
    reachable = _reachable_defs(program)
    funcs: Dict[int, Lam] = {}
    names: Dict[int, str] = {}
    for node in _iter_defs(program):
        if (isinstance(node, Def) and node.binding is not None
                and node.binding.uid in reachable
                and isinstance(node.value, Lam)):
            funcs[node.binding.uid] = node.value
            names[node.binding.uid] = node.name
    if not funcs:
        return {}
    sccs = _tarjan_function_sccs(funcs)
    mutual = {u for scc in sccs if len(scc) > 1 for u in scc}
    engine = _SummaryEngine(funcs, mutual)
    out: Dict[str, List[dict]] = {}
    for uid, name in names.items():
        if uid not in funcs:
            continue
        try:
            rules = engine.rules_for(uid)
        except _SummaryLimit:  # pragma: no cover - defensive
            continue
        rows = []
        lam = funcs[uid]
        uid_names = {}
        for binding in lam.param_bindings:
            if binding is not None:
                uid_names[binding.uid] = binding.name
        for rule in rules:
            guard = []
            for fact in rule.guard:
                if fact.limit[0] == "const":
                    limit = {"const": fact.limit[1]}
                else:
                    limit = {"len": uid_names.get(fact.limit[1], "?")}
                guard.append({
                    "param": uid_names.get(fact.param_uid, "?"),
                    "direction": fact.direction,
                    "limit": limit,
                    "offset": fact.offset,
                })
            rows.append({
                "field": rule.field,
                "relation": "=" if rule.relation == "eq" else ">=",
                "param": uid_names.get(rule.param_uid, "?"),
                "offset": rule.offset,
                "guard": guard,
            })
        if rows:
            out[name] = rows
    return out


class _TermInfo:
    """Termination verdict for one function."""

    __slots__ = ("kind", "reason", "precondition", "checked", "violations",
                 "witness_loc", "used")

    def __init__(self, kind: str) -> None:
        self.kind = kind          # none / proved / conditional / unproved / suppressed
        self.reason = ""
        self.precondition = None  # e.g. ("n", ">=", 0)
        self.checked = 0
        self.violations: list = []
        self.witness_loc = None
        self.used: Set[int] = set()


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


def _arg_const_bounds(arg: Node, path: list, param_uids: Set[int]):
    """Constant lower/upper bounds of a call argument from path facts."""
    affine = _affine_of(arg, param_uids)
    if affine is None:
        return None
    uid, offset = affine
    if uid is None:
        return (offset, offset)
    lowers, uppers, _nonempty = _path_rank_bounds(uid, path)
    low = None
    high = None
    for expr, entry_off in lowers:
        const = _const_value(expr)
        if const is None:
            continue
        effective = const + entry_off + 1
        low = effective if low is None else max(low, effective)
    for expr, entry_off in uppers:
        const = _const_value(expr)
        if const is None:
            continue
        effective = const + entry_off - 1
        high = effective if high is None else min(high, effective)
    return (None if low is None else low + offset,
            None if high is None else high + offset)


def _precondition_call_sites(program: Node, funcs: Dict[int, Lam], uid: int,
                             pidx: int, direction: str, threshold: int):
    """Check every entry call of *uid* against a precondition.

    Returns ``(checked_count, violations)`` where a violation is
    ``(call, lower_bound_or_None, upper_bound_or_None)``.  Calls inside *uid*
    itself are excluded: those are covered by the rank argument.  A call whose
    argument cannot be bounded is a violation (the proof cannot be applied).
    """
    entries: List[Tuple[App, list, Optional[Lam]]] = []
    seen: Set[int] = set()

    def add_calls(node: Node, lam: Optional[Lam]) -> None:
        calls: List[Tuple[App, list, int]] = []
        _collect_foreign_calls(node, [], calls)
        for call, path, target in calls:
            if target != uid or id(call) in seen:
                continue
            seen.add(id(call))
            entries.append((call, path, lam))

    if isinstance(program, Block):
        for d in program.defs:
            if not isinstance(d.value, Lam):
                add_calls(d.value, None)
        add_calls(program.body, None)
    lam_ids = {id(lam) for lam in funcs.values()}
    for caller_uid, lam in funcs.items():
        if caller_uid == uid:
            continue
        add_calls(lam.body, lam)
    # Anonymous lambdas that are not named definitions: their call sites have
    # no caller parameter context, so the argument cannot be bounded.
    for node in walk(program):
        if isinstance(node, Lam) and id(node) not in lam_ids:
            add_calls(node.body, None)

    checked = 0
    violations: List[Tuple[App, Optional[int], Optional[int]]] = []
    for call, path, lam in entries:
        if not _path_satisfiable(path):
            continue
        checked += 1
        if len(call.args) <= pidx:
            violations.append((call, None, None))
            continue
        param_uids = ({b.uid for b in lam.param_bindings}
                      if lam is not None else set())
        bounds = _arg_const_bounds(call.args[pidx], path, param_uids)
        if bounds is None:
            violations.append((call, None, None))
            continue
        low, high = bounds
        if direction == "decreasing":
            if low is not None and low >= threshold:
                continue
            violations.append((call, low, high))
        else:
            if high is not None and high <= threshold:
                continue
            violations.append((call, low, high))
    return checked, violations


def _binding_used_as_value(program: Node, uid: int) -> bool:
    """Whether a function binding is used other than as a direct call target.

    A conditional proof is only valid when every call site can be checked; a
    function that escapes as a value (alias, partial application, argument,
    return, constructor field, ...) can be called through a path the analysis
    cannot see, so its precondition cannot be verified at the call.
    """
    total = 0
    direct = 0
    for node in walk(program):
        if isinstance(node, Var) and node.binding is not None \
                and node.binding.uid == uid:
            total += 1
    for node in walk(program):
        if (isinstance(node, App) and isinstance(node.func, Var)
                and node.func.binding is not None
                and node.func.binding.uid == uid):
            direct += 1
    # The definition's own binding var does not occur in the AST; the initial
    # occurrence inside the definition is not counted by ``walk`` either.
    return total > direct


def _precondition_text(param: Binding, direction: str, threshold: int) -> str:
    op = ">=" if direction == "decreasing" else "<="
    return f"{param.name} {op} {threshold}"


def _describe_call_arg(param: Binding, low, high) -> str:
    if low is not None and high is not None and low == high:
        return f"{param.name} = {low}"
    if low is not None and high is not None:
        return f"{param.name} in [{low}, {high}]"
    if low is not None:
        return f"{param.name} >= {low}"
    if high is not None:
        return f"{param.name} <= {high}"
    return f"an unproved {param.name}"


def check_halting(program: Node, source: str = "<input>",
                  enabled: bool = True, explain: bool = False) -> List[str]:
    """Warn about recursive functions whose termination cannot be shown.

    The analysis is warning-only and never claims a proof it cannot justify.
    It proves, per SCC of the direct-call graph and callees first:

    * path-sensitive bounded ranks and structural descent (PR-5/6);
    * size-change graphs with the idempotent-closure criterion (PR-8);
    * rank descent through restricted function summaries (PR-7);
    * termination under a one-sided integer precondition, checked at every
      entry call site (PR-9).

    A function is *proved* when its own recursion is well founded; callees are
    handled by their own SCC first.  A summary-based caller proof is only
    counted when the summarised callees are themselves proved unconditionally,
    so the "one root cause -> one warning" rule holds.  Anything outside the
    fragment is a warning: the program is never rejected.
    """

    if not enabled:
        return []
    messages: List[str] = []
    reachable = _reachable_defs(program)
    funcs: Dict[int, Lam] = {}
    names: Dict[int, str] = {}
    ordered_defs: List[Def] = []
    for node in _iter_defs(program):
        if (isinstance(node, Def) and node.binding is not None
                and node.binding.uid in reachable
                and isinstance(node.value, Lam)):
            uid = node.binding.uid
            funcs[uid] = node.value
            names[uid] = node.name
            ordered_defs.append(node)
    if not funcs:
        return []
    sccs = _tarjan_function_sccs(funcs)
    mutual_members: Set[int] = {uid for scc in sccs if len(scc) > 1
                                for uid in scc}
    engine = _SummaryEngine(funcs, mutual_members)
    statuses: Dict[int, _TermInfo] = {}

    def self_pairs(lam: Lam, uid: int) -> List[Tuple[App, list]]:
        pairs: List[Tuple[App, list]] = []
        _collect_calls_with_paths(lam.body, uid, [], pairs)
        return [(call, path) for call, path in pairs
                if _path_satisfiable(path)]

    for scc in sccs:
        members = list(scc)
        recursive = (len(members) > 1
                     or any(_self_recursive(u, funcs) for u in members))
        if not recursive:
            for uid in members:
                statuses[uid] = _TermInfo("none")
            continue
        if len(members) == 1:
            uid = members[0]
            lam = funcs[uid]
            pairs = self_pairs(lam, uid)
            info = _TermInfo("unproved")
            if not pairs:
                info.kind = "proved"
                info.reason = "no feasible recursive call"
                statuses[uid] = info
                continue
            info.witness_loc = pairs[0][0].loc
            proved, reason = _proved_for(lam, uid)
            if proved:
                info.kind = "proved"
                info.reason = reason or "structural descent"
                statuses[uid] = info
                continue
            if _scc_size_change_proved(uid, funcs):
                info.kind = "proved"
                info.reason = "size-change graph closure"
                statuses[uid] = info
                continue
            try:
                summary = _summary_based_proof(lam, uid, engine, statuses,
                                               {uid})
            except Exception:  # pragma: no cover - warning analysis safety net
                # The halting analysis is warning-only: an internal bug in the
                # optional summary fragment must never fail compilation.  It
                # falls back to "not proved" (a warning), never to a proof.
                summary = None
            if summary is not None:
                summary_reason, used = summary
                info.used = used
                unproved_used = [u for u in used
                                 if statuses.get(u) is None
                                 or statuses[u].kind != "proved"]
                if not unproved_used:
                    info.kind = "proved"
                    info.reason = summary_reason
                    info.used = used
                    statuses[uid] = info
                    continue
                # The caller's own recursion is fine; the root cause is the
                # unproved callee, which is/will be reported.  Do not cascade.
                info.kind = "suppressed"
                info.reason = "unproved callee summary"
                statuses[uid] = info
                continue
            info.reason = reason
            pre = _precondition_proof(lam, pairs)
            if pre is not None:
                param, direction, threshold = pre
                pidx = lam.param_bindings.index(param)
                checked, violations = _precondition_call_sites(
                    program, funcs, uid, pidx, direction, threshold)
                info.checked = checked
                info.violations = violations
                info.precondition = (param, direction, threshold)
                if not violations:
                    if _binding_used_as_value(program, uid):
                        # Indirect call sites exist that the check cannot see.
                        info.precondition = None
                        info.reason = (
                            "termination holds only under the precondition "
                            f"'{_precondition_text(param, direction, threshold)}'"
                            ", but the function is used as a value so its call "
                            "sites cannot be checked")
                        statuses[uid] = info
                        continue
                    info.kind = "conditional"
                    statuses[uid] = info
                    continue
            statuses[uid] = info
            continue
        # Mutual recursion: the whole SCC shares one termination argument.
        leader = funcs[members[0]]
        proved = False
        reason = "mutual recursion has no proved decreasing edge"
        if _mutual_structural_proved(leader, members[0], funcs):
            proved = True
            reason = "mutual structural descent"
        elif _scc_size_change_proved(members[0], funcs):
            proved = True
            reason = "size-change graph closure"
        for uid in members:
            if proved:
                info = _TermInfo("proved")
                info.reason = reason
            else:
                # One root cause, one warning: a member whose *own* direct
                # recursion is proved does not get a second warning.  The
                # unproved member that carries the cycle is reported instead.
                lam = funcs[uid]
                pairs = self_pairs(lam, uid)
                direct, direct_reason = _proved_for(lam, uid) if pairs \
                    else (False, None)
                if direct:
                    info = _TermInfo("proved")
                    info.reason = direct_reason or "structural descent"
                else:
                    info = _TermInfo("unproved")
                    info.reason = reason
            lam = funcs[uid]
            foreign: List[Tuple[App, list, int]] = []
            _collect_foreign_calls(lam.body, [], foreign)
            for call, path, target in foreign:
                if target in mutual_members:
                    info.witness_loc = call.loc
                    break
            statuses[uid] = info

    # Structural equality of preconditioned functions is checked against the
    # call graph; a violation is reported where the unproved recursive loop is
    # defined (one warning per function, no cascade).
    for node in ordered_defs:
        uid = node.binding.uid
        info = statuses.get(uid)
        if info is None or info.kind in ("none", "proved", "suppressed"):
            continue
        name = node.name
        loc = node.loc
        if info.kind == "conditional":
            if explain and info.precondition is not None:
                param, direction, threshold = info.precondition
                text = _precondition_text(param, direction, threshold)
                print(f"halting: '{name}' proved under precondition '{text}' "
                      f"by descent on parameter '{param.name}' "
                      f"({info.checked} call site"
                      f"{'' if info.checked == 1 else 's'} checked)",
                      file=__import__("sys").stderr)
            continue
        if info.kind == "unproved" and info.precondition is not None:
            param, direction, threshold = info.precondition
            text = _precondition_text(param, direction, threshold)
            witness = ""
            if info.violations:
                call, low, high = info.violations[0]
                cloc = call.loc
                where = (f"{cloc.source}:{cloc.line}:{cloc.col}"
                         if cloc is not None else "<unknown>")
                witness = (f"; witness: call at {where} passes "
                           f"{_describe_call_arg(param, low, high)}, outside "
                           f"the proved precondition {text}")
            messages.append(
                f"{loc.source}:{loc.line}:{loc.col}: warning: recursion in "
                f"'{name}' may not halt (the proof needs the precondition "
                f"'{text}', which a call site does not satisfy){witness}; "
                f"guard the call so the precondition holds, or add a base "
                f"case covering the remaining inputs")
            continue
        witness = ""
        if info.witness_loc is not None:
            wl = info.witness_loc
            witness = (f"; witness: recursive call at {wl.source}:{wl.line}:"
                       f"{wl.col} has no proved decreasing rank or exit "
                       f"precondition")
        elif uid in mutual_members:
            witness = ("; witness: mutual call cycle has no proved "
                       "decreasing edge")
        if info.precondition is None:
            try:
                recurrent = _recurrent_state_witness(
                    funcs, uid, _scc_of_func(uid, funcs), names)
            except Exception:  # pragma: no cover - simulator safety valve
                recurrent = None
            if recurrent:
                witness += f"; {recurrent}"
        messages.append(
            f"{loc.source}:{loc.line}:{loc.col}: warning: recursion in "
            f"'{name}' may not halt ({info.reason}){witness}; add a base "
            f"case with a strictly decreasing, bounded rank variable, or "
            f"restructure as a structural fold")

    if explain:
        for node in ordered_defs:
            uid = node.binding.uid
            info = statuses.get(uid)
            if info is None:
                continue
            if info.kind == "proved":
                if not info.reason or info.reason == "no feasible recursive call":
                    continue
                if info.reason == "size-change graph closure":
                    print(f"halting: '{node.name}' proved by "
                          f"size-change graph closure", file=__import__("sys").stderr)
                elif info.reason == "mutual structural descent":
                    print(f"halting: '{node.name}' proved by mutual "
                          f"structural descent", file=__import__("sys").stderr)
                elif info.used:
                    used_names = ", ".join(names.get(u, "?")
                                           for u in sorted(info.used))
                    print(f"halting: '{node.name}' proved by descent on "
                          f"parameter '{info.reason}' using summary of "
                          f"{used_names}", file=__import__("sys").stderr)
                else:
                    print(f"halting: '{node.name}' proved by descent on "
                          f"parameter '{info.reason}'",
                          file=__import__("sys").stderr)
            elif info.kind == "unproved":
                print(f"halting: '{node.name}' not proved: {info.reason}",
                      file=__import__("sys").stderr)

    for msg in messages:
        print(msg, file=__import__("sys").stderr)
    return messages


# ---------------------------------------------------------------------------
# Borrow inference
# ---------------------------------------------------------------------------
# Uses are classified from the inside out.  A parameter is borrowable when it
# is only inspected: read by a primitive, compared, or passed to a parameter
# that is itself inferred borrowed.  Returning it, capturing it in a closure,
# storing it in a list/constructor/array, or passing it to a consuming
# function makes it escape.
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

# ---------------------------------------------------------------------------
# Typed-mode linear array discipline (Mission PR-15)
# ---------------------------------------------------------------------------
# Flat mutable arrays (ArrayF/ArrayI/ArrayB) are single-owner handles in typed
# mode: ``array*-set`` consumes its first argument and returns the same buffer.
# This pass is a *static analysis* over the resolved, type-inferred AST, not a
# linear type system:
#
# * ownership is flow sensitive inside one function body (statement boundaries
#   and branches) and interprocedural through a consumption fixpoint over the
#   call graph (recursive groups included, so recursive functions are checked
#   instead of skipped);
# * a parameter is "consuming" when its body passes it to a destructive
#   primitive, forwards it to a consuming parameter, or returns it;
# * nested closures are covered by a capture-effect analysis (read / consume /
#   escape) plus an ordering check for directly called closures.
ARRAY_CONSUMING_PRIMS = frozenset({"arrayf-set", "arrayi-set", "arrayb-set"})

# Primitives that only read an array argument (they never take ownership).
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


# Capture effects -----------------------------------------------------------
# A closure's captured array can be *read*, *consumed* (moved through a
# destructive primitive or consuming callee) or *escape* (stored, returned or
# passed on as a value).  Only read-only captures can safely stay aliases; a
# closure that consumes or stores a captured linear handle is rejected.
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


# ---------------------------------------------------------------------------
# World linearity
# ---------------------------------------------------------------------------
def _is_world(t) -> bool:
    t = prune(t) if t is not None else None
    return isinstance(t, TCon) and t.name == "World"


def check_world_linearity(program: Node) -> int:
    """Enforce the nominal, consumed-world discipline.

    World objects are linear per step: no alias bindings, no passing one world
    twice to the same call, no storing a world in a container, and no returning
    a parameter without an explicit ``world-clone``.  Array-style use-after-
    consume is already rejected by code generation; this pass closes the alias
    and retention holes that type inference alone cannot see.
    """

    errors: List[TypeError_] = []

    def fail(message: str, loc) -> None:
        errors.append(TypeError_(message, loc))

    # Alias bindings and storing constructors.
    for d in _iter_defs(program):
        if d.binding is None or not _is_world(d.binding.type):
            continue
        if isinstance(d.value, Var) and _is_world(d.value.type):
            fail(
                f"world value '{d.name}' aliases another world; worlds are "
                f"linear per step (use world-clone only to retain a snapshot)",
                d.loc)
        if isinstance(d.value, Borrow):
            fail(f"cannot bind a borrow of a world as '{d.name}'", d.loc)

    # A world parameter must not be retained in a closure either: a closure can
    # outlive the linear step and would silently alias the world state.
    for n in walk(program):
        if isinstance(n, Lam):
            for cap in getattr(n, "captures", ()):
                if _is_world(getattr(cap, "type", None)):
                    fail(
                        f"a world parameter cannot be captured by a nested "
                        f"lambda; keep world state linear (use world-clone for "
                        f"an explicit snapshot)", n.loc)
    for n in walk(program):
        if isinstance(n, App):
            seen = set()
            for a in n.args:
                if not (isinstance(a, Var) and _is_world(a.type)):
                    continue
                if a.binding is None:
                    continue
                if a.binding.uid in seen:
                    fail(
                        "the same world value is passed twice to one call; "
                        "worlds are consumed once per step", a.loc)
                seen.add(a.binding.uid)
            func = n.func
            if (isinstance(func, Var) and func.binding is not None
                    and func.binding.kind == PRIM
                    and func.binding.name in ("cons", "array-set", "array-new",
                                              "array-of")
                    and any(_is_world(a.type) for a in n.args)):
                fail("cannot store a world in a container; worlds are nominal "
                     "linear state", n.loc)
        if isinstance(n, (DataCtor, RecordLit, SumLit)):
            if any(_is_world(a.type) for a in getattr(n, "args", ())):
                fail("cannot store a world in a nominal value", n.loc)

    # Returning a world parameter without cloning retains the previous state.
    # Check every branch of the function's tail position, not only a bare
    # final Var: `if ... then w else w` and `match ... w` are equally aliases.
    def tail_positions(node: Node):
        while isinstance(node, Block):
            node = node.body
        if isinstance(node, If):
            yield from tail_positions(node.then)
            yield from tail_positions(node.else_)
            return
        if isinstance(node, Match):
            for _, arm in node.arms:
                yield from tail_positions(arm)
            return
        yield node

    for n in walk(program):
        if not isinstance(n, Lam):
            continue
        param_uids = {b.uid for b in n.param_bindings}
        for tail in tail_positions(n.body):
            if (isinstance(tail, Var) and tail.binding is not None
                    and tail.binding.uid in param_uids
                    and _is_world(tail.type)):
                fail(
                    "returning a world parameter without world-clone retains "
                    "the previous state; use world-clone for an explicit "
                    "snapshot", tail.loc)

    for err in errors[:20]:
        raise err
    return len(errors)

