"""World-state linearity: world values are threaded through a program
linearly instead of being duplicated or captured."""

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
