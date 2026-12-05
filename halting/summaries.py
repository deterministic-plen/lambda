"""Callee summaries and integer preconditions (PR-7/PR-9):
guard facts, the bounded summary domain, diff facts and the
summary/precondition-based proof rules."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _app_parts, _canonical_uid, _const_int, _const_value, _is_int_type, _iter_defs, _reachable_defs, _strip_alias
from halting.facts import _INT_MAX, _INT_MIN, _MIRROR_OP, _MatchArmFact, _NEGATE_OP, _collect_calls_with_paths, _comparison
from halting.rank import _common_stable_bound, _const_beta, _path_rank_bounds, _path_satisfiable, _step_delta, _tarjan_function_sccs


_LEN_PRIMS = frozenset({
    "str-byte-length", "str-codepoint-length", "str-len",
    "arrayf-length", "arrayi-length", "arrayb-length",
})

_SUMMARY_MAX_RULES = 12

_SUMMARY_MAX_OUTCOMES = 48

_SUMMARY_MAX_DEPTH = 120

_SUMMARY_MAX_OFFSET = 16

class _SummaryLimit(Exception):
    """The restricted fragment gave up (too many paths / rules)."""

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

    A rule ``ret = param + k`` (``k > 0``) is only trusted when its guard keeps
    ``param + k <= INT_MAX`` (e.g. ``param <= limit + off`` with
    ``ceiling + off + k <= INT_MAX``); the symmetric condition applies to
    negative offsets ``k < 0`` relative to ``INT_MIN``.  Zero offsets need no
    bound.  Without this check a caller could use a relation that only holds in
    the mathematical integers, which would be unsound for machine arithmetic.
    """
    if rule.offset == 0:
        return True
    if rule.offset > 0:
        for fact in rule.guard:
            if fact.direction != "<=":
                continue
            # p <= limit + off implies p + k <= ceiling + off + k.
            ceiling = _guard_limit_max(fact.limit)
            if ceiling is not None and ceiling + fact.offset + rule.offset <= _INT_MAX:
                return True
        return False
    # Negative offset: need p + rule.offset >= INT_MIN.
    for fact in rule.guard:
        if fact.direction != ">=":
            continue
        if fact.limit[0] == "const":
            if fact.limit[1] + fact.offset + rule.offset >= _INT_MIN:
                return True
        else:
            # limit is a non-negative length (>= 0); len + off + k >= INT_MIN.
            if fact.offset + rule.offset >= _INT_MIN:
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
                    if abs(offset) > _SUMMARY_MAX_OFFSET:
                        # Keep summary step offsets bounded while supporting
                        # multi-byte/stride cursor advances.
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

def _entry_len_key_offset(expr: Node) -> Optional[Tuple[tuple, int]]:
    """``(("len", param_uid, prim), offset)`` for a (possibly shifted) length atom."""
    node = _strip_alias(expr)
    b, args = _app_parts(node)
    if b is not None and b.kind == PRIM and b.name in _LEN_PRIMS and len(args) == 1:
        inner = _strip_alias(args[0])
        if isinstance(inner, Var) and inner.binding is not None:
            return (("len", inner.binding.uid, b.name), 0)
        return None
    if b is not None and b.kind == PRIM and b.name in ("+", "-") and len(args) == 2:
        base = _entry_len_key_offset(args[0])
        const = _const_value(args[1])
        if base is not None and const is not None:
            delta = const if b.name == "+" else -const
            return (base[0], base[1] + delta)
    return None

def _entry_len_key(expr: Node) -> Optional[tuple]:
    """``("len", param_uid, prim)`` if *expr* is an unshifted length atom, else None."""
    info = _entry_len_key_offset(expr)
    if info is not None and info[1] == 0:
        return info[0]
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
            len_info = _entry_len_key_offset(expr)
            if (len_info is not None and len_info[0] == target_key
                    and len_info[1] + entry_off + 1 >= need_off):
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
            len_info = _entry_len_key_offset(expr)
            if (len_info is not None and len_info[0] == target_key
                    and len_info[1] + entry_off - 1 <= need_off):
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
        call_paths: List[list] = []
        lowers_by_call = []
        uppers_by_call = []
        directions = []
        steps: List[int] = []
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
                steps.append(lo)
            elif hi is not None and hi <= -1:
                directions.append("down")
                steps.append(hi)
            else:
                directions = []
                break
            lowers, uppers, _nonempty = _path_rank_bounds(param.uid, path)
            lowers_by_call.append(lowers)
            uppers_by_call.append(uppers)
            calls.append(call)
            call_paths.append(path)
        if not directions:
            continue
        if all(d == "up" for d in directions):
            if _stable_bound_proof(lam, calls, uppers_by_call, steps,
                                   decreasing=False, paths=call_paths):
                return param.name
        elif all(d == "down" for d in directions):
            if _stable_bound_proof(lam, calls, lowers_by_call, steps,
                                   decreasing=True, paths=call_paths):
                return param.name
    return None

