"""Function defunctionalization: function records, flat environment
layout, closure wrappers/destructors and higher-order inlining."""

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

from .common import FunctionInfo, IRBuilder, Storage, Val, emit_release_ir, emit_retain_ir, is_bool_type


class ClosureMixin:
    """Defunctionalization: function records, environment layout, wrappers."""

    def ensure_function(self, lam: Lam) -> FunctionInfo:
        cached = self.lam_infos.get(id(lam))
        if cached is not None:
            return cached

        info = FunctionInfo()
        info.lam = lam
        self.next_lam_id += 1
        info.id = self.next_lam_id
        info.captures = list(lam.captures)
        info.params = list(lam.param_bindings)
        info.arity = len(info.params)

        if self.dynamic:
            info.capture_reps = [BOX] * len(info.captures)
            info.capture_types = [None] * len(info.captures)
            info.param_reps = [BOX] * info.arity
            info.param_types = [None] * info.arity
            info.ret_rep = BOX
            info.ret_type = None
        else:
            info.capture_reps = [self.binding_rep(b) for b in info.captures]
            info.capture_types = [b.type for b in info.captures]
            info.param_reps = [self.binding_rep(b) for b in info.params]
            info.param_types = [b.type for b in info.params]
            # The immediate result is the lambda body's type.  Do not flatten
            # through it: a lambda may itself return a function (currying), and
            # that function must be returned as a boxed closure.
            info.ret_type = lam.body.type
            info.ret_rep = rep_of(lam.body.type)

        # Borrows come from the source annotations (`λ&x`), not from the
        # resolver's binding flag: in boxed/dynamic mode the binding list is
        # what the wrappers use, but the declared borrows are the language
        # contract, and the two must not drift.
        annotations = getattr(lam, "param_borrows", None)
        if annotations is not None and len(annotations) == info.arity:
            info.param_borrows = [bool(x) for x in annotations]
        else:
            info.param_borrows = [b.borrowed for b in info.params]
        info.direct_name = f"@fn_{info.id}"
        info.wrapper_names = [f"@wrap_{info.id}_{k}" for k in range(1, info.arity + 1)]
        info.env_type_names = [f"%env_{info.id}_{k}" for k in range(1, info.arity + 1)]
        info.env_dtors = [f"@env_dtor_{info.id}_{k}" for k in range(1, info.arity + 1)]

        self.lam_infos[id(lam)] = info
        self.pending_infos.append(info)
        self._gen_wrappers(info)
        return info

    def _env_layout(self, info: FunctionInfo, stage: int):
        """Return (type name, field types, capture indexes, argument indexes)."""

        fields: List[str] = ["void (i8*)*"]
        cap_idx: List[int] = []
        for rep in info.capture_reps:
            cap_idx.append(len(fields))
            fields.append(self.rep_type(rep))
        arg_idx: List[int] = []
        for _ in range(stage - 1):
            arg_idx.append(len(fields))
            fields.append("%Value*")
        return info.env_type_names[stage - 1], fields, cap_idx, arg_idx

    def _ensure_env_type(self, info: FunctionInfo, stage: int) -> None:
        ty, fields, _, _ = self._env_layout(info, stage)
        key = f"{ty} = type"
        if any(line.startswith(key) for line in self.type_defs):
            return
        self.type_defs.append(f"{ty} = type {{ {', '.join(fields)} }}")

    def _gen_wrappers(self, info: FunctionInfo) -> None:
        # Product values are unboxed aggregates.  Wrappers would need a boxed
        # representation, so record functions are direct-call-only for now.
        reps = info.capture_reps + info.param_reps + [info.ret_rep]
        if any(rep.startswith("REC:") for rep in reps) or any(info.param_borrows):
            return
        # All stage types must exist before any wrapper is generated, because a
        # wrapper for stage k allocates an environment for stage k+1.
        for stage in range(1, info.arity + 1):
            self._ensure_env_type(info, stage)
        for stage in range(1, info.arity + 1):
            self._gen_env_dtor(info, stage)
            self._gen_wrapper(info, stage)

    def _gen_env_dtor(self, info: FunctionInfo, stage: int) -> None:
        ty, fields, cap_idx, arg_idx = self._env_layout(info, stage)
        b = IRBuilder()
        name = info.env_dtors[stage - 1]
        b.raw(f"define internal void {name}(i8* %raw) {{")
        b.label("entry")
        env = b.new_reg("env")
        b.emit(f"{env} = bitcast i8* %raw to {ty}*")
        for idx in cap_idx:
            if fields[idx] != "%Value*":
                continue
            p = b.new_reg()
            b.emit(f"{p} = getelementptr {ty}, {ty}* {env}, i32 0, i32 {idx}")
            v = b.new_reg()
            b.emit(f"{v} = load %Value*, %Value** {p}")
            emit_release_ir(b, v, self.atomic_rc)
        for idx in arg_idx:
            p = b.new_reg()
            b.emit(f"{p} = getelementptr {ty}, {ty}* {env}, i32 0, i32 {idx}")
            v = b.new_reg()
            b.emit(f"{v} = load %Value*, %Value** {p}")
            emit_release_ir(b, v, self.atomic_rc)
        b.emit("call void @lambda_free_env(i8* %raw)")
        b.emit("ret void")
        b.raw("}")
        self.functions.append(b.render())

    def _load_env_field(self, b: IRBuilder, ty: str, env: str, idx: int,
                        field_ty: str) -> str:
        p = b.new_reg()
        b.emit(f"{p} = getelementptr {ty}, {ty}* {env}, i32 0, i32 {idx}")
        v = b.new_reg()
        b.emit(f"{v} = load {field_ty}, {field_ty}* {p}")
        return v

    def _store_env_field(self, b: IRBuilder, ty: str, env: str, idx: int,
                         field_ty: str, value: str) -> None:
        p = b.new_reg()
        b.emit(f"{p} = getelementptr {ty}, {ty}* {env}, i32 0, i32 {idx}")
        b.emit(f"store {field_ty} {value}, {field_ty}* {p}")

    def _env_size(self, fields: List[str]) -> int:
        # Every field (dtor pointer, capture, applied argument) is 8 bytes on
        # the 64-bit targets this compiler supports.
        return 8 * len(fields)

    def _alloc_env(self, b: IRBuilder, ty: str, fields: List[str],
                   dtor_name: str) -> str:
        raw = b.new_reg("raw")
        b.emit(f"{raw} = call i8* @lambda_alloc_env(i64 {self._env_size(fields)})")
        env = b.new_reg("env")
        b.emit(f"{env} = bitcast i8* {raw} to {ty}*")
        p = b.new_reg()
        b.emit(f"{p} = getelementptr {ty}, {ty}* {env}, i32 0, i32 0")
        b.emit(f"store void (i8*)* {dtor_name}, void (i8*)** {p}")
        return env

    def _gen_wrapper(self, info: FunctionInfo, stage: int) -> None:
        ty, fields, cap_idx, arg_idx = self._env_layout(info, stage)
        b = IRBuilder()
        name = info.wrapper_names[stage - 1]
        b.raw(f"define internal %Value* {name}(i8* %env_raw, %Value* %arg) {{")
        b.label("entry")
        env = b.new_reg("env")
        b.emit(f"{env} = bitcast i8* %env_raw to {ty}*")

        if stage < info.arity:
            nxt = stage + 1
            nty, nfields, ncap_idx, narg_idx = self._env_layout(info, nxt)
            nenv = self._alloc_env(b, nty, nfields, info.env_dtors[nxt - 1])
            for old_idx, new_idx, rep in zip(
                    cap_idx, ncap_idx, info.capture_reps):
                if rep == BOX:
                    v = self._load_env_field(b, ty, env, old_idx, "%Value*")
                    emit_retain_ir(b, v, self.atomic_rc)
                    self._store_env_field(b, nty, nenv, new_idx, "%Value*", v)
                elif rep == F64:
                    v = self._load_env_field(b, ty, env, old_idx, "double")
                    self._store_env_field(b, nty, nenv, new_idx, "double", v)
                else:
                    v = self._load_env_field(b, ty, env, old_idx, "i64")
                    self._store_env_field(b, nty, nenv, new_idx, "i64", v)
            for old_idx, new_idx in zip(arg_idx, narg_idx):
                v = self._load_env_field(b, ty, env, old_idx, "%Value*")
                emit_retain_ir(b, v, self.atomic_rc)
                self._store_env_field(b, nty, nenv, new_idx, "%Value*", v)
            # The newly supplied argument is the last field of the new env.
            new_arg_idx = len(nfields) - 1
            self._store_env_field(b, nty, nenv, new_arg_idx, "%Value*", "%arg")
            env_raw = b.new_reg()
            b.emit(f"{env_raw} = bitcast {nty}* {nenv} to i8*")
            code = b.new_reg()
            b.emit(f"{code} = bitcast %Value* (i8*, %Value*)* {info.wrapper_names[nxt - 1]} to i8*")
            res = b.new_reg()
            b.emit(f"{res} = call %Value* @lambda_make_closure(i8* {code}, i8* {env_raw})")
            b.emit(f"ret %Value* {res}")
            b.raw("}")
            self.functions.append(b.render())
            return

        # Final stage: invoke the unboxed direct entry.
        call_args: List[str] = []
        for idx, rep, ctype in zip(cap_idx, info.capture_reps, info.capture_types):
            if rep == I64:
                v = self._load_env_field(b, ty, env, idx, "i64")
                call_args.append(f"i64 {v}")
            elif rep == F64:
                v = self._load_env_field(b, ty, env, idx, "double")
                call_args.append(f"double {v}")
            else:
                v = self._load_env_field(b, ty, env, idx, "%Value*")
                emit_retain_ir(b, v, self.atomic_rc)
                call_args.append(f"%Value* {v}")
        for j, idx in enumerate(arg_idx):
            rep = info.param_reps[j]
            ptype = info.param_types[j]
            v = self._load_env_field(b, ty, env, idx, "%Value*")
            if rep == I64:
                getter = "@lambda_get_bool" if (not self.dynamic and is_bool_type(ptype)) else "@lambda_get_int"
                raw = b.new_reg()
                b.emit(f"{raw} = call i64 {getter}(%Value* {v})")
                call_args.append(f"i64 {raw}")
            elif rep == F64:
                raw = b.new_reg()
                b.emit(f"{raw} = call double @lambda_get_float(%Value* {v})")
                call_args.append(f"double {raw}")
            else:
                emit_retain_ir(b, v, self.atomic_rc)
                call_args.append(f"%Value* {v}")
        # The argument that triggered this final stage.
        rep = info.param_reps[info.arity - 1]
        ptype = info.param_types[info.arity - 1]
        if rep == I64:
            getter = "@lambda_get_bool" if (not self.dynamic and is_bool_type(ptype)) else "@lambda_get_int"
            raw = b.new_reg()
            b.emit(f"{raw} = call i64 {getter}(%Value* %arg)")
            emit_release_ir(b, "%arg", self.atomic_rc)
            call_args.append(f"i64 {raw}")
        elif rep == F64:
            raw = b.new_reg()
            b.emit(f"{raw} = call double @lambda_get_float(%Value* %arg)")
            emit_release_ir(b, "%arg", self.atomic_rc)
            call_args.append(f"double {raw}")
        else:
            call_args.append("%Value* %arg")

        ret_ty = self.rep_type(info.ret_rep)
        res = b.new_reg("res")
        b.emit(f"{res} = call {ret_ty} {info.direct_name}({', '.join(call_args)})")
        if info.ret_rep == I64:
            box = "@lambda_box_bool" if (not self.dynamic and is_bool_type(info.ret_type)) else "@lambda_box_int"
            boxed = b.new_reg()
            b.emit(f"{boxed} = call %Value* {box}(i64 {res})")
            b.emit(f"ret %Value* {boxed}")
        elif info.ret_rep == F64:
            boxed = b.new_reg()
            b.emit(f"{boxed} = call %Value* @lambda_box_float(double {res})")
            b.emit(f"ret %Value* {boxed}")
        elif info.ret_rep.startswith("REC:"):
            b.emit(f"ret {ret_ty} {res}")
        else:
            b.emit(f"ret %Value* {res}")
        b.raw("}")
        self.functions.append(b.render())

    def _capture_value(self, b: Binding, loc) -> Val:
        if b.kind == PRIM:
            return self.primitive_global(b)
        if b.is_function:
            return self.materialize_function(b)
        if b.borrowed:
            raise CompileError(
                "a borrowed parameter cannot be captured by a closure", loc)
        st = self.find_storage(b.uid)
        if st is None:
            raise CompileError(
                f"captured value '{b.name}' is not available here "
                f"(definitions must be initialised in order)", loc)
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
        val = Val(BOX, st.name, owned=True)
        self.retain(val)
        return val

    def materialize_function(self, b: Binding) -> Val:
        if b.lam is not None:
            info = self.ensure_function(b.lam)
            reps = info.capture_reps + info.param_reps + [info.ret_rep]
            if any(rep.startswith("REC:") for rep in reps):
                raise CompileError(
                    "product-typed functions cannot be used as first-class "
                    "values yet", b.loc)
            if any(info.param_borrows):
                raise CompileError(
                    "functions with borrowed parameters cannot be first-class "
                    "values yet", b.loc)
        if b.kind == TOP_DEF:
            gname = self.top_function_globals.get(b.uid)
            if gname is None:
                raise CompileError(f"no closure for top-level function '{b.name}'", b.loc)
            res = self.new_reg()
            self.emit_inst(f"{res} = load %Value*, %Value** {gname}")
            val = Val(BOX, res, owned=True)
            self.retain(val)
            return val
        if b.lam is None:
            raise CompileError(f"'{b.name}' is not a function", b.loc)
        return self.emit_make_closure(b.lam)

    def emit_make_closure(self, lam: Lam) -> Val:
        info = self.ensure_function(lam)
        reps = info.capture_reps + info.param_reps + [info.ret_rep]
        if any(rep.startswith("REC:") for rep in reps):
            raise CompileError(
                "product-typed functions cannot be captured as closures yet",
                lam.loc)
        if any(info.param_borrows):
            raise CompileError(
                "functions with borrowed parameters cannot be captured as "
                "closures yet", lam.loc)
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
        code = self.new_reg()
        self.emit_inst(f"{code} = bitcast %Value* (i8*, %Value*)* {info.wrapper_names[0]} to i8*")
        res = self.new_reg()
        self.emit_inst(f"{res} = call %Value* @lambda_make_closure(i8* {code}, i8* {env_raw})")
        return Val(BOX, res, owned=True)

    def inline_lambda_arg(self, arg: Node) -> Optional[Lam]:
        if isinstance(arg, Lam):
            return arg
        if isinstance(arg, Var) and arg.binding is not None:
            b = arg.binding
            if b.is_function and b.lam is not None:
                return b.lam
        return None

    def higher_order_inline_safe(self, lam: Lam) -> bool:
        """Whether a known higher-order helper can be safely specialized.

        We only inline when each function-typed parameter is used directly as
        a call head in the helper body.  Passing it onward (for example a
        recursive ``map f`` call) needs a real closure and is left to the
        ordinary ABI.
        """
        func_params = set()
        for b in lam.param_bindings:
            pt = prune(b.type) if b.type is not None else None
            if isinstance(pt, TFun):
                func_params.add(b.uid)
        if not func_params:
            return False
        allowed_heads = set()
        for n in walk(lam.body):
            if isinstance(n, Lam):
                # A nested lambda would capture the specialized argument.
                return False
            if isinstance(n, App):
                head = n.func
                while isinstance(head, App):
                    head = head.func
                if (isinstance(head, Var) and head.binding is not None
                        and head.binding.uid in func_params):
                    allowed_heads.add(id(head))
        for n in walk(lam.body):
            if (isinstance(n, Var) and n.binding is not None
                    and n.binding.uid in func_params
                    and id(n) not in allowed_heads):
                return False
        return bool(allowed_heads)

    def can_inline_higher_order(self, lam: Lam, args: List[Node]) -> bool:
        """Specialize a known pure higher-order helper at its call site.

        This is the first stage of defunctionalization: when a known helper
        takes function parameters and every such argument is a provably pure
        lambda/known function, compile the body in place so the function does
        not need a boxed closure/wrapper for that argument.  It is deliberately
        limited to pure, non-borrowing helpers; effects and aliasing keep the
        ordinary call ABI.
        """
        info = self.lam_infos.get(id(lam))
        if info is None:
            info = self.ensure_function(lam)
        if info is None or len(args) != info.arity:
            return False
        if any(info.param_borrows):
            return False
        if not self.higher_order_inline_safe(lam):
            return False
        has_function = False
        source_types = getattr(lam, "param_types", None) or info.param_types
        for arg, ptype in zip(args, source_types):
            pt = prune(ptype)
            if isinstance(pt, TFun):
                has_function = True
                if self.inline_lambda_arg(arg) is None:
                    return False
        return has_function

    def can_inline_v2_map(self, lam: Lam, args: List[Node]) -> bool:
        info = self.lam_infos.get(id(lam))
        if info is None:
            info = self.ensure_function(lam)
        if info is None or len(args) != info.arity or any(info.param_borrows):
            return False
        if self.dynamic:
            return False
        # Only the known generic vector map is specialized for now.  This
        # avoids the ownership complexities of a general inliner.
        for arg, ptype in zip(args, info.param_types):
            pt = prune(ptype)
            if isinstance(pt, TFun):
                actual = self.inline_lambda_arg(arg)
                if actual is None or not self.lambda_purity.get(id(actual), False):
                    return False
            elif not isinstance(arg, (Var, Lit)):
                return False
        return True

    def compile_inline_call(self, lam: Lam, args: List[Node], node: Node) -> Optional[Val]:
        info = self.lam_infos.get(id(lam))
        if info is None:
            info = self.ensure_function(lam)
        if info is None:
            return None
        saved = dict(self.inline_lambdas)
        saved_names = dict(self.inline_lambda_names)
        boxed_args: List[Val] = []
        self.push_scope()
        try:
            source_types = getattr(lam, "param_types", None) or info.param_types
            for arg, param, ptype, rep in zip(args, info.params,
                                              source_types, info.param_reps):
                pt = prune(ptype)
                if isinstance(pt, TFun):
                    actual = self.inline_lambda_arg(arg)
                    if actual is None:
                        raise CompileError("pure function argument required", node.loc)
                    self.inline_lambdas[param.uid] = actual
                    self.inline_lambda_names[param.name] = actual
                else:
                    val = self.compile(arg, is_tail=False)
                    if val is None:
                        raise CompileError("inline argument produced no value", node.loc)
                    val = self.coerce(val, rep, arg.type)
                    if rep == BOX:
                        boxed_args.append(val)
                    self.scope_stack[-1][param.uid] = Storage(rep, val.name)
            res = self.compile(lam.body, is_tail=False)
            if res is None:
                raise CompileError("inlined function produced no value", node.loc)
            res = self.coerce(res, rep_of(node.type), node.type)
            for v in boxed_args:
                self.release(v)
            return res
        finally:
            self.pop_scope()
            self.inline_lambdas = saved
            self.inline_lambda_names = saved_names

    def apply_closure_chain(self, fn: Val, args: List[Node], result_type,
                            is_tail: bool) -> Optional[Val]:
        cur = fn
        for arg in args:
            if cur.rep != BOX:
                cur = self.coerce(cur, BOX, None)
            argval = self.compile(arg, is_tail=False)
            if argval is None:
                return None
            argval = self.coerce(argval, BOX, arg.type)
            argval = self.ensure_owned(argval)
            self.emit_inst(f"call void @lambda_check_function(%Value* {cur.name})")
            code_p = self.new_reg()
            self.emit_inst(f"{code_p} = getelementptr %Value, %Value* {cur.name}, i32 0, i32 3")
            code = self.new_reg()
            self.emit_inst(f"{code} = load i8*, i8** {code_p}")
            env_p = self.new_reg()
            self.emit_inst(f"{env_p} = getelementptr %Value, %Value* {cur.name}, i32 0, i32 2")
            env_i = self.new_reg()
            self.emit_inst(f"{env_i} = load i64, i64* {env_p}")
            env = self.new_reg()
            self.emit_inst(f"{env} = inttoptr i64 {env_i} to i8*")
            res = self.new_reg("res")
            # Closure code pointers are stored as i8*; LLVM 14 needs an
            # explicit function-pointer cast before an indirect call.
            fnptr = self.new_reg("fnp")
            self.emit_inst(
                f"{fnptr} = bitcast i8* {code} to %Value* (i8*, %Value*)*")
            self.emit_inst(
                f"{res} = call %Value* {fnptr}(i8* {env}, %Value* {argval.name})")
            self.release(cur)
            cur = Val(BOX, res, owned=True)
        target = BOX if self.dynamic else rep_of(result_type)
        cur = self.coerce(cur, target, result_type)
        if is_tail:
            self.emit_return(cur, result_type)
            return None
        return cur
