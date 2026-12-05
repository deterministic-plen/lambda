"""Bounded concrete replay used to produce a recurrent-state
witness for warnings that are not proved terminating."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _is_int_type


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
