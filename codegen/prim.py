"""Primitive lowering: typed primitives emit unboxed operations, boxed
primitives emit the dynamic-ABI equivalents."""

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

from .common import CMP_OP, OP_FN, Val, _scalar_array_kind, float_const


class PrimMixin:
    """Primitive lowering: typed (unboxed) and dynamic (boxed) variants."""

    def compile_prim_app(self, b: Binding, args: List[Node], node: App,
                         is_tail: bool) -> Optional[Val]:
        op = OP_CANON.get(b.name)
        if op is None:
            raise CompileError(f"unknown primitive '{b.name}'", b.loc)
        arity = PRIM_ARITY.get(op, 0)
        if op == "nil" and args:
            raise CompileError("nil is not a function", node.loc)
        if op in ("read_line", "read_int", "read_float") and not self.allow_input:
            raise CompileError(
                "terminal input is disabled; recompile with --input", node.loc)
        if op == "cycle":
            if len(args) != 1:
                raise CompileError("cycle takes exactly one state value", node.loc)
            v = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_cycle(%Value* {v.name})")
            return Val(BOX, res, owned=True)
        if op in ("write_bytes", "write_f64s", "write_i64s"):
            if not self.allow_data:
                raise CompileError(
                    "binary output is disabled; recompile with --data", node.loc)
            if len(args) != 1:
                raise CompileError(
                    f"'{op}' takes exactly one array argument", node.loc)
            a = self._array_borrow(args[0])
            fn = {
                "write_bytes": "@lambda_op_write_bytes",
                "write_f64s": "@lambda_op_write_f64s",
                "write_i64s": "@lambda_op_write_i64s",
            }[op]
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 {fn}(%Value* {a.name})")
            self.release(a)
            return Val(I64, res)
        if op == "pmap":
            if len(args) < 2:
                raise CompileError(
                    "pmap must be applied to a provably pure function and a list",
                    node.loc)
            self.check_pmap_function(args[0], node.loc)
        if op == "arrayf_pmap":
            if len(args) < 2:
                raise CompileError(
                    "arrayf-pmap must be applied to an Int -> Float function "
                    "and a length", node.loc)
        if op == "arrayi_pmap":
            if len(args) < 2:
                raise CompileError(
                    "arrayi-pmap must be applied to a provably pure Int -> Int "
                    "function and a length", node.loc)
            self.check_pmap_function(args[0], node.loc)
        if op == "arrayi_pmap_chunk":
            if len(args) < 3:
                raise CompileError(
                    "arrayi-pmap-chunk must be applied to a provably pure "
                    "Int -> Int function, a length and a chunk size", node.loc)
            self.check_pmap_function(args[0], node.loc)
        # Constant-like primitives (argc) work without arguments even in the
        # boxed path; the remaining zero-arity forms need staged application.
        if op == "argc" and not args:
            if self.dynamic:
                res = self.new_reg()
                self.emit_inst(f"{res} = call i64 @lambda_op_argc()")
                boxed = self.new_reg()
                self.emit_inst(f"{boxed} = call %Value* @lambda_box_int(i64 {res})")
                val = Val(BOX, boxed, owned=True)
            else:
                res = self.new_reg()
                self.emit_inst(f"{res} = call i64 @lambda_op_argc()")
                val = Val(I64, res)
            if is_tail:
                self.emit_return(val, node.type)
                return None
            return val
        if self.dynamic:
            if len(args) == arity and arity > 0:
                val = self.emit_boxed_primitive(op, args, node)
                if is_tail and val is not None:
                    self.emit_return(val, node.type)
                    return None
                return val
            clo = self.primitive_global(b)
            return self.apply_closure_chain(clo, args, node.type, is_tail)

        if len(args) == arity:
            val = self.emit_typed_primitive(op, args, node)
            if val is None:
                return None
            if is_tail:
                self.emit_return(val, node.type)
                return None
            return val
        clo = self.primitive_global(b)
        return self.apply_closure_chain(clo, args, node.type, is_tail)

    def _prim_arg(self, node: Node, rep: str, hint) -> Val:
        val = self.compile(node, is_tail=False)
        if val is None:
            raise CompileError("primitive argument did not produce a value", node.loc)
        val = self.coerce(val, rep, hint if hint is not None else node.type)
        if rep == BOX and val.borrowed:
            # A primitive takes ownership of its boxed argument.  When the
            # source is a borrowed inspection, pass a retained copy and let
            # the primitive consume that copy; the caller's borrow itself
            # stays untouched.  Array/world mutation paths reject borrowed
            # handles explicitly before reaching here.
            return self.retain(Val(BOX, val.name, owned=False))
        return self.ensure_owned(val) if rep == BOX else val

    def emit_typed_primitive(self, op: str, args: List[Node], node: App) -> Optional[Val]:
        if op in ("add", "sub", "mul", "div", "mod"):
            rep = self.node_rep(args[0])
            a = self._prim_arg(args[0], rep, args[0].type)
            b = self._prim_arg(args[1], rep, args[1].type)
            res = self.new_reg()
            if rep == F64:
                inst = {"add": "fadd", "sub": "fsub", "mul": "fmul",
                        "div": "fdiv", "mod": "frem"}[op]
                self.emit_inst(f"{res} = {inst} double {a.name}, {b.name}")
                return Val(F64, res)
            if op in ("add", "sub", "mul"):
                self.emit_inst(f"{res} = {op} i64 {a.name}, {b.name}")
                return Val(I64, res)
            # A literal non-zero divisor (other than the INT64_MIN/-1 edge)
            # can use the native instruction; dynamic divisors keep the
            # checked helper so division by zero remains a clean error.
            lit_value = self.const_int_value(args[1])
            if lit_value is not None and lit_value != 0 and lit_value != -1:
                inst = "sdiv" if op == "div" else "srem"
                div = self.new_reg()
                self.emit_inst(f"{div} = add i64 0, {lit_value}")
                self.emit_inst(f"{res} = {inst} i64 {a.name}, {div}")
                return Val(I64, res)
            fn = "lambda_div_i64" if op == "div" else "lambda_mod_i64"
            self.emit_inst(f"{res} = call i64 @{fn}(i64 {a.name}, i64 {b.name})")
            return Val(I64, res)
        if op in ("lt", "le", "gt", "ge"):
            rep = self.node_rep(args[0])
            a = self._prim_arg(args[0], rep, args[0].type)
            b = self._prim_arg(args[1], rep, args[1].type)
            t = self.new_reg()
            if rep == F64:
                cmp = {"lt": "olt", "le": "ole", "gt": "ogt", "ge": "oge"}[op]
                self.emit_inst(f"{t} = fcmp {cmp} double {a.name}, {b.name}")
            else:
                cmp = CMP_OP[op]
                self.emit_inst(f"{t} = icmp {cmp} i64 {a.name}, {b.name}")
            res = self.new_reg()
            self.emit_inst(f"{res} = zext i1 {t} to i64")
            return Val(I64, res)
        if op == "eq":
            rep = self.node_rep(args[0])
            a = self._prim_arg(args[0], rep, args[0].type)
            b = self._prim_arg(args[1], rep, args[1].type)
            if a.rep == I64 and b.rep == I64:
                t = self.new_reg()
                self.emit_inst(f"{t} = icmp eq i64 {a.name}, {b.name}")
                res = self.new_reg()
                self.emit_inst(f"{res} = zext i1 {t} to i64")
                return Val(I64, res)
            if a.rep == F64 and b.rep == F64:
                t = self.new_reg()
                self.emit_inst(f"{t} = fcmp oeq double {a.name}, {b.name}")
                res = self.new_reg()
                self.emit_inst(f"{res} = zext i1 {t} to i64")
                return Val(I64, res)
            a = self.coerce(a, BOX, args[0].type)
            b = self.coerce(b, BOX, args[1].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_eq(%Value* {a.name}, %Value* {b.name})")
            return self.coerce(Val(BOX, res, owned=True), I64, node.type)
        if op == "not":
            a = self._prim_arg(args[0], I64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = xor i64 {a.name}, 1")
            return Val(I64, res)
        if op in ("and", "or"):
            # Evaluate both operands; with short-circuit operands that already
            # contain `if`, the 0/1 of the first is exactly the identity for
            # the second, so this equals the short-circuit result.
            a = self._prim_arg(args[0], I64, args[0].type)
            b = self._prim_arg(args[1], I64, args[1].type)
            res = self.new_reg()
            inst = "and" if op == "and" else "or"
            self.emit_inst(f"{res} = {inst} i64 {a.name}, {b.name}")
            return Val(I64, res)
        if op == "cons":
            head = self._prim_arg(args[0], self.node_rep(args[0]), args[0].type)
            head = self.coerce(head, BOX, args[0].type)
            tail = self._prim_arg(args[1], BOX, args[1].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_cons(%Value* {head.name}, %Value* {tail.name})")
            return Val(BOX, res, owned=True)
        if op == "head":
            lst = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_head(%Value* {lst.name})")
            return self.coerce(Val(BOX, res, owned=True), self.node_rep(node), node.type)
        if op == "tail":
            lst = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_tail(%Value* {lst.name})")
            return Val(BOX, res, owned=True)
        if op == "empty":
            lst = self._prim_arg(args[0], BOX, args[0].type)
            tag_p = self.new_reg()
            self.emit_inst(f"{tag_p} = getelementptr %Value, %Value* {lst.name}, i32 0, i32 0")
            tag = self.new_reg()
            self.emit_inst(f"{tag} = load i32, i32* {tag_p}")
            is_nil = self.new_reg()
            self.emit_inst(f"{is_nil} = icmp eq i32 {tag}, 5")
            res = self.new_reg()
            self.emit_inst(f"{res} = zext i1 {is_nil} to i64")
            self.release(lst)
            return Val(I64, res)
        if op == "nil":
            return self.nil_value()
        if op == "int_to_str":
            a = self._prim_arg(args[0], I64, args[0].type)
            boxed = self.box(a, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_int_to_str(%Value* {boxed.name})")
            return Val(BOX, res, owned=True)
        if op in ("str_byte_at", "str_utf8_at", "str_codepoint_at"):
            a = self._array_borrow(args[0])
            idx = self._prim_arg(args[1], I64, args[1].type)
            fn = {"str_byte_at": "@lambda_str_byte_at",
                  "str_utf8_at": "@lambda_str_utf8_at",
                  "str_codepoint_at": "@lambda_str_codepoint_at"}[op]
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 {fn}(%Value* {a.name}, i64 {idx.name})")
            self.release(a)
            return Val(I64, res)
        if op in ("str_byte_length", "str_codepoint_length", "str_valid_utf8"):
            a = self._array_borrow(args[0])
            fn = {"str_byte_length": "@lambda_str_byte_length",
                  "str_codepoint_length": "@lambda_str_codepoint_length",
                  "str_valid_utf8": "@lambda_str_valid_utf8"}[op]
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 {fn}(%Value* {a.name})")
            self.release(a)
            return Val(I64, res)
        if op == "str_to_utf16le":
            a = self._array_borrow(args[0])
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_str_to_utf16le(%Value* {a.name})")
            self.release(a)
            return Val(BOX, res, owned=True)
        if op == "str_to_utf16le_bytes":
            a = self._array_borrow(args[0])
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_str_to_utf16le_bytes(%Value* {a.name})")
            self.release(a)
            return Val(BOX, res, owned=True)
        if op == "utf16le_bytes_to_str":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_utf16le_bytes_to_str(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "utf16le_to_str":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_utf16le_to_str(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "read_file_io":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_read_file_io(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "read_file_bytes":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_read_file_bytes(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "str_to_int":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_str_to_int(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), I64, node.type)
        if op == "argc":
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 @lambda_op_argc()")
            return Val(I64, res)
        if op == "argv":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_argv(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op in ("str_to_arrayb", "arrayb_to_str"):
            a = self._prim_arg(args[0], BOX, args[0].type)
            fn = "@lambda_op_str_to_arrayb" if op == "str_to_arrayb" else "@lambda_op_arrayb_to_str"
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* {fn}(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "str_to_list":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_str_to_list(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "str_len":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_str_len(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), I64, node.type)
        if op == "str_append":
            a = self._prim_arg(args[0], BOX, args[0].type)
            b = self._prim_arg(args[1], BOX, args[1].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_str_append(%Value* {a.name}, %Value* {b.name})")
            return Val(BOX, res, owned=True)
        if op == "read_file":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_read_file(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "write_file":
            path = self._prim_arg(args[0], BOX, args[0].type)
            data = self._prim_arg(args[1], BOX, args[1].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call i64 @lambda_op_write_file(%Value* {path.name}, %Value* {data.name})")
            return Val(I64, res)
        if op == "read_line":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_read_line(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "read_int":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_read_int(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), I64, node.type)
        if op == "read_float":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_read_float(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), F64, node.type)
        if op in ("print", "println"):
            arg_type = prune(args[0].type) if args[0].type is not None else None
            if isinstance(arg_type, TAdt) and self.dynamic:
                raw = self.compile(args[0], is_tail=False)
                if raw is None:
                    return None
                raw = self.coerce(raw, BOX, args[0].type)
                printer = self._ensure_boxed_adt_printer(arg_type)
                if printer is not None:
                    self.emit_inst(f"call void {printer}(%Value* {raw.name})")
                    return raw
            if (not self.dynamic and isinstance(arg_type, TAdt)
                    and arg_type.layout == "arena"):
                raw = self.compile(args[0], is_tail=False)
                if raw is None:
                    return None
                raw = self.coerce(raw, I64, args[0].type)
                printer = self._ensure_adt_printer(arg_type)
                if printer is not None:
                    self.emit_inst(f"call void {printer}(i64 {raw.name})")
                    return raw
            a = self.compile(args[0], is_tail=False)
            if a is None:
                return None
            a = self.coerce(a, self.node_rep(args[0]), args[0].type)
            boxed = self.coerce(a, BOX, args[0].type)
            fn = "@lambda_op_print" if op == "print" else "@lambda_op_println"
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* {fn}(%Value* {boxed.name})")
            return self.coerce(Val(BOX, res, owned=True), self.node_rep(node), node.type)
        if op == "fix":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_fix(%Value* {a.name})")
            return Val(BOX, res, owned=True)
        if op == "abs":
            rep = self.node_rep(args[0])
            a = self._prim_arg(args[0], rep, args[0].type)
            res = self.new_reg()
            if rep == F64:
                self.emit_inst(f"{res} = call double @llvm.fabs.f64(double {a.name})")
                return Val(F64, res)
            is_neg = self.new_reg()
            self.emit_inst(f"{is_neg} = icmp slt i64 {a.name}, 0")
            neg = self.new_reg()
            self.emit_inst(f"{neg} = sub i64 0, {a.name}")
            self.emit_inst(f"{res} = select i1 {is_neg}, i64 {neg}, i64 {a.name}")
            return Val(I64, res)
        if op == "int_to_float":
            a = self._prim_arg(args[0], I64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = sitofp i64 {a.name} to double")
            return Val(F64, res)
        if op == "float_to_int":
            a = self._prim_arg(args[0], F64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 @lambda_ftoi(double {a.name})")
            return Val(I64, res)
        if op == "str_to_float":
            a = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_str_to_float(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), F64, node.type)
        if op == "float_to_str":
            a = self._prim_arg(args[0], F64, args[0].type)
            boxed = self.box(a, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_float_to_str(%Value* {boxed.name})")
            return Val(BOX, res, owned=True)
        if op in ("sqrt", "sin", "cos", "tan", "asin", "acos", "atan",
                  "exp", "ln", "log10", "log2", "floor", "ceil", "round", "trunc"):
            a = self._prim_arg(args[0], F64, args[0].type)
            intrinsic = {
                "sqrt": "@llvm.sqrt.f64", "floor": "@llvm.floor.f64",
                "ceil": "@llvm.ceil.f64", "round": "@llvm.round.f64",
                "trunc": "@llvm.trunc.f64",
            }.get(op)
            if intrinsic:
                res = self.new_reg()
                self.emit_inst(f"{res} = call double {intrinsic}(double {a.name})")
            else:
                cname = {"ln": "log", "log10": "log10", "log2": "log2"}.get(op, op)
                res = self.new_reg()
                self.emit_inst(f"{res} = call double @{cname}(double {a.name})")
            return Val(F64, res)
        if op in ("pow", "atan2"):
            a = self._prim_arg(args[0], F64, args[0].type)
            b = self._prim_arg(args[1], F64, args[1].type)
            fn = "@llvm.pow.f64" if op == "pow" else "@atan2"
            res = self.new_reg()
            self.emit_inst(f"{res} = call double {fn}(double {a.name}, double {b.name})")
            return Val(F64, res)
        if op == "pi":
            return Val(F64, float_const(math.pi))
        if op == "e":
            return Val(F64, float_const(math.e))
        if op in ("bit_and", "bit_or", "bit_xor", "shl", "shr"):
            a = self._prim_arg(args[0], I64, args[0].type)
            b = self._prim_arg(args[1], I64, args[1].type)
            inst = {"bit_and": "and", "bit_or": "or", "bit_xor": "xor",
                    "shl": "shl", "shr": "lshr"}[op]
            res = self.new_reg()
            if op in ("shl", "shr"):
                shift = self.new_reg()
                self.emit_inst(f"{shift} = and i64 {b.name}, 63")
                self.emit_inst(f"{res} = {inst} i64 {a.name}, {shift}")
            else:
                self.emit_inst(f"{res} = {inst} i64 {a.name}, {b.name}")
            return Val(I64, res)
        if op == "bit_not":
            a = self._prim_arg(args[0], I64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = xor i64 {a.name}, -1")
            return Val(I64, res)
        if op == "popcount":
            a = self._prim_arg(args[0], I64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call i64 @llvm.ctpop.i64(i64 {a.name})")
            return Val(I64, res)
        if op in ("sum", "product"):
            lst = self._prim_arg(args[0], BOX, args[0].type)
            target = self.node_rep(node)
            raw = self.new_reg()
            if target == F64:
                fn = "@lambda_sum_f64" if op == "sum" else "@lambda_product_f64"
                self.emit_inst(f"{raw} = call double {fn}(%Value* {lst.name})")
                return Val(F64, raw)
            fn = "@lambda_sum_i64" if op == "sum" else "@lambda_product_i64"
            self.emit_inst(f"{raw} = call i64 {fn}(%Value* {lst.name})")
            return Val(I64, raw)
        if op == "range":
            lo = self._prim_arg(args[0], I64, args[0].type)
            hi = self._prim_arg(args[1], I64, args[1].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_range(i64 {lo.name}, i64 {hi.name})")
            return Val(BOX, res, owned=True)
        if op in ("map", "pmap"):
            f = self._prim_arg(args[0], BOX, args[0].type)
            lst = self._prim_arg(args[1], BOX, args[1].type)
            fn = "@lambda_op_map" if op == "map" else "@lambda_op_pmap"
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* {fn}(%Value* {f.name}, %Value* {lst.name})")
            return Val(BOX, res, owned=True)
        if op == "immortalize":
            a = self.compile(args[0], is_tail=False)
            if a is None:
                return None
            a = self.coerce(a, BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_op_immortalize(%Value* {a.name})")
            return self.coerce(Val(BOX, res, owned=True), self.node_rep(node), node.type)
        if op == "arrayi_pmap":
            n = self._prim_arg(args[1], I64, args[1].type)
            pure = self.pmap_function_pure(args[0])
            inline = self.pmap_inline_lambda(args[0], I64) if pure else None
            if inline is not None:
                return self.compile_pmap_inline(inline, n, I64)
            f = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_arrayi_pmap(%Value* {f.name}, i64 {n.name})")
            return Val(BOX, res, owned=True)
        if op == "arrayf_pmap_into":
            n = self._prim_arg(args[2], I64, args[2].type)
            pure = self.pmap_function_pure(args[0])
            inline = self.pmap_inline_lambda(args[0], F64) if pure else None
            dst = self._prim_arg(args[1], BOX, args[1].type)
            if inline is not None:
                return self.compile_pmap_inline_into(inline, dst, n)
            f = self._prim_arg(args[0], BOX, args[0].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_arrayf_pmap_into(%Value* {f.name}, %Value* {dst.name}, i64 {n.name})")
            return Val(BOX, res, owned=True)
        if op == "arrayf_pmap":
            n = self._prim_arg(args[1], I64, args[1].type)
            pure = self.pmap_function_pure(args[0])
            inline = self.pmap_inline_lambda(args[0]) if pure else None
            if inline is not None:
                if os.environ.get("LAMBDA_RAWLOOP"):
                    return self.compile_pmap_parallel(inline, n)
                return self.compile_pmap_inline(inline, n, F64)
            f = self._prim_arg(args[0], BOX, args[0].type)
            gpu = self._gpu_pmap_source(args[0]) if pure else None
            res = self.new_reg()
            if gpu is not None:
                source, cap = gpu
                gid = self._gpu_source_global(source)
                if cap is not None:
                    capvar = Var(cap.name, node.loc)
                    capvar.binding = cap
                    capvar.type = cap.type
                    av = self._array_borrow(capvar)
                    self.emit_inst(
                        f"{res} = call %Value* @lambda_gpu_arrayf_pmap1("
                        f"%Value* {f.name}, i64 {n.name}, i8* {gid}, %Value* {av.name})")
                else:
                    self.emit_inst(
                        f"{res} = call %Value* @lambda_gpu_arrayf_pmap("
                        f"%Value* {f.name}, i64 {n.name}, i8* {gid})")
            elif pure:
                self.emit_inst(
                    f"{res} = call %Value* @lambda_arrayf_pmap(%Value* {f.name}, i64 {n.name})")
            else:
                self.emit_inst(
                    f"{res} = call %Value* @lambda_arrayf_map(%Value* {f.name}, i64 {n.name})")
            return Val(BOX, res, owned=True)
        if op == "arrayi_pmap_chunk":
            f = self._prim_arg(args[0], BOX, args[0].type)
            n = self._prim_arg(args[1], I64, args[1].type)
            chunk = self._prim_arg(args[2], I64, args[2].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_arrayi_pmap_chunk("
                f"%Value* {f.name}, i64 {n.name}, i64 {chunk.name})")
            return Val(BOX, res, owned=True)
        if op in ("array_of", "array_new"):
            if op == "array_of":
                elem_t = args[0].type
                lty = prune(elem_t)
                elem = lty.elem if isinstance(lty, TList) else None
                scalar = _scalar_array_kind(elem)
                if scalar is not None:
                    lst = self._prim_arg(args[0], BOX, args[0].type)
                    fn = {"i": "@lambda_arrayi_of", "f": "@lambda_arrayf_of",
                          "b": "@lambda_arrayb_of"}[scalar]
                    res = self.new_reg()
                    self.emit_inst(f"{res} = call %Value* {fn}(%Value* {lst.name})")
                    return Val(BOX, res, owned=True)
                lst = self._prim_arg(args[0], BOX, args[0].type)
                res = self.new_reg()
                self.emit_inst(
                    f"{res} = call %Value* @lambda_arrayg_of(%Value* {lst.name})")
                return Val(BOX, res, owned=True)
            elem = args[1].type
            scalar = _scalar_array_kind(elem)
            n = self._prim_arg(args[0], I64, args[0].type)
            if scalar is not None:
                if scalar == "f":
                    init = self._prim_arg(args[1], F64, args[1].type)
                    fn, sig = "@lambda_arrayf_new", f"i64 {n.name}, double {init.name}"
                else:
                    init = self._prim_arg(args[1], I64, args[1].type)
                    fn = "@lambda_arrayi_new" if scalar == "i" else "@lambda_arrayb_new"
                    sig = f"i64 {n.name}, i64 {init.name}"
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* {fn}({sig})")
                return Val(BOX, res, owned=True)
            init = self._prim_arg(args[1], BOX, args[1].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_arrayg_new(i64 {n.name}, %Value* {init.name})")
            return Val(BOX, res, owned=True)
        if op in ("array_get", "array_set", "array_length", "array_clone"):
            aty = prune(args[0].type)
            if not isinstance(aty, TArrayG):
                if isinstance(aty, TCon) and aty.name in ("ArrayI", "ArrayF", "ArrayB"):
                    suffix = {"ArrayI": "i", "ArrayF": "f", "ArrayB": "b"}[aty.name]
                    op = f"array{suffix}_" + op.split("_", 1)[1]
                else:
                    raise CompileError(
                        f"array operation requires Array<T>, got {aty!r}",
                        node.loc)
            else:
                if op == "array_set":
                    if (isinstance(args[0], Var) and args[0].binding is not None
                            and args[0].binding.borrowed):
                        raise CompileError(
                            "cannot mutate a borrowed array parameter",
                            args[0].loc)
                    a = self._move_array_param(args[0])
                    if a is None:
                        a = self._prim_arg(args[0], BOX, args[0].type)
                    idx = self._prim_arg(args[1], I64, args[1].type)
                    v = self._prim_arg(args[2], BOX, args[2].type)
                    res = self.new_reg()
                    self.emit_inst(
                        f"{res} = call %Value* @lambda_arrayg_set("
                        f"%Value* {a.name}, i64 {idx.name}, %Value* {v.name})")
                    return Val(BOX, res, owned=True)
                a = self._array_borrow(args[0])
                if op == "array_get":
                    idx = self._prim_arg(args[1], I64, args[1].type)
                    res = self.new_reg()
                    self.emit_inst(
                        f"{res} = call %Value* @lambda_arrayg_get("
                        f"%Value* {a.name}, i64 {idx.name})")
                    self.release(a)
                    return Val(BOX, res, owned=True)
                if op == "array_length":
                    res = self.new_reg()
                    self.emit_inst(
                        f"{res} = call i64 @lambda_arrayg_length(%Value* {a.name})")
                    self.release(a)
                    return Val(I64, res)
                res = self.new_reg()
                self.emit_inst(
                    f"{res} = call %Value* @lambda_arrayg_clone(%Value* {a.name})")
                self.release(a)
                return Val(BOX, res, owned=True)
        if op == "world_new":
            n = self._prim_arg(args[0], I64, args[0].type)
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_arrayi_new(i64 {n.name}, i64 0)")
            return Val(BOX, res, owned=True)
        if op == "world_get":
            a = self._array_borrow(args[0])
            idx = self._prim_arg(args[1], I64, args[1].type)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call i64 @lambda_arrayi_get(%Value* {a.name}, i64 {idx.name})")
            self.release(a)
            return Val(I64, res)
        if op == "world_set":
            if (isinstance(args[0], Var) and args[0].binding is not None
                    and args[0].binding.borrowed):
                raise CompileError("cannot mutate a borrowed world", args[0].loc)
            a = self._move_array_param(args[0])
            if a is None:
                a = self._prim_arg(args[0], BOX, args[0].type)
            idx = self._prim_arg(args[1], I64, args[1].type)
            v = self._prim_arg(args[2], I64, args[2].type)
            self.emit_inst(
                f"call void @lambda_arrayi_set(%Value* {a.name}, i64 "
                f"{idx.name}, i64 {v.name})")
            return Val(BOX, a.name, owned=True)
        if op == "world_length":
            a = self._array_borrow(args[0])
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call i64 @lambda_arrayi_length(%Value* {a.name})")
            self.release(a)
            return Val(I64, res)
        if op == "world_clone":
            a = self._array_borrow(args[0])
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_arrayi_clone(%Value* {a.name})")
            self.release(a)
            return Val(BOX, res, owned=True)
        if op in ("arrayf_of", "arrayi_of", "arrayb_of"):
            lst = self._prim_arg(args[0], BOX, args[0].type)
            fn = {"arrayf_of": "@lambda_arrayf_of",
                  "arrayi_of": "@lambda_arrayi_of",
                  "arrayb_of": "@lambda_arrayb_of"}[op]
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* {fn}(%Value* {lst.name})")
            return Val(BOX, res, owned=True)
        if op in ("arrayf", "arrayi", "arrayb"):
            n = self._prim_arg(args[0], I64, args[0].type)
            if op == "arrayf":
                init = self._prim_arg(args[1], F64, args[1].type)
                fn = "@lambda_arrayf_new"
                sig = f"i64 {n.name}, double {init.name}"
            else:
                init = self._prim_arg(args[1], I64, args[1].type)
                fn = "@lambda_arrayi_new" if op == "arrayi" else "@lambda_arrayb_new"
                sig = f"i64 {n.name}, i64 {init.name}"
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* {fn}({sig})")
            return Val(BOX, res, owned=True)
        if op == "arrayf_get_unchecked":
            a = self._array_borrow(args[0])
            idx = self._prim_arg(args[1], I64, args[1].type)
            ptr = self._array_element_ptr(a, idx, "double")
            raw = self.new_reg()
            self.emit_inst(f"{raw} = load double, double* {ptr}")
            self.release(a)
            return Val(F64, raw)
        if op in ("arrayf_get", "arrayi_get", "arrayb_get",
                  "arrayf_get_ro", "arrayi_get_ro", "arrayb_get_ro"):
            a = self._array_borrow(args[0])
            idx = self._prim_arg(args[1], I64, args[1].type)
            if op.startswith("arrayf"):
                llty = "double"
            elif op.startswith("arrayi"):
                llty = "i64"
            else:
                llty = "i8"
            self._array_bounds(a, idx)
            ptr = self._array_element_ptr(a, idx, llty)
            raw = self.new_reg()
            if llty == "i8":
                byte = self.new_reg()
                self.emit_inst(f"{byte} = load i8, i8* {ptr}")
                self.emit_inst(f"{raw} = zext i8 {byte} to i64")
            else:
                self.emit_inst(f"{raw} = load {llty}, {llty}* {ptr}")
            self.release(a)
            return Val(F64 if llty == "double" else I64, raw)
        if op in ("arrayf_set", "arrayi_set", "arrayb_set"):
            if (isinstance(args[0], Var) and args[0].binding is not None
                    and args[0].binding.borrowed):
                raise CompileError(
                    "cannot mutate a borrowed array parameter", args[0].loc)
            a = self._move_array_param(args[0])
            if a is None:
                a = self._prim_arg(args[0], BOX, args[0].type)
            idx = self._prim_arg(args[1], I64, args[1].type)
            base = op.replace("_set", "")
            vrep = F64 if base == "arrayf" else I64
            v = self._prim_arg(args[2], vrep, args[2].type)
            if base == "arrayb":
                # Keep the C call for the 0..255 range check.
                self.emit_inst(
                    f"call void @lambda_{base}_set(%Value* {a.name}, i64 {idx.name}, "
                    f"i64 {v.name})")
            else:
                llty = "double" if base == "arrayf" else "i64"
                self._array_bounds(a, idx)
                ptr = self._array_element_ptr(a, idx, llty)
                self.emit_inst(f"store {llty} {v.name}, {llty}* {ptr}")
            return Val(BOX, a.name, owned=True)
        if op in ("arrayi_sum", "arrayf_sum"):
            a = self._array_borrow(args[0])
            res = self.new_reg()
            if op == "arrayi_sum":
                self.emit_inst(f"{res} = call i64 @lambda_arrayi_sum(%Value* {a.name})")
                self.release(a)
                return Val(I64, res)
            self.emit_inst(f"{res} = call double @lambda_arrayf_sum(%Value* {a.name})")
            self.release(a)
            return Val(F64, res)
        if op in ("arrayf_length", "arrayi_length", "arrayb_length"):
            a = self._array_borrow(args[0])
            meta = self.array_meta.get(a.name)
            if meta is not None:
                res = meta[0]
            else:
                lenp = self.new_reg()
                self.emit_inst(
                    f"{lenp} = getelementptr %Value, %Value* {a.name}, i32 0, i32 2")
                res = self.new_reg()
                self.emit_inst(
                    f"{res} = load i64, i64* {lenp}, !invariant.load !0")
            self.release(a)
            return Val(I64, res)
        if op in ("arrayf_clone", "arrayi_clone", "arrayb_clone"):
            a = self._array_borrow(args[0])
            base = op.replace("_clone", "")
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_{base}_clone(%Value* {a.name})")
            self.release(a)
            return Val(BOX, res, owned=True)
        raise CompileError(f"primitive '{op}' is not implemented", node.loc)

    def emit_boxed_primitive(self, op: str, args: List[Node], node: App) -> Optional[Val]:
        if op == "nil":
            return self.nil_value()
        if op in ("print", "println"):
            arg_type = prune(args[0].type) if args else None
            if isinstance(arg_type, TAdt):
                raw = self.compile(args[0], is_tail=False)
                if raw is None:
                    return None
                raw = self.coerce(raw, BOX, args[0].type)
                printer = self._ensure_boxed_adt_printer(arg_type)
                if printer is not None:
                    self.emit_inst(f"call void {printer}(%Value* {raw.name})")
                    return raw
        vals: List[Val] = []
        for a in args:
            v = self.compile(a, is_tail=False)
            if v is None:
                return None
            v = self.coerce(v, BOX, a.type)
            vals.append(self.ensure_owned(v))
        if op == "write_file":
            if len(vals) != 2:
                raise CompileError("write_file needs two arguments", node.loc)
            raw = self.new_reg()
            self.emit_inst(f"{raw} = call i64 @lambda_op_write_file(%Value* {vals[0].name}, %Value* {vals[1].name})")
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_box_int(i64 {raw})")
            return Val(BOX, res, owned=True)
        if op in OP_FN:
            fn = OP_FN[op]
            if len(vals) == 1:
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* {fn}(%Value* {vals[0].name})")
            elif len(vals) == 2:
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* {fn}(%Value* {vals[0].name}, "
                               f"%Value* {vals[1].name})")
            elif len(vals) == 3:
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* {fn}(%Value* {vals[0].name}, "
                               f"%Value* {vals[1].name}, %Value* {vals[2].name})")
            else:
                raise CompileError(f"bad primitive arity for '{op}'", node.loc)
            return Val(BOX, res, owned=True)
        raise CompileError(f"primitive '{op}' is not implemented", node.loc)
