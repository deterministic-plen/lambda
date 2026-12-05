"""Array primitive lowering plus pmap/raw-loop region lowering (GPU
source helpers are quarantined here, unwired)."""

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

from .common import FnContext, FunctionInfo, IRBuilder, Storage, Val


class ArrayMixin:
    """Array primitives plus pmap / raw-loop region lowering."""

    def _cache_array_meta(self, value: str) -> None:
        """Load an array's immutable length and data pointer once per frame."""
        lenp = self.new_reg()
        self.emit_inst(f"{lenp} = getelementptr %Value, %Value* {value}, i32 0, i32 2")
        length = self.new_reg()
        self.emit_inst(f"{length} = load i64, i64* {lenp}, !invariant.load !0")
        datap = self.new_reg()
        self.emit_inst(f"{datap} = getelementptr %Value, %Value* {value}, i32 0, i32 3")
        data = self.new_reg()
        self.emit_inst(f"{data} = load i8*, i8** {datap}, !invariant.load !0")
        self.array_meta[value] = (length, data)

    def raw_loop_wrapper(self, info: FunctionInfo) -> str:
        if info.raw_loop_name:
            return info.raw_loop_name
        if any(rep.startswith("REC:") for rep in info.capture_reps):
            raise CompileError("product captures are not supported by raw pmap")
        info.raw_loop_name = f"@rawloop_{info.id}"
        ty, fields, cap_idx, _ = self._env_layout(info, 1)
        old_builder, old_ctx = self.builder, self.ctx
        old_scopes, old_cleanup = self.scope_stack, self.cleanup_stack
        old_term, old_meta = self.terminated, self.array_meta
        old_lam = self.current_lam
        b = IRBuilder()
        self.builder = b
        self.ctx = FnContext(F64, info.lam.body.type, 0, [], is_direct=False)
        self.current_lam = info.lam
        self.terminated = False
        self.array_meta = {}
        scope: Dict[int, Storage] = {}
        self.scope_stack = [scope]
        self.cleanup_stack = [[]]
        b.raw(f"define internal void {info.raw_loop_name}(i8* %env_raw, double* %data, i64 %lo, i64 %hi) {{")
        b.label("entry")
        env = b.new_reg("env")
        b.emit(f"{env} = bitcast i8* %env_raw to {ty}*")
        for idx, cap, rep in zip(cap_idx, info.captures, info.capture_reps):
            field = self._load_env_field(b, ty, env, idx, self.rep_type(rep))
            scope[cap.uid] = Storage(rep, field)
        i_slot = b.new_alloca("i64")
        b.emit(f"store i64 %lo, i64* {i_slot}")
        test = b.new_label("rltest")
        body = b.new_label("rlbody")
        exit_l = b.new_label("rlexit")
        b.emit(f"br label %{test}")
        b.label(test)
        iv = b.new_reg("i")
        b.emit(f"{iv} = load i64, i64* {i_slot}")
        cond = b.new_reg("c")
        b.emit(f"{cond} = icmp slt i64 {iv}, %hi")
        b.emit(f"br i1 {cond}, label %{body}, label %{exit_l}")
        b.label(body)
        param = info.params[0]
        scope[param.uid] = Storage(I64, iv)
        res = self.compile(info.lam.body, is_tail=False)
        if res is None:
            raise CompileError("raw pmap body produced no value", info.lam.loc)
        res = self.coerce(res, F64, info.lam.body.type)
        ptr = b.new_reg("p")
        b.emit(f"{ptr} = getelementptr double, double* %data, i64 {iv}")
        b.emit(f"store double {res.name}, double* {ptr}")
        nxt = b.new_reg("n")
        b.emit(f"{nxt} = add i64 {iv}, 1")
        b.emit(f"store i64 {nxt}, i64* {i_slot}")
        b.emit(f"br label %{test}")
        b.label(exit_l)
        b.emit("ret void")
        b.raw("}")
        self.functions.append(b.render())
        self.builder, self.ctx = old_builder, old_ctx
        self.scope_stack, self.cleanup_stack = old_scopes, old_cleanup
        self.terminated, self.array_meta = old_term, old_meta
        self.current_lam = old_lam
        return info.raw_loop_name

    def compile_pmap_inline_into(self, lam: Lam, dst: Val, n: Val) -> Val:
        info = self.ensure_function(lam)
        param = info.params[0]
        i_slot = self.builder.new_alloca("i64")
        self.emit_inst(f"store i64 0, i64* {i_slot}")
        chk = self.new_reg()
        self.emit_inst(f"{chk} = call %Value* @lambda_arrayf_require_len(%Value* {dst.name}, i64 {n.name})")
        test = self.new_label("pmitest")
        body = self.new_label("pmibody")
        exit_l = self.new_label("pmiexit")
        self.emit_inst(f"br label %{test}")
        self.builder.label(test)
        i = self.new_reg("pmi")
        self.emit_inst(f"{i} = load i64, i64* {i_slot}")
        cond = self.new_reg("pmic")
        self.emit_inst(f"{cond} = icmp ult i64 {i}, {n.name}")
        self.emit_inst(f"br i1 {cond}, label %{body}, label %{exit_l}")
        self.builder.label(body)
        self.push_scope()
        self.scope_stack[-1][param.uid] = Storage(I64, i)
        res = self.compile(lam.body, is_tail=False)
        if res is None:
            raise CompileError("pmap-into body produced no value", lam.loc)
        res = self.coerce(res, F64, lam.body.type)
        ptr = self._array_element_ptr(dst, Val(I64, i), "double")
        self.emit_inst(f"store double {res.name}, double* {ptr}")
        self.pop_scope()
        nxt = self.new_reg("pmin")
        self.emit_inst(f"{nxt} = add i64 {i}, 1")
        self.emit_inst(f"store i64 {nxt}, i64* {i_slot}")
        self.emit_inst(f"br label %{test}")
        self.builder.label(exit_l)
        return dst

    def compile_pmap_parallel(self, lam: Lam, n: Val) -> Val:
        info = self.ensure_function(lam)
        if info.param_reps != [I64] or info.ret_rep != F64 or any(info.param_borrows):
            raise CompileError("raw parallel pmap requires one Int parameter and Float result")
        raw = self.raw_loop_wrapper(info)
        ty, fields, cap_idx, _ = self._env_layout(info, 1)
        env = self._alloc_env(self.builder, ty, fields, info.env_dtors[0])
        for idx, cap, rep, ctype in zip(cap_idx, info.captures,
                                        info.capture_reps, info.capture_types):
            val = self._capture_value(cap, lam.loc)
            val = self.coerce(val, rep, ctype)
            if rep == I64:
                self._store_env_field(self.builder, ty, env, idx, "i64", val.name)
            elif rep == F64:
                self._store_env_field(self.builder, ty, env, idx, "double", val.name)
            else:
                val = self.ensure_owned(val)
                self._store_env_field(self.builder, ty, env, idx, "%Value*", val.name)
        env_raw = self.new_reg()
        self.emit_inst(f"{env_raw} = bitcast {ty}* {env} to i8*")
        res = self.new_reg()
        self.emit_inst(
            f"{res} = call %Value* @lambda_arrayf_pmap_raw_loop(i8* {env_raw}, "
            f"void (i8*, double*, i64, i64)* {raw}, i64 {n.name})")
        return Val(BOX, res, owned=True)

    def pmap_inline_lambda(self, arg: Node, ret_rep: str = F64) -> Optional[Lam]:
        if isinstance(arg, Lam):
            lam = arg
        elif isinstance(arg, Var) and arg.binding is not None:
            lam = arg.binding.lam
        else:
            return None
        if lam is None or len(lam.params) != 1:
            return None
        info = self.ensure_function(lam)
        if info.param_reps != [I64] or info.ret_rep != ret_rep:
            return None
        for cap in info.captures:
            if self.find_storage(cap.uid) is None and cap.uid not in self.inline_lambdas:
                return None
        return lam

    def compile_pmap_inline(self, lam: Lam, n: Val, ret_rep: str = F64) -> Val:
        """Emit a raw i64 loop for a pure one-parameter pmap lambda.

        This removes the boxed index and the per-element closure call.  The
        lambda body is compiled once inside the loop with the parameter bound
        to an i64 phi value; captures are read from the caller's scope.
        """
        out = self.new_reg("pmout")
        if ret_rep == I64:
            self.emit_inst(f"{out} = call %Value* @lambda_arrayi_new_uninit(i64 {n.name})")
            llty, zero = "i64", "0"
        else:
            self.emit_inst(f"{out} = call %Value* @lambda_arrayf_new_uninit(i64 {n.name})")
            llty, zero = "double", "0.0"
        outv = Val(BOX, out, owned=True)
        param = lam.param_bindings[0]
        i_slot = self.builder.new_alloca("i64")
        self.emit_inst(f"store i64 0, i64* {i_slot}")
        test = self.new_label("pmtest")
        body = self.new_label("pmbody")
        exit_l = self.new_label("pmexit")
        self.emit_inst(f"br label %{test}")
        self.builder.label(test)
        i = self.new_reg("pmi")
        self.emit_inst(f"{i} = load i64, i64* {i_slot}")
        cond = self.new_reg("pmc")
        self.emit_inst(f"{cond} = icmp ult i64 {i}, {n.name}")
        self.emit_inst(f"br i1 {cond}, label %{body}, label %{exit_l}")
        self.builder.label(body)
        self.push_scope()
        self.scope_stack[-1][param.uid] = Storage(I64, i)
        res = self.compile(lam.body, is_tail=False)
        if res is None:
            raise CompileError("pmap inline body produced no value", lam.loc)
        res = self.coerce(res, ret_rep, lam.body.type)
        ptr = self._array_element_ptr(outv, Val(I64, i), llty)
        self.emit_inst(f"store {llty} {res.name}, {llty}* {ptr}")
        self.pop_scope()
        nxt = self.new_reg("pmn")
        self.emit_inst(f"{nxt} = add i64 {i}, 1")
        self.emit_inst(f"store i64 {nxt}, i64* {i_slot}")
        self.emit_inst(f"br label %{test}")
        self.builder.label(exit_l)
        return outv

    def pmap_function_pure(self, arg: Node) -> bool:
        if isinstance(arg, Lam):
            return self.lambda_purity.get(id(arg), False)
        if isinstance(arg, Var) and arg.binding is not None:
            b = arg.binding
            if b.pure:
                return True
            if b.is_function and b.lam is not None:
                return self.lambda_purity.get(id(b.lam), False)
            if b.kind == PRIM:
                op = OP_CANON.get(b.name)
                return (op is not None and op not in IMPURE_PRIMITIVES
                        and op not in ("map", "pmap"))
        return False

    def check_pmap_function(self, arg: Node, loc) -> None:
        if not self.pmap_function_pure(arg):
            lam = arg if isinstance(arg, Lam) else None
            if lam is None and isinstance(arg, Var) and arg.binding is not None:
                lam = arg.binding.lam
            if lam is not None and any(
                    isinstance(n, DataCtor) for n in walk(lam.body)):
                raise CompileError(
                    "pmap cannot allocate a `data` value: the ADT arena is "
                    "shared and not thread-safe. Allocate data outside the "
                    "mapped function, or use lists/arrays of scalars", loc)
            raise CompileError(
                "pmap requires a provably pure function: no printing, terminal "
                "input, or calls through unknown function values", loc)

    def _array_borrow(self, node: Node) -> Val:
        """Read an array argument without a retain when it is a simple value.

        The primitive returns immediately, so a local/global pointer remains
        valid for the duration of the call.  Non-variable expressions still
        produce an owned value and are released by the caller.
        """

        if isinstance(node, Var) and node.binding is not None:
            b = node.binding
            if not b.is_function and b.kind != PRIM:
                st = self.find_storage(b.uid)
                if st is not None and st.rep == BOX:
                    if not st.is_global and b.uid in self.moved_uids:
                        raise CompileError(
                            f"'{b.name}' was consumed by a destructive array "
                            f"update and cannot be used again", node.loc)
                    if st.is_global:
                        res = self.new_reg()
                        self.emit_inst(
                            f"{res} = load %Value*, %Value** {st.name}")
                        return Val(BOX, res, owned=False)
                    return Val(BOX, st.name, owned=False)
        if isinstance(node, Borrow):
            return self.compile_borrow(node)
        val = self.compile(node, is_tail=False)
        if val is None:
            raise CompileError("array argument did not produce a value", node.loc)
        val = self.coerce(val, BOX, node.type)
        return self.ensure_owned(val)

    def _move_array_param(self, node: Node) -> Optional[Val]:
        """Move a non-captured array parameter into a consuming update.

        This removes the retain/release pair around the update and suppresses
        the parameter's cleanup.  Any later use is rejected by compile_var, so
        the linear convention is enforced within the function.
        """

        if not self.moves_allowed:
            return None
        if not isinstance(node, Var) or node.binding is None:
            return None
        b = node.binding
        if b.kind != PARAM or b.uid in self.captured_uids or b.borrowed:
            return None
        st = self.find_storage(b.uid)
        if st is None or st.rep != BOX or st.is_global:
            return None
        if not st.name.startswith("%par"):
            return None
        if b.uid in self.moved_uids:
            raise CompileError(
                f"'{b.name}' was already consumed by a destructive array update",
                node.loc)
        self.moved_uids.add(b.uid)
        for cleanup in self.cleanup_stack:
            cleanup[:] = [e for e in cleanup
                          if not (isinstance(e, tuple) and e[0] == st.name)]
        return Val(BOX, st.name, owned=True)

    def _array_bounds(self, arr: Val, idx: Val) -> None:
        """Emit a checked bounds branch; types already guarantee the tag."""
        meta = self.array_meta.get(arr.name)
        if meta is not None:
            length = meta[0]
        else:
            lenp = self.new_reg()
            self.emit_inst(
                f"{lenp} = getelementptr %Value, %Value* {arr.name}, i32 0, i32 2")
            length = self.new_reg()
            self.emit_inst(f"{length} = load i64, i64* {lenp}, !invariant.load !0")
        ok = self.new_reg()
        self.emit_inst(f"{ok} = icmp ult i64 {idx.name}, {length}")
        good = self.new_label("arr_ok")
        bad = self.new_label("arr_bad")
        self.emit_inst(f"br i1 {ok}, label %{good}, label %{bad}")
        self.builder.label(bad)
        self.emit_inst("call void @lambda_array_bounds_fail()")
        self.emit_inst("unreachable")
        self.builder.label(good)

    def _array_element_ptr(self, arr: Val, idx: Val, llty: str) -> str:
        meta = self.array_meta.get(arr.name)
        if meta is not None:
            raw = meta[1]
        else:
            pp = self.new_reg()
            self.emit_inst(
                f"{pp} = getelementptr %Value, %Value* {arr.name}, i32 0, i32 3")
            raw = self.new_reg()
            self.emit_inst(f"{raw} = load i8*, i8** {pp}, !invariant.load !0")
        data = self.new_reg()
        self.emit_inst(f"{data} = bitcast i8* {raw} to {llty}*")
        ep = self.new_reg()
        self.emit_inst(
            f"{ep} = getelementptr {llty}, {llty}* {data}, i64 {idx.name}")
        return ep

    def _gpu_lambda(self, node: Node) -> Optional[Lam]:
        if isinstance(node, Lam):
            return node
        if isinstance(node, Var) and node.binding is not None:
            b = node.binding
            if b.lam is not None and len(b.lam.params) == 1:
                return b.lam
        return None

    def _gpu_lit(self, v) -> Optional[str]:
        if isinstance(v, bool):
            return "1.0" if v else "0.0"
        if isinstance(v, int):
            return repr(float(v))
        if isinstance(v, float):
            return repr(v)
        return None

    def _gpu_index(self, node: Node, depth: int = 0) -> Optional[str]:
        """Integer expression for an ArrayF index in a GPU kernel."""
        if depth > 12:
            return None
        if isinstance(node, Lit) and isinstance(node.value, int):
            return str(node.value)
        if isinstance(node, Var):
            if node.name == getattr(self, "_gpu_i_name", None):
                return "((long long)i)"
            if node.name == getattr(self, "_gpu_n_name", None):
                return "n"
            b = node.binding
            if b is not None and b.def_node is not None and isinstance(b.def_node.value, Lit):
                return str(int(b.def_node.value.value))
            return None
        if isinstance(node, App):
            head, args = self.flatten_app(node)
            if not isinstance(head, Var) or head.binding is None:
                return None
            op = OP_CANON.get(head.binding.name)
            if op in ("add", "sub", "mul", "div", "mod") and len(args) == 2:
                a = self._gpu_index(args[0], depth + 1)
                b = self._gpu_index(args[1], depth + 1)
                if a is None or b is None:
                    return None
                return f"(({a}) { {'add': '+', 'sub': '-', 'mul': '*', 'div': '/', 'mod': '%'}[op] } ({b}))"
            if op == "int_to_float" and len(args) == 1:
                return self._gpu_index(args[0], depth + 1)
            return None
        if isinstance(node, If):
            c = self._gpu_expr(node.cond, {}, depth + 1)
            a = self._gpu_index(node.then, depth + 1)
            b = self._gpu_index(node.else_, depth + 1)
            if c is None or a is None or b is None:
                return None
            return f"(({c}) ? ({a}) : ({b}))"
        return None

    def _gpu_expr(self, node: Node, env: Dict[str, str], depth: int = 0) -> Optional[str]:
        if depth > 12:
            return None
        if isinstance(node, Lit):
            return self._gpu_lit(node.value)
        if isinstance(node, Var):
            if node.name in env:
                return env[node.name]
            if node.name == getattr(self, "_gpu_n_name", None):
                return "((double)n)"
            b = node.binding
            if b is None:
                return None
            if b.kind == PRIM:
                if b.name == "pi":
                    return "3.14159265358979323846"
                if b.name == "e":
                    return "2.71828182845904523536"
                return None
            if b.def_node is not None and isinstance(b.def_node.value, Lit):
                return self._gpu_lit(b.def_node.value.value)
            return None
        if isinstance(node, Block):
            local = dict(env)
            for d in node.defs:
                e = self._gpu_expr(d.value, local, depth + 1)
                if e is None:
                    return None
                local[d.name] = e
            return self._gpu_expr(node.body, local, depth + 1)
        if isinstance(node, If):
            c = self._gpu_expr(node.cond, env, depth + 1)
            a = self._gpu_expr(node.then, env, depth + 1)
            b = self._gpu_expr(node.else_, env, depth + 1)
            if c is None or a is None or b is None:
                return None
            return f"(({c}) ? ({a}) : ({b}))"
        if isinstance(node, App):
            head, args = self.flatten_app(node)
            if not isinstance(head, Var) or head.binding is None:
                return None
            b = head.binding
            op = OP_CANON.get(b.name)
            arr = getattr(self, "_gpu_arr_binding", None)
            if op == "arrayf_get" and arr is not None and len(args) == 2:
                if isinstance(args[0], Var) and args[0].binding is arr:
                    idx = self._gpu_index(args[1])
                    return f"(((long long)({idx}) >= 0 && (long long)({idx}) < n) ? in0[(long long)({idx})] : 0.0)" if idx is not None else None
            if op == "arrayf_length" and arr is not None and len(args) == 1:
                if isinstance(args[0], Var) and args[0].binding is arr:
                    return "((double)n)"
            unary = {
                "sin": "sin", "cos": "cos", "tan": "tan", "asin": "asin",
                "acos": "acos", "atan": "atan", "exp": "exp", "ln": "log",
                "log10": "log10", "log2": "log2", "sqrt": "sqrt",
                "floor": "floor", "ceil": "ceil", "round": "round",
                "trunc": "trunc", "abs": "fabs",
            }
            binary = {
                "add": "+", "sub": "-", "mul": "*", "div": "/",
                "pow": "pow", "atan2": "atan2", "mod": "fmod",
            }
            if op in unary and len(args) == 1:
                a = self._gpu_expr(args[0], env, depth + 1)
                return f"{unary[op]}({a})" if a is not None else None
            if op in binary and len(args) == 2:
                a = self._gpu_expr(args[0], env, depth + 1)
                c = self._gpu_expr(args[1], env, depth + 1)
                if a is None or c is None:
                    return None
                return f"({a} {binary[op]} {c})"
            if op in ("lt", "le", "gt", "ge", "eq") and len(args) == 2:
                a = self._gpu_expr(args[0], env, depth + 1)
                c = self._gpu_expr(args[1], env, depth + 1)
                if a is None or c is None:
                    return None
                sym = {"lt": "<", "le": "<=", "gt": ">", "ge": ">=", "eq": "=="}[op]
                return f"(({a}) {sym} ({c}))"
            if op == "int_to_float" and len(args) == 1:
                a = self._gpu_expr(args[0], env, depth + 1)
                return f"((double)({a}))" if a is not None else None
            if b.lam is not None and len(args) == len(b.lam.params):
                vals = [self._gpu_expr(a, env, depth + 1) for a in args]
                if any(v is None for v in vals):
                    return None
                inner = dict(zip(b.lam.params, vals))
                return self._gpu_expr(b.lam.body, inner, depth + 1)
            return None
        return None

    def _gpu_pmap_source(self, node: Node):
        lam = self._gpu_lambda(node)
        if lam is None or len(lam.params) != 1:
            return None
        arr_cap = None
        n_cap = None
        bindings = list(getattr(lam, "captures", []) or [])
        bindings += [n.binding for n in walk(lam.body)
                     if isinstance(n, Var) and n.binding is not None]
        for b in bindings:
            t = prune(b.type) if b.type is not None else None
            if isinstance(t, TCon) and t.name == "ArrayF":
                if arr_cap is not None and arr_cap.uid != b.uid:
                    return None
                arr_cap = b
            elif isinstance(t, TCon) and t.name == "Int" and b.name == "n":
                n_cap = b
        self._gpu_i_name = lam.params[0]
        self._gpu_n_name = n_cap.name if n_cap is not None else None
        self._gpu_arr_binding = arr_cap
        try:
            body = self._gpu_expr(lam.body, {lam.params[0]: "((double)i)"})
        finally:
            self._gpu_arr_binding = None
        if body is None:
            return None
        if arr_cap is not None:
            return ("extern \"C\" __global__ void pmap(double* out, const double* in0, long long n) {"
                    " long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;"
                    f" if (i < n) out[i] = (double)({body}); }}", arr_cap)
        return ("extern \"C\" __global__ void pmap(double* out, long long n) {"
                " long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;"
                f" if (i < n) out[i] = (double)({body}); }}", None)

    def _gpu_source_global(self, source: str) -> str:
        gid = self.gpu_ids.get(source)
        if gid is not None:
            return gid
        idx = len(self.gpu_ids)
        gid = f"@gpu_src_{idx}"
        data = source.encode("utf-8") + b"\0"
        esc = "".join(f"\\{b:02x}" for b in data)
        self.gpu_defs.append(
            f"{gid} = private unnamed_addr constant [{len(data)} x i8] c\"{esc}\"")
        self.gpu_ids[source] = gid
        return gid
