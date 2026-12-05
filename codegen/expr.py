"""Expression lowering: literals, variables, blocks, if/match dispatch,
applications, tail calls and the direct-call ABI."""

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

from .common import ArenaCleanup, FunctionInfo, Storage, Val, float_const


class ExprMixin:
    """Expression lowering: literals, variables, control flow and calls."""

    def compile(self, node: Node, is_tail: bool = False) -> Optional[Val]:
        if isinstance(node, RecordLit):
            return self.compile_record(node)
        if isinstance(node, DataCtor):
            return self.compile_data_ctor(node)
        if isinstance(node, SumLit):
            return self.compile_sum(node)
        if isinstance(node, RecordField):
            return self.compile_record_field(node)
        if isinstance(node, EnumLit):
            return Val(I64, str(node.tag))
        if isinstance(node, ListLit):
            return self.compile_list_lit(node)
        if isinstance(node, Lit):
            return self.compile_lit(node, is_tail)
        if isinstance(node, Borrow):
            return self.compile_borrow(node)
        if isinstance(node, Var):
            return self.compile_var(node)
        if isinstance(node, Lam):
            return self.emit_make_closure(node)
        if isinstance(node, App):
            return self.compile_app(node, is_tail)
        if isinstance(node, If):
            return self.compile_if(node, is_tail)
        if isinstance(node, Match):
            return self.compile_match(node, is_tail)
        if isinstance(node, Block):
            return self.compile_block(node, is_tail)
        raise CompileError(f"cannot compile {type(node).__name__}", node.loc)

    def compile_lit(self, node: Lit, is_tail: bool) -> Optional[Val]:
        v = node.value
        if self.dynamic:
            if isinstance(v, bool):
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* @lambda_box_bool(i64 {1 if v else 0})")
                return Val(BOX, res, owned=True)
            if isinstance(v, int):
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* @lambda_box_int(i64 {v})")
                return Val(BOX, res, owned=True)
            if isinstance(v, float):
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* @lambda_box_float(double {float_const(v)})")
                return Val(BOX, res, owned=True)
            return self.string_value(v)
        if isinstance(v, bool):
            return Val(I64, "1" if v else "0")
        if isinstance(v, int):
            return Val(I64, str(v))
        if isinstance(v, float):
            return Val(F64, float_const(v))
        return self.string_value(v)

    def compile_list_lit(self, node: ListLit) -> Val:
        tail: Val = self.nil_value()
        for el in reversed(node.elements):
            head = self.compile(el, is_tail=False)
            if head is None:
                raise CompileError("list literal element produced no value", el.loc)
            head = self.coerce(head, BOX, el.type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_cons(%Value* {head.name}, %Value* {tail.name})")
            tail = Val(BOX, res, owned=True)
        return tail

    def compile_borrow(self, node: Borrow) -> Val:
        """Compile ``&x`` into a non-owning view of x's storage.

        The view is read-only and may not be consumed, returned, stored or
        captured.  For scalars it is just the value; the borrow marker mainly
        gives the type checker and the RC fast paths a precise lifetime.
        """
        if self.dynamic:
            # Borrows are advisory in the boxed backend; treat `&x` as a plain
            # read so explicit-borrow test programs still compile with the
            # --dynamic suite.
            return self.compile_var(node.value)
        inner = node.value
        if not isinstance(inner, Var) or inner.binding is None:
            raise CompileError("'&' expects a variable name", node.loc)
        b = inner.binding
        if b.is_function or b.kind == PRIM:
            raise CompileError("'&' cannot inspect a function value", node.loc)
        if b.uid in self.moved_uids:
            raise CompileError(
                f"'{b.name}' was consumed and cannot be inspected", node.loc)
        st = self.find_storage(b.uid)
        if st is None:
            raise CompileError(
                f"definition '{b.name}' is used before it is initialised",
                node.loc)
        if st.rep in (I64, F64) or st.rep.startswith("REC:"):
            return Val(st.rep, st.name, borrowed=True)
        if st.is_global:
            res = self.new_reg()
            self.emit_inst(f"{res} = load %Value*, %Value** {st.name}")
            return Val(BOX, res, owned=False, borrowed=True)
        return Val(BOX, st.name, owned=False, borrowed=True)

    def compile_var(self, node: Var) -> Val:
        b = node.binding
        if b is None:
            raise CompileError(f"unresolved variable '{node.name}'", node.loc)
        if node.field_name is not None:
            rt = prune(b.type)
            if not isinstance(rt, TRecord):
                raise CompileError(
                    f"'{b.name}' is not a product value", node.loc)
            base = Var(b.name, node.loc)
            base.binding = b
            base.type = rt
            return self.compile_record_field(
                RecordField(base, rt.name, node.field_name, "", node.loc))
        if b.uid in self.inline_lambdas or b.name in self.inline_lambda_names:
            raise CompileError(
                f"a specialized pure function parameter '{b.name}' can only be called here",
                node.loc)
        if b.kind == PRIM:
            if OP_CANON.get(b.name) == "argc":
                res = self.new_reg()
                if self.dynamic:
                    raw = self.new_reg()
                    self.emit_inst(f"{raw} = call i64 @lambda_op_argc()")
                    self.emit_inst(f"{res} = call %Value* @lambda_box_int(i64 {raw})")
                    return Val(BOX, res, owned=True)
                self.emit_inst(f"{res} = call i64 @lambda_op_argc()")
                return Val(I64, res)
            return self.primitive_global(b)
        if b.is_function:
            return self.materialize_function(b)
        st = self.find_storage(b.uid)
        if st is None:
            raise CompileError(
                f"definition '{b.name}' is used before it is initialised", node.loc)
        if st.rep == BOX and not st.is_global and b.uid in self.moved_uids:
            raise CompileError(
                f"'{b.name}' was consumed by a destructive array update and "
                f"cannot be used again; use *-clone for a persistent copy",
                node.loc)
        if st.rep == I64:
            if st.is_global:
                res = self.new_reg()
                self.emit_inst(f"{res} = load i64, i64* {st.name}")
                return Val(I64, res)
            return Val(I64, st.name)
        if st.rep == F64:
            if st.is_global:
                res = self.new_reg()
                self.emit_inst(f"{res} = load double, double* {st.name}")
                return Val(F64, res)
            return Val(F64, st.name)
        if st.rep.startswith("REC:"):
            if st.is_global:
                res = self.new_reg()
                ty = self.rep_type(st.rep)
                self.emit_inst(f"{res} = load {ty}, {ty}* {st.name}")
                return Val(st.rep, res)
            return Val(st.rep, st.name)
        if st.is_global:
            res = self.new_reg()
            self.emit_inst(f"{res} = load %Value*, %Value** {st.name}")
            val = Val(BOX, res, owned=True)
            self.retain(val)
            return val
        if b.borrowed:
            return Val(BOX, st.name, owned=False, borrowed=True)
        val = Val(BOX, st.name, owned=True)
        self.retain(val)
        return val

    def compile_block(self, block: Block, is_tail: bool) -> Optional[Val]:
        self.push_scope()
        for d in block.defs:
            if d.is_function or (d.binding is not None and d.binding.is_function):
                continue
            val = self.compile(d.value, is_tail=False)
            if val is None:
                raise CompileError("definition value did not produce a value", d.loc)
            rep = self.binding_rep(d.binding) if d.binding is not None else self.node_rep(d.value)
            val = self.coerce(val, rep, d.value.type)
            self.scope_stack[-1][d.binding.uid] = Storage(rep, val.name)
            if rep == BOX and not val.immortal and val.owned:
                self.cleanup_stack[-1].append((val.name, False))
            elif (rep == I64 and d.binding is not None
                  and d.binding.uid in self.owned_arena_uids):
                # Freshly allocated, unescaped data graph: release the row
                # references at scope exit (the generated destructor walks the
                # graph iteratively).
                self.cleanup_stack[-1].append(
                    ArenaCleanup(val.name, self.owned_arena_uids[d.binding.uid]))
        result = self.compile(block.body, is_tail=is_tail)
        if not self.terminated:
            self.pop_scope()
        else:
            self.cleanup_stack.pop()
            self.scope_stack.pop()
        return result

    def _is_trampoline(self, node) -> bool:
        """A self tail call: the call this branch ends with is the enclosing
        function's own name, so the branch can be a loop edge instead of a
        fresh recursive frame."""
        lam = self.current_lam
        if lam is None or self.ctx is None or not self.ctx.is_direct:
            return False
        if not isinstance(node, App):
            return False
        head, args = self.flatten_app(node)
        if not isinstance(head, Var) or head.binding is None:
            return False
        b = head.binding
        if b.def_node is None or b.def_node.value is not lam:
            return False
        info = self.lam_infos.get(id(lam))
        return info is not None and len(args) == info.arity

    def _flatten_chain(self, node: If) -> Tuple[List[Tuple[Node, Node]], Node]:
        """Collect ``if c1 then t1 else if c2 then t2 else e`` into a flat
        list of ``(cond, branch)`` pairs plus the final else expression.

        This is an iterative walk, so a long ``else if`` dispatch costs one
        Python frame no matter how many arms it has.
        """
        arms: List[Tuple[Node, Node]] = []
        cur: Node = node
        while True:
            arms.append((cur.cond, cur.then))
            nxt = cur.else_
            # A block wrapping a single `if` is a chained arm in disguise, as
            # long as it has no definitions of its own to scope.
            while isinstance(nxt, Block) and nxt.body is not None and not nxt.defs:
                nxt = nxt.body
            if isinstance(nxt, If):
                cur = nxt
                continue
            return arms, nxt

    def compile_if(self, node: If, is_tail: bool) -> Optional[Val]:
        arms, last_else = self._flatten_chain(node)

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore_branch_state() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            # Moves in a branch are only safe when that branch returns.
            self.moves_allowed = saved_allowed and is_tail

        def compile_cond(cond_node: Node) -> str:
            cond = self.compile(cond_node, is_tail=False)
            if cond is None:
                raise CompileError("if condition produced no value", cond_node.loc)
            if self.dynamic or cond.rep == BOX:
                raw = self.new_reg()
                self.emit_inst(f"{raw} = call i64 @lambda_truthy(%Value* {cond.name})")
                self.release(cond)
                cbool = self.new_reg()
                self.emit_inst(f"{cbool} = icmp ne i64 {raw}, 0")
            else:
                cbool = self.new_reg()
                self.emit_inst(f"{cbool} = icmp ne i64 {cond.name}, 0")
            return cbool

        if is_tail:
            # Tail position: every arm returns, last else included.  A long
            # dispatch becomes a chain of tests and blocks, not nested compile
            # frames.  Arms that end in this function's own tail call reuse the
            # entry block's parameter slots (a loop), so a dispatch inside a
            # tail-recursive function does not grow the machine stack.
            entry_bb = self.new_label("chain")
            body_bb = self.new_label("chain_entry")
            self.emit_inst(f"br label %{entry_bb}")

            loopable = (self.ctx is not None and self.ctx.is_direct
                        and bool(self.ctx.params)
                        and not getattr(self, "in_loop_body", False)
                        # Only self tail calls may become loop edges.  If any
                        # branch lacks one, the machine must keep ordinary
                        # frames for ownership restoration, so skip flattening
                        # into a loop here and leave the recursion intact.
                        and all(self._is_trampoline(br) for _, br in arms)
                        and self._is_trampoline(last_else))

            # Labels are allocated first, then conditions are compiled in
            # order: a condition must not be emitted into another block.
            arm_labels = [self.new_label("chain_test") for _ in arms]
            body_label = self.new_label("chain_body")
            last_label = self.new_label("chain_else")
            labels = []
            for idx, (cond_node, _) in enumerate(arms):
                target = arm_labels[idx] if idx else entry_bb
                self.builder.label(target)
                self.terminated = False
                cbool = compile_cond(cond_node)
                arm_bb = self.new_label("chain_arm")
                next_label = arm_labels[idx + 1] if idx + 1 < len(arm_labels) else last_label
                self.emit_inst(f"br i1 {cbool}, label %{arm_bb}, label %{next_label}")
                labels.append((arm_bb, target))
            for idx, ((arm_bb, cond_label), (_, branch)) in enumerate(zip(labels, arms)):
                self.builder.label(arm_bb)
                self.terminated = False
                restore_branch_state()
                tramp = loopable and self._is_trampoline(branch)
                if tramp:
                    _, targs = self.flatten_app(branch)
                    vals = []
                    for arg, rep in zip(targs, self.ctx.param_reps):
                        val = self.compile(arg, is_tail=False)
                        if val is None:
                            raise CompileError("tail-call argument produced no value", arg.loc)
                        vals.append(self.coerce(val, rep, arg.type))
                    for pval, val in zip(self.ctx.params, vals):
                        if val.rep == F64:
                            self.emit_inst(f"store double {val.name}, double* {pval.name}")
                        elif val.rep == I64:
                            self.emit_inst(f"store i64 {val.name}, i64* {pval.name}")
                    # A loop edge leaves the frame like a tail call does:
                    # release the callee's owned locals first, then truncate.
                    self.emit_cleanup_all()
                    self._emit_arena_scope_reset()
                    self.emit_inst(f"br label %{body_label}")
                    self.terminated = True
                else:
                    tv = self.compile(branch, is_tail=True)
                    if not self.terminated:
                        self.emit_return(tv, branch.type)

            self.builder.label(last_label)
            self.terminated = False
            restore_branch_state()
            if loopable and self._is_trampoline(last_else):
                _, eargs = self.flatten_app(last_else)
                vals = []
                for arg, rep in zip(eargs, self.ctx.param_reps):
                    val = self.compile(arg, is_tail=False)
                    if val is None:
                        raise CompileError("tail-call argument produced no value", arg.loc)
                    vals.append(self.coerce(val, rep, arg.type))
                for pval, val in zip(self.ctx.params, vals):
                    if val.rep == F64:
                        self.emit_inst(f"store double {val.name}, double* {pval.name}")
                    elif val.rep == I64:
                        self.emit_inst(f"store i64 {val.name}, i64* {pval.name}")
                self.emit_cleanup_all()
                self._emit_arena_scope_reset()
                self.emit_inst(f"br label %{body_label}")
                self.terminated = True
            else:
                ev = self.compile(last_else, is_tail=True)
                if not self.terminated:
                    self.emit_return(ev, last_else.type)

            if loopable:
                if not self.terminated:
                    self.emit_inst(f"br label %{body_label}")
                self.builder.label(body_label)
                self.terminated = False
                restore_branch_state()
                # Re-emit the dispatch body for the next iteration without
                # re-enabling the loop edge (that would recurse forever while
                # compiling).
                self.in_loop_body = True
                try:
                    return self.compile(node, is_tail=is_tail)
                finally:
                    self.in_loop_body = False

            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        # Non-tail: each arm contributes an SSA incoming value to a merge phi.
        # This avoids an alloca/load/store round-trip that mem2reg would only
        # remove later.
        common = self.node_rep(node)
        merge_bb = self.new_label("merge")
        incoming: List[Tuple[str, str]] = []

        def store_value(val: Val, expr_type, label: str) -> None:
            val = self.coerce(val, common, expr_type)
            current = self.builder.current_label or label
            incoming.append((val.name, current))
            self.emit_inst(f"br label %{merge_bb}")

        current = None
        for idx, (cond_node, branch) in enumerate(arms):
            if current is not None:
                self.builder.label(current)
                self.terminated = False
            cbool = compile_cond(cond_node)
            then_bb = self.new_label("then")
            else_bb = self.new_label("else")
            self.emit_inst(f"br i1 {cbool}, label %{then_bb}, label %{else_bb}")
            self.builder.label(then_bb)
            self.terminated = False
            restore_branch_state()
            tv = self.compile(branch, is_tail=False)
            if tv is None:
                raise CompileError("if branch produced no value", branch.loc)
            store_value(tv, branch.type, then_bb)
            current = else_bb
        if current is not None:
            self.builder.label(current)
            self.terminated = False
        restore_branch_state()
        ev = self.compile(last_else, is_tail=False)
        if ev is None:
            raise CompileError("if branch produced no value", last_else.loc)
        store_value(ev, last_else.type, current if current is not None else merge_bb)

        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        if common == I64:
            ty = "i64"
            rep = I64
        elif common == F64:
            ty = "double"
            rep = F64
        elif common.startswith("REC:"):
            ty = self.rep_type(common)
            rep = common
        else:
            ty = "%Value*"
            rep = BOX
        res = self.new_reg()
        phi_args = ", ".join(f"[ {name}, %{label} ]" for name, label in incoming)
        self.emit_inst(f"{res} = phi {ty} {phi_args}")
        return Val(rep, res, owned=(rep == BOX))

    def flatten_app(self, node: Node) -> Tuple[Node, List[Node]]:
        args: List[Node] = []
        cur = node
        while isinstance(cur, App):
            args = list(cur.args) + args
            cur = cur.func
        return cur, args

    def pure_function_arg(self, arg: Node) -> bool:
        if isinstance(arg, Lam):
            return self.lambda_purity.get(id(arg), False)
        if isinstance(arg, Var) and arg.binding is not None:
            b = arg.binding
            if b.pure:
                return True
            if b.is_function and b.lam is not None:
                return self.lambda_purity.get(id(b.lam), False)
        return False

    def check_pure_arguments(self, lam: Lam, args, loc) -> None:
        flags = getattr(lam, "param_pure", [])
        for i, flag in enumerate(flags):
            if not flag or i >= len(args):
                continue
            if not self.pure_function_arg(args[i]):
                raise CompileError(
                    "a parameter declared 'pure' requires a provably pure "
                    "function argument", getattr(args[i], "loc", loc))

    def compile_app(self, node: App, is_tail: bool) -> Optional[Val]:
        head, args = self.flatten_app(node)
        if isinstance(head, Var) and head.binding is not None:
            b = head.binding
            if b.uid in self.inline_lambdas or b.name in self.inline_lambda_names:
                actual = self.inline_lambdas.get(b.uid) or self.inline_lambda_names.get(b.name)
                return self.compile_inline_call(actual, args, node)
            if b.kind == PRIM:
                return self.compile_prim_app(b, args, node, is_tail)
            template = self.ctor_calls.get(b.uid)
            if (template is not None and not self.dynamic
                    and len(args) == len(template.args)):
                # A data-constructor call is a DataCtor expression.  Compiling
                # it directly gives the constructor-expression ownership rules
                # (move a fresh field result, retain a borrowed one) instead of
                # the ordinary function-parameter borrowing convention.
                synthetic = DataCtor(template.data_name, template.variant,
                                     template.tag, args, node.loc)
                synthetic.type = node.type
                return self.compile_data_ctor(synthetic)
            if b.is_function and b.lam is not None:
                self.check_pure_arguments(b.lam, args, node.loc)
                if b.name == "v2-map" and self.can_inline_v2_map(b.lam, args):
                    return self.compile_inline_call(b.lam, args, node)
                if self.can_inline_higher_order(b.lam, args):
                    return self.compile_inline_call(b.lam, args, node)
                return self.compile_named_call(b.lam, args, node, is_tail)
        if isinstance(head, Lam):
            self.check_pure_arguments(head, args, node.loc)
            return self.compile_named_call(head, args, node, is_tail)
        fn = self.compile(head, is_tail=False)
        if fn is None:
            return None
        fn = self.coerce(fn, BOX, head.type)
        return self.apply_closure_chain(fn, args, node.type, is_tail)

    def compile_named_call(self, lam: Lam, args: List[Node], node: Node,
                           is_tail: bool) -> Optional[Val]:
        info = self.ensure_function(lam)
        n = info.arity
        if len(args) == n:
            return self.emit_direct_call(info, args, node.type, is_tail)
        if len(args) < n:
            clo = self.emit_make_closure(lam)
            return self.apply_closure_chain(clo, args, node.type, is_tail)
        first, rest = args[:n], args[n:]
        res = self.emit_direct_call(info, first, info.ret_type, is_tail=False)
        if res is None:
            return None
        res = self.coerce(res, BOX, info.ret_type)
        return self.apply_closure_chain(res, rest, node.type, is_tail)

    def _move_tail_arg(self, node: Node, args: List[Node],
                       info: FunctionInfo, index: int) -> Optional[Val]:
        """Move a boxed parameter into a tail call.

        After a tail call there is no later use in this frame, so the callee
        can take over the reference.  Skip captured parameters and duplicated
        arguments; this keeps the move local and linear.
        """

        if not isinstance(node, Var) or node.binding is None:
            return None
        b = node.binding
        if b.kind != PARAM or b.uid in self.captured_uids or b.borrowed:
            return None
        if any(c.uid == b.uid for c in info.captures):
            return None
        # A later argument could still read the parameter.  Earlier arguments
        # have already been evaluated, so moving after them is safe.
        for other in args[index + 1:]:
            if any(isinstance(n, Var) and n.binding is b for n in walk(other)):
                return None
        st = self.find_storage(b.uid)
        if st is None or st.rep != BOX or st.is_global:
            return None
        if not st.name.startswith("%par"):
            return None
        if b.uid in self.moved_uids:
            raise CompileError(
                f"'{b.name}' was already consumed and cannot be moved again",
                node.loc)
        self.moved_uids.add(b.uid)
        for cleanup in self.cleanup_stack:
            cleanup[:] = [e for e in cleanup
                          if not (isinstance(e, tuple) and e[0] == st.name)]
        return Val(BOX, st.name, owned=True)

    def emit_direct_call(self, info: FunctionInfo, args: List[Node],
                         result_type, is_tail: bool) -> Optional[Val]:
        call_args: List[str] = []
        borrow_temps: List[Val] = []

        for cap, rep, ctype in zip(info.captures, info.capture_reps,
                                   info.capture_types):
            val = None
            if rep == BOX and is_tail:
                val = self._move_tail_capture(cap)
            if val is None:
                val = self._capture_value(cap, info.lam.loc if info.lam else None)
                val = self.coerce(val, rep, ctype)
            if rep == I64:
                call_args.append(f"i64 {val.name}")
            elif rep == F64:
                call_args.append(f"double {val.name}")
            elif rep.startswith("REC:"):
                call_args.append(f"{self.rep_type(rep)} {val.name}")
            else:
                val = self.ensure_owned(val)
                call_args.append(f"%Value* {val.name}")

        for pos, (arg, rep, ptype) in enumerate(zip(args, info.param_reps,
                                                    info.param_types)):
            callee_borrow = (pos < len(info.param_borrows)
                             and info.param_borrows[pos])
            if (isinstance(arg, Var) and arg.binding is not None
                    and arg.binding.borrowed and not callee_borrow):
                raise CompileError(
                    "a borrowed value cannot be passed to a consuming "
                    "parameter", arg.loc)
            val = None
            if rep == BOX and callee_borrow:
                val = self._borrow_value_for_call(arg)
            if rep == BOX and is_tail and not callee_borrow:
                val = self._move_tail_arg(arg, args, info, pos)
            if val is None:
                val = self.compile(arg, is_tail=False)
                if val is None:
                    return None
                val = self.coerce(val, rep, arg.type)
            if not callee_borrow and val.borrowed:
                raise CompileError(
                    "a borrowed inspection cannot be passed to a consuming "
                    "parameter", arg.loc)
            if rep == I64:
                call_args.append(f"i64 {val.name}")
            elif rep == F64:
                call_args.append(f"double {val.name}")
            elif rep.startswith("REC:"):
                call_args.append(f"{self.rep_type(rep)} {val.name}")
            elif callee_borrow:
                if val.owned:
                    borrow_temps.append(val)
                call_args.append(f"%Value* {val.name}")
            else:
                val = self.ensure_owned(val)
                call_args.append(f"%Value* {val.name}")

        ret_ty = self.rep_type(info.ret_rep)
        joined = ", ".join(call_args)

        if (is_tail and self.use_musttail and not borrow_temps
                and info.ret_rep == self.ctx.ret_rep):
            # Release reference-counted locals first, then truncate the arena to
            # the entry mark.  The reset discards free-list entries at or above
            # the mark, so it cannot hand out rows the reset declared dead.
            self.emit_cleanup_all()
            self._emit_arena_scope_reset()
            # LLVM's ``musttail`` requires matching argument counts, which our
            # explicit-capture ABI does not always have (e.g. a closure calling
            # a neighbouring loop with more captures).  ``tail`` is still
            # enough for LLVM to emit a jump; use the stronger marker when the
            # signatures line up so self-recursion is guaranteed.
            nparams = len(info.captures) + info.arity
            callee_reps = info.capture_reps + info.param_reps
            same_sig = (nparams == self.ctx.nparams
                        and callee_reps == self.ctx.param_reps)
            marker = "musttail" if same_sig else "tail"
            res = self.new_reg("mt")
            self.emit_inst(f"{res} = {marker} call {ret_ty} {info.direct_name}({joined})")
            self.emit_inst(f"ret {ret_ty} {res}")
            self.terminated = True
            return None

        res = self.new_reg("res")
        self.emit_inst(f"{res} = call {ret_ty} {info.direct_name}({joined})")
        for tmp in borrow_temps:
            self.release(tmp)
        val = Val(info.ret_rep, res, owned=(info.ret_rep == BOX))
        target = BOX if self.dynamic else rep_of(result_type)
        val = self.coerce(val, target, result_type)
        if is_tail:
            self.emit_return(val, result_type)
            return None
        return val

    def _move_tail_capture(self, b: Binding) -> Optional[Val]:
        """Transfer a boxed capture into a tail call instead of retaining it."""
        if self.dynamic:
            return None
        st = self.find_storage(b.uid)
        if st is None or st.rep != BOX or st.is_global:
            return None
        if not (st.name.startswith("%cap") or st.name.startswith("%par")):
            return None
        if b.uid in self.moved_uids:
            return None
        self.moved_uids.add(b.uid)
        for cleanup in self.cleanup_stack:
            cleanup[:] = [e for e in cleanup
                          if not (isinstance(e, tuple) and e[0] == st.name)]
        return Val(BOX, st.name, owned=True)

    def _borrow_value_for_call(self, node: Node) -> Optional[Val]:
        """Pass a plain local/global variable to a borrowed parameter without
        a retain/release round trip.  The callee cannot store or return the
        borrow, so the storage outlives the call."""
        if not isinstance(node, Var) or node.binding is None:
            return None
        b = node.binding
        if b.is_function or b.kind == PRIM:
            return None
        st = self.find_storage(b.uid)
        if st is None or st.rep != BOX:
            return None
        if not st.is_global and b.uid in self.moved_uids:
            raise CompileError(
                f"'{b.name}' was consumed by a destructive array update and "
                f"cannot be used again", node.loc)
        if st.is_global:
            res = self.new_reg()
            self.emit_inst(f"{res} = load %Value*, %Value** {st.name}")
            return Val(BOX, res, owned=False)
        return Val(BOX, st.name, owned=False, borrowed=True)
