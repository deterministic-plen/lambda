"""Defunctionalization verification passes run after the whole module
has been lowered."""

from __future__ import annotations

import math
import os
import re
from typing import Dict, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, Def, EnumLit, If, Lam, ListLit, Lit, Match,
    Node, PARAM, PRIM,
    DataCtor, RecordField, RecordLit, SumLit, TOP_DEF, Var, walk,
)
from analysis import IMPURE_PRIMITIVES, PRIM_ARITY, top_level_order
from errors import CompileError
from parser import OP_CANON
from runtime import RUNTIME_IR_DECLS
from typecheck import (
    BOX, F64, I64, TAdt, TArrayG, TCon, TEnum, TFun, TList, TRecord, TSum, prune,
    rep_of,
)



class VerifyMixin:
    """Defunctionalization verification passes."""

    def _mark_function_values(self, program: Node) -> None:
        """Find function bindings that actually escape as first-class values.

        A function referenced only as the head of a fully applied call can stay
        closure-free; top-level closures are allocated only for this set.
        """

        def visit(n: Node, direct_head: bool = False) -> None:
            if isinstance(n, Var):
                b = n.binding
                if b is not None and b.is_function and not direct_head:
                    self.value_functions.add(b.uid)
                return
            if isinstance(n, App):
                head, args = self.flatten_app(n)
                if isinstance(head, Var) and head.binding is not None \
                        and head.binding.is_function:
                    lam = head.binding.lam
                    arity = len(lam.param_bindings) if lam is not None else 0
                    if len(args) < arity:
                        self.value_functions.add(head.binding.uid)
                    # If the compiler will inline this known higher-order
                    # helper at the call site, its function arguments do not
                    # escape and must not force top-level closure creation.
                    skip_args = set()
                    if (lam is not None and len(args) == arity
                            and not any(getattr(lam, "param_borrows", ()) or ())
                            and self.higher_order_inline_safe(lam)):
                        param_types = getattr(lam, "param_types", ())
                        for idx, a in enumerate(args):
                            pt = prune(param_types[idx]) if idx < len(param_types) else None
                            if isinstance(pt, TFun) and self.inline_lambda_arg(a) is not None:
                                skip_args.add(idx)
                        if not skip_args:
                            skip_args = set()
                    for idx, a in enumerate(args):
                        if idx in skip_args:
                            continue
                        visit(a)
                    return
                visit(head)
                for a in args:
                    visit(a)
                return
            if isinstance(n, Lam):
                visit(n.body)
                return
            if isinstance(n, Block):
                for d in n.defs:
                    if isinstance(d.value, Lam):
                        visit(d.value.body)
                    else:
                        visit(d.value)
                visit(n.body)
                return
            if isinstance(n, If):
                visit(n.cond)
                visit(n.then)
                visit(n.else_)
                return
            if isinstance(n, Match):
                visit(n.subject)
                for _, arm in n.arms:
                    visit(arm)
                return
            if isinstance(n, (RecordLit, SumLit)):
                for a in n.args:
                    visit(a)
                return
            if isinstance(n, RecordField):
                visit(n.value)

        visit(program)

    def verify_tag_dispatch(self, program: Node) -> None:
        """Verify every typed tag dispatch covers exactly the variant set.

        Type checking expands a default arm into every missing variant and
        records ``pattern_tags``.  This pass re-checks the recorded set against
        the subject type, so an under-approximated callee/variant set cannot
        reach a switch whose default would be silently reachable.
        """
        for node in walk(program):
            if not isinstance(node, Match) or node.subject.type is None:
                continue
            st = prune(node.subject.type)
            tags = set(getattr(node, "pattern_tags", ()) or ())
            if isinstance(st, TAdt):
                all_tags = {tag for _v, tag, _fields in st.variants}
            elif isinstance(st, TSum):
                all_tags = {tag for _v, tag, _fields in st.variants}
            else:
                continue
            if tags != all_tags:
                raise CompileError(
                    "tag-dispatch verifier: match arm tags "
                    f"{sorted(tags)} do not cover {st.name} tags "
                    f"{sorted(all_tags)}", node.loc)

    def verify_defunctionalization(self, program: Node) -> None:
        """Check the escape/inline invariants before code generation.

        This is a compiler-internal verifier, not an LLVM pass: it asserts that
        the set produced by ``_mark_function_values`` agrees with the inline
        predicate used for each known higher-order call.  A function value that
        escapes but was not marked is exactly the R1 null-closure class of bug.
        """
        problems: List[str] = []

        def fail(node: Node, msg: str) -> None:
            loc = getattr(node, "loc", None)
            where = f"{loc.source}:{loc.line}:{loc.col}: " if loc else ""
            problems.append(where + msg)

        def visit(n: Node, direct_head: bool = False) -> None:
            if isinstance(n, Var):
                b = n.binding
                if (b is not None and b.is_function and not direct_head
                        and b.uid not in self.value_functions):
                    fail(n, f"function value '{b.name}' escapes without a "
                            f"top-level closure")
                return
            if isinstance(n, App):
                head, args = self.flatten_app(n)
                if isinstance(head, Var) and head.binding is not None \
                        and head.binding.is_function and head.binding.lam is not None:
                    lam = head.binding.lam
                    arity = len(lam.param_bindings)
                    if len(args) < arity and head.binding.uid not in self.value_functions:
                        fail(n, f"partial application of '{head.binding.name}' "
                                f"is not marked as a function value")
                    ptypes = getattr(lam, "param_types", ())
                    # Use a pure copy of the inline predicate here.  Calling
                    # can_inline_higher_order would ensure_function() as a side
                    # effect and change code-generation ordering before codegen.
                    inline = (len(args) == arity
                              and not any(getattr(lam, "param_borrows", ()) or ())
                              and self.higher_order_inline_safe(lam))
                    if inline:
                        has_fn = False
                        for a, pt in zip(args, ptypes):
                            if isinstance(prune(pt), TFun):
                                has_fn = True
                                if self.inline_lambda_arg(a) is None:
                                    inline = False
                                    break
                        inline = inline and has_fn
                    skip_args = set()
                    for idx, a in enumerate(args):
                        pt = prune(ptypes[idx]) if idx < len(ptypes) else None
                        if not isinstance(pt, TFun):
                            continue
                        actual = self.inline_lambda_arg(a)
                        if inline and actual is None:
                            fail(a, "inlined higher-order call has a "
                                    "non-lambda function argument")
                        if inline:
                            skip_args.add(idx)
                        elif (isinstance(a, Var) and a.binding is not None
                                and a.binding.is_function
                                and a.binding.uid not in self.value_functions):
                            fail(a, f"function argument '{a.binding.name}' is "
                                    f"not marked escaping, but the call is "
                                    f"not inlinable")
                    visit(head, direct_head=True)
                    for idx, a in enumerate(args):
                        if idx not in skip_args:
                            visit(a)
                    return
                visit(head)
                for a in args:
                    visit(a)
                return
            if isinstance(n, Lam):
                visit(n.body)
                return
            if isinstance(n, Block):
                for d in n.defs:
                    visit(d.value.body if isinstance(d.value, Lam) else d.value)
                visit(n.body)
                return
            if isinstance(n, If):
                visit(n.cond); visit(n.then); visit(n.else_); return
            if isinstance(n, Match):
                visit(n.subject)
                for _, arm in n.arms:
                    visit(arm)
                return
            if isinstance(n, Borrow):
                visit(n.value)
                return
            for attr in ("args",):
                args = getattr(n, attr, None)
                if args is not None:
                    for a in args:
                        visit(a)

        visit(program)
        if problems:
            raise CompileError(
                "defunctionalization verifier failed:\n  " + "\n  ".join(problems))