def _stable_bound_proof(lam: Lam, calls: List[App], bounds_by_call,
                        steps: List[int], *, decreasing: bool,
                        paths: Optional[List[list]] = None) -> bool:
    """Constant-or-stable bound proof for summary-derived steps."""
    # A single stable non-constant bound shared by every call is the target
    # case: rank = bound - p (ascending) or p - bound (descending).
    if _common_stable_bound(lam, calls, bounds_by_call, decreasing=decreasing,
                            steps=steps, paths=paths):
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
        return min(beta + 1 + step for beta, step in zip(bests, steps)) >= _INT_MIN
    return max(beta + step - 1 for beta, step in zip(bests, steps)) <= _INT_MAX

def _precondition_proof(lam: Lam, pairs: List[Tuple[App, list]]):
    """Prove termination under a one-sided or relational integer precondition.

    Returns ``(param, direction, target)`` where ``target`` is either:
    * ``("const", threshold)`` for ``param >= threshold`` (decreasing) or
      ``param <= threshold`` (increasing), or
    * ``("param", other_param, offset)`` for ``param >= other_param + offset``
      (decreasing) or ``param <= other_param + offset`` (increasing).

    The proof is: on every recursive-call path, under the precondition, the
    parameter is at least one (or k) steps away from the boundary, so the
    measure stays non-negative and strictly decreases.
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
        paths = [p for _c, p in pairs]
        candidates = _precondition_candidates(param.uid, paths)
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
                                                    paths)
                if ok:
                    return (param, "decreasing", ("const", threshold))
            else:
                ok = _increasing_precondition_holds(param.uid, threshold, steps,
                                                    paths)
                if ok:
                    return (param, "increasing", ("const", threshold))
        # Relational precondition against an invariant Int parameter
        # (e.g. ``i <= lim`` or ``n >= lo``).
        for oidx, other in enumerate(lam.param_bindings):
            if oidx == pidx or not _is_int_type(other.type):
                continue
            if not all(oidx < len(call.args)
                       and _canonical_uid(call.args[oidx]) == other.uid
                       for call, _path in pairs):
                continue
            rel_offsets = _relational_candidates(param.uid, other.uid, paths)
            if decreasing:
                for off in sorted(rel_offsets):
                    if _decreasing_rel_precondition_holds(
                            param, other, off, steps, paths):
                        return (param, "decreasing", ("param", other, off))
            else:
                for off in sorted(rel_offsets, reverse=True):
                    if _increasing_rel_precondition_holds(
                            param, other, off, steps, paths):
                        return (param, "increasing", ("param", other, off))
    return None

def _relational_candidates(param_uid: int, other_uid: int,
                           paths: List[list]) -> List[int]:
    deltas: Set[int] = {0}
    for path in paths:
        for fact, _truth in path:
            cmp = _comparison(fact)
            if cmp is None:
                continue
            _op, left, right = cmp
            if ((_canonical_uid(left) == param_uid
                 and _canonical_uid(right) == other_uid)
                    or (_canonical_uid(right) == param_uid
                        and _canonical_uid(left) == other_uid)):
                deltas.update((-1, 0, 1))
    return sorted(deltas)

def _shift_node(node: Node, offset: int) -> Node:
    if offset == 0:
        return node
    op = "+" if offset > 0 else "-"
    fn = Var(op)
    fn.binding = Binding(op, PRIM)
    return App(fn, [node, Lit(abs(offset))])

def _decreasing_rel_precondition_holds(param: Binding, other: Binding,
                                       offset: int, steps: List[int],
                                       paths: List[list]) -> bool:
    # Unit descent with offset >= 0 ensures param >= other + offset + 1
    # >= INT_MIN + 1 on every recursive call, so param - 1 never underflows.
    if offset < 0 or any(-step != 1 for step in steps):
        return False
    pvar = _param_var_node(param)
    ovar = _param_var_node(other)
    for step, path in zip(steps, paths):
        k = -step
        extra = [
            (_comparison_node(">=", pvar, _shift_node(ovar, offset)), True),
            (_comparison_node("<=", pvar, _shift_node(ovar, offset + k - 1)), True),
        ]
        if _path_satisfiable(list(path) + extra):
            return False
    return True

def _increasing_rel_precondition_holds(param: Binding, other: Binding,
                                       offset: int, steps: List[int],
                                       paths: List[list]) -> bool:
    # Unit ascent with offset <= 0 ensures param <= other + offset - 1
    # <= INT_MAX - 1 on every recursive call, so param + 1 never overflows.
    if offset > 0 or any(step != 1 for step in steps):
        return False
    pvar = _param_var_node(param)
    ovar = _param_var_node(other)
    for step, path in zip(steps, paths):
        k = step
        extra = [
            (_comparison_node("<=", pvar, _shift_node(ovar, offset)), True),
            (_comparison_node(">=", pvar, _shift_node(ovar, offset - k + 1)), True),
        ]
        if _path_satisfiable(list(path) + extra):
            return False
    return True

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
