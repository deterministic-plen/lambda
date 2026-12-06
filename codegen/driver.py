"""Compiler driver: lifecycle, top-level setup, scope/cleanup state and
the small IR emission primitives shared by all lowering stages."""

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

from .common import FnContext, FunctionInfo, IRBuilder, PRIM_GLOBALS, Storage, Val, emit_release_ir, float_const, is_array_type, is_bool_type
from .pruner import _prune_unused_declarations


class DriverMixin:
    """Compiler driver: lifecycle, top-level setup, scope state and IR helpers."""

    def __init__(self, dynamic: bool = False, use_musttail: bool = True,
                 debug: bool = False,
                 lambda_purity: Optional[Dict[int, bool]] = None,
                 allow_input: bool = False, allow_data: bool = False,
                 exit_code: bool = False) -> None:
        self.dynamic = dynamic
        self.use_musttail = use_musttail
        self.lambda_purity = lambda_purity or {}
        self.allow_input = allow_input
        self.allow_data = allow_data
        self.exit_code = exit_code
        self.variant_tags = {}
        self.current_lam = None
        self.in_loop_body = False
        self.record_schemas = {}
        self.adt_schemas = {}
        self.adt_arenas = {}
        self.adt_widths = {}
        self.adt_words = {}
        self.adt_printers: Dict[str, str] = {}
        self.value_functions: Set[int] = set()

        self.type_defs: List[str] = ["%AdtArena = type { i64, i64, i64, i64*, i64, i64, i64*, i64*, i64, i64, i64, i64, i64, i64, i64 }"]
        self.gpu_defs: List[str] = []
        self.gpu_ids: Dict[str, str] = {}
        self.globals: List[str] = []
        self.functions: List[str] = []
        self.main_text = ""
        self.string_globals: Dict[str, str] = {}
        self.string_defs: List[str] = []
        self.nil_global_declared = False
        self.top_globals: List[str] = []
        self.prim_decls: Set[str] = set()

        self.top_storage: Dict[int, Storage] = {}
        self.top_function_globals: Dict[int, str] = {}
        self.top_value_globals: Dict[int, str] = {}
        self.top_constants: Set[int] = set()
        self.top_defs: List[Def] = []

        self.lam_infos: Dict[int, FunctionInfo] = {}
        self.pending_infos: List[FunctionInfo] = []
        self.next_lam_id = 0

        self.builder: Optional[IRBuilder] = None
        self.ctx: Optional[FnContext] = None
        self.scope_stack: List[Dict[int, Storage]] = []
        self.cleanup_stack: List[List[Tuple[str, bool]]] = []
        self.terminated = False
        self.moved_uids: Set[int] = set()
        self.captured_uids: Set[int] = set()
        self.array_meta: Dict[str, Tuple[str, str]] = {}
        self.atomic_rc = False
        self.moves_allowed: bool = True
        self.inline_lambdas: Dict[int, Lam] = {}
        self.inline_lambda_names: Dict[str, Lam] = {}

        self.string_counter = 0

        # PR-17 arena reclamation state.  ``arena_rc_safe`` records which arena
        # data types may own their reference-counted rows (scalar fields and
        # rc-safe arena fields only); ``owned_return_fns`` records functions
        # that provably return a freshly owned graph; ``owned_arena_uids`` is
        # the set of local bindings of the function currently being generated
        # that are owned and therefore released at scope exit.
        self.arena_rc_safe: Dict[str, bool] = {}
        self._arena_rc_inprogress: Set[str] = set()
        self._owned_expr_memo: Dict[int, Optional[TAdt]] = {}
        self.owned_return_fns: Dict[int, bool] = {}
        self.owned_arena_uids: Dict[int, TAdt] = {}
        self.arena_rc_active = False
        self.arena_rc_disabled = os.environ.get("LAMBDA_NO_ARENA_RC") == "1"
        self.arena_free_fns: Dict[str, str] = {}
        # Constructor functions generated from a `data` declaration, mapped
        # from their binding uid to the template DataCtor.  Calls to them are
        # compiled as constructor expressions so field ownership (move a fresh
        # result, retain a borrow) is handled in one place.
        self.ctor_calls: Dict[int, DataCtor] = {}

    def _uses_parallel_primitives(self, program: Node) -> bool:
        for n in walk(program):
            if (isinstance(n, App) and isinstance(n.func, Var)
                    and n.func.binding is not None):
                b = n.func.binding
                if (b.kind == PRIM
                        and OP_CANON.get(b.name)
                        in ("pmap", "arrayi_pmap", "arrayi_pmap_chunk", "arrayf_pmap")):
                    return True
        return False

    def compile_program(self, program: Node) -> str:
        if not isinstance(program, Block):
            program = Block([], program, program.loc)
        # The parallel suite needs an atomic-RC build even when the program
        # under test does not itself use pmap; CI sets this explicitly.
        self.atomic_rc = bool(os.environ.get("LAMBDA_ATOMIC_RC")) or (
            self._uses_parallel_primitives(program))
        self.variant_tags = {}
        for block in walk(program):
            if not isinstance(block, Block):
                continue
            for d in block.defs:
                if isinstance(d.value, EnumLit):
                    self.variant_tags[d.name] = (
                        d.value.enum_name, d.value.tag)
        self.value_functions = set()
        self.legacy_product_names = set()
        for block in walk(program):
            for decl in getattr(block, "data_decls", ()):
                if getattr(decl, "origin", "data") == "type":
                    self.legacy_product_names.add(decl.name)
        self._mark_function_values(program)
        self.verify_defunctionalization(program)
        self.verify_tag_dispatch(program)
        self.record_schemas = {}
        for node in walk(program):
            if isinstance(node, RecordLit) and isinstance(node.type, TRecord):
                self.record_schemas[node.record_name] = node.type
            if isinstance(node, SumLit) and isinstance(node.type, TRecord):
                self.record_schemas[node.sum_name] = node.type
        for node in walk(program):
            if isinstance(node, DataCtor) and isinstance(node.type, TAdt):
                self.adt_schemas[node.data_name] = node.type
        for name, adt in sorted(self.adt_schemas.items()):
            if adt.layout != "arena":
                continue
            width = max((len(fields) for _, _, fields in adt.variants), default=0)
            g = self.global_name("arena", name)
            self.adt_arenas[name] = g
            self.adt_widths[name] = width
            self.top_globals.append(f"{g} = internal global %AdtArena* null")
            wg = self.global_name("arena_words", name)
            self.adt_words[name] = wg
            self.top_globals.append(f"{wg} = internal global i64* null")
        # Constructor functions from the data declarations: calling one is
        # equivalent to building the DataCtor node directly, but that fact is
        # what lets the arena ownership analysis see the construction.
        for block in walk(program):
            if not isinstance(block, Block):
                continue
            for d in block.defs:
                if (d.binding is None or not isinstance(d.value, Lam)
                        or not isinstance(d.value.body, DataCtor)):
                    continue
                if d.binding.kind != TOP_DEF:
                    continue
                lam = d.value
                template = lam.body
                if (template.data_name not in self.adt_schemas
                        or template.variant != d.name):
                    continue
                params = getattr(lam, "param_bindings", ())
                if len(template.args) != len(params):
                    continue
                if not all(isinstance(a, Var) and a.binding is p
                           for a, p in zip(template.args, params)):
                    continue
                self.ctor_calls[d.binding.uid] = template
        self._prepare_arena_reclamation(program)
        for name, rec in sorted(self.record_schemas.items()):
            field_types = []
            for _, ftype in rec.fields:
                rep = rep_of(ftype)
                if rep not in (I64, F64):
                    raise CompileError(
                        f"product field '{name}' is not unboxed",
                        program.loc)
                field_types.append(self.rep_type(rep))
            self.type_defs.append(
                f"{self.record_llvm_name(name)} = type {{ "
                f"{', '.join(field_types)} }}")
        self.top_defs = list(program.defs)
        self.captured_uids = {
            b.uid
            for n in walk(program)
            if isinstance(n, Lam)
            for b in getattr(n, "captures", [])
        }
        self._setup_top_level(program)
        self._gen_main(program)
        self._drain_functions()

        parts: List[str] = [RUNTIME_IR_DECLS]
        parts.append(
            "\ndeclare %Value* @lambda_box_record_bytes(i8*, i64)"
            "\ndeclare i8* @lambda_record_bytes(%Value*)"
            "\ndeclare %Value* @lambda_cycle(%Value*)"
            "\ndeclare %Value* @lambda_read_file_io(%Value*)"
            "\ndeclare void @lambda_profile_report()"
            "\ndeclare void @lambda_stack_guard()")
        parts.append("\ndeclare void @lambda_gui_show(%Value*)")
        parts.append("\n; ---- LLVM types ----")
        parts.extend(self.type_defs)
        parts.append("\n; ---- primitive globals ----")
        for op in sorted(PRIM_GLOBALS):
            parts.append(f"@lambda_prim_{op} = external global %Value*")
        parts.append("\n; ---- string / nil constants ----")
        parts.extend(self.string_defs)
        if self.gpu_defs:
            parts.append("\n; ---- GPU kernel sources ----")
            parts.extend(self.gpu_defs)
        parts.append("\n; ---- top-level globals ----")
        parts.extend(self.top_globals)
        parts.append("\n; ---- functions ----")
        parts.extend(self.functions)
        parts.append("\n; ---- program entry ----")
        parts.append(self.main_text)
        parts.append("\n!0 = !{}")
        module = "\n".join(parts) + "\n"
        return _prune_unused_declarations(module)

    def _setup_top_level(self, program: Block) -> None:
        for d in self.top_defs:
            b = d.binding
            if b is None:
                continue
            if d.is_function:
                name = f"@gclo_{b.uid}"
                self.top_globals.append(f"{name} = internal global %Value* null")
                self.top_storage[b.uid] = Storage(BOX, name, is_global=True)
                self.top_function_globals[b.uid] = name
            else:
                rep = self.binding_rep(b)
                name = f"@gval_{b.uid}"
                if isinstance(d.value, Lit) and rep in (I64, F64):
                    # Top-level bindings are immutable.  Emitting literal scalars
                    # as LLVM constants lets the optimizer fold loads and, in
                    # particular, strength-reduce division/modulo by a named
                    # constant such as the bigint base.
                    v = d.value.value
                    if rep == I64:
                        text = "1" if v is True else "0" if v is False else str(v)
                        self.top_globals.append(
                            f"{name} = internal constant i64 {text}")
                    else:
                        self.top_globals.append(
                            f"{name} = internal constant double {float_const(float(v))}")
                    self.top_constants.add(b.uid)
                    self.top_storage[b.uid] = Storage(rep, name, is_global=True)
                    self.top_value_globals[b.uid] = name
                    continue
                if rep == I64:
                    self.top_globals.append(f"{name} = internal global i64 0")
                elif rep == F64:
                    self.top_globals.append(f"{name} = internal global double 0.0")
                elif rep.startswith("REC:"):
                    self.top_globals.append(
                        f"{name} = internal global {self.rep_type(rep)} zeroinitializer")
                else:
                    self.top_globals.append(f"{name} = internal global %Value* null")
                self.top_storage[b.uid] = Storage(rep, name, is_global=True)
                self.top_value_globals[b.uid] = name

    @staticmethod
    def record_llvm_name(name: str) -> str:
        # Non-alphanumeric characters are hex-escaped rather than replaced by
        # '_' so that distinct source names (T? vs T_, A-b vs A_b) cannot
        # collide in the IR.  The emitted name is always pure ASCII.
        safe = []
        for c in name:
            if c.isascii() and (c.isalnum()):
                safe.append(c)
            else:
                safe.append("_" + format(ord(c), "x") + "_")
        return "%rec_" + "".join(safe)

    @staticmethod
    def global_name(kind: str, name: str) -> str:
        safe = []
        for c in name:
            if c.isascii() and (c.isalnum()):
                safe.append(c)
            else:
                safe.append("_" + format(ord(c), "x") + "_")
        return "@" + kind + "_" + "".join(safe)

    def rep_type(self, rep: str) -> str:
        if rep == I64:
            return "i64"
        if rep == F64:
            return "double"
        if rep.startswith("REC:"):
            return self.record_llvm_name(rep[4:])
        return "%Value*"

    def _drain_functions(self) -> None:
        idx = 0
        while idx < len(self.pending_infos):
            info = self.pending_infos[idx]
            idx += 1
            if info.generated:
                continue
            self._gen_function_body(info)

    def _gen_function_body(self, info: FunctionInfo) -> None:
        if info.generated or info.generating:
            return
        info.generating = True
        self.builder = IRBuilder()
        self.ctx = FnContext(info.ret_rep, info.ret_type,
                             len(info.captures) + info.arity,
                             info.capture_reps + info.param_reps,
                             is_direct=True)
        self.current_lam = info.lam
        self.scope_stack = []
        self.cleanup_stack = []
        self.terminated = False
        self.inline_lambdas = {}
        self.inline_lambda_names = {}
        self.moved_uids = set()
        self.moves_allowed = True

        ret_ty = self.rep_type(info.ret_rep)
        sig: List[str] = []
        for i, rep in enumerate(info.capture_reps):
            sig.append(f"{self.rep_type(rep)} %cap{i}")
        for i, rep in enumerate(info.param_reps):
            attr = ""
            if i < len(info.param_borrows) and info.param_borrows[i]:
                attr = " nocapture readonly"
            sig.append(f"{self.rep_type(rep)}{attr} %par{i}")
        self.builder.raw(f"define internal {ret_ty} {info.direct_name}({', '.join(sig)}) inlinehint {{")
        self.builder.label("entry")
        previous_scope_marks = getattr(self, "current_arena_scope_marks", None)
        # LAMBDA_NO_ARENA_SCOPE=1 is the "no arena reclamation" baseline used by
        # the scope tests/benchmark: it disables both the LIFO reset and the
        # refcount/destructor path, so a loop without an arena cap can grow.
        scope_disabled = os.environ.get("LAMBDA_NO_ARENA_SCOPE") == "1"
        reset_mode = (not scope_disabled) and self._arena_scope_candidate(info.lam)
        # Per-type row reference counts and generated destructors are enabled in
        # every typed function that has arena data.  Functions that also use the
        # static LIFO reset keep it: the reset runs after the reference-counted
        # drops (see emit_direct_call) and discards free-list entries it makes
        # obsolete, so both mechanisms can coexist on the same arena.
        self.arena_rc_active = (not self.arena_rc_disabled
                                and not scope_disabled and not self.dynamic)
        self.owned_arena_uids = (
            self._compute_owned_arena_bindings(info.lam)
            if self.arena_rc_active else {})
        if reset_mode:
            self.current_arena_scope_marks = self._emit_arena_scope_marks()
        else:
            self.current_arena_scope_marks = None

        # Flattened if-chains that end in a self tail call reuse these slots
        # instead of a fresh recursive frame (only plain word parameters; boxed
        # values keep the ordinary frame for ownership/cleanup).
        loop_slots: List[str] = []
        if all(rep in (I64, F64) for rep in info.param_reps):
            for i, rep in enumerate(info.param_reps):
                loop_slots.append(self.builder.new_alloca(self.rep_type(rep)))
            for i, (slot, rep) in enumerate(zip(loop_slots, info.param_reps)):
                self.emit_inst(f"store {self.rep_type(rep)} %par{i}, {self.rep_type(rep)}* {slot}")
            self.ctx.params = [Val(rep, slot)
                               for rep, slot in zip(info.param_reps, loop_slots)]

        scope: Dict[int, Storage] = {}
        cleanup: List[Tuple[str, bool]] = []
        self.scope_stack.append(scope)
        self.cleanup_stack.append(cleanup)
        for i, b in enumerate(info.captures):
            rep = info.capture_reps[i]
            op = f"%cap{i}"
            scope[b.uid] = Storage(rep, op)
            if rep == BOX:
                cleanup.append((op, False))
        for i, b in enumerate(info.params):
            rep = info.param_reps[i]
            op = f"%par{i}"
            scope[b.uid] = Storage(rep, op)
            if rep == BOX and not b.borrowed:
                cleanup.append((op, False))

        self.array_meta = {}
        for i, ctype in enumerate(info.capture_types):
            if info.capture_reps[i] == BOX and is_array_type(ctype):
                self._cache_array_meta(f"%cap{i}")
        for i, ptype in enumerate(info.param_types):
            if info.param_reps[i] == BOX and is_array_type(ptype):
                self._cache_array_meta(f"%par{i}")

        body = self.compile(info.lam.body, is_tail=True)
        if not self.terminated:
            if body is None:
                raise CompileError("internal: function body produced no value",
                                   info.lam.loc)
            self.emit_return(body, info.ret_type)

        self.current_arena_scope_marks = previous_scope_marks
        info.generating = False
        info.generated = True
        self.builder.raw("}")
        self.functions.append(self.builder.render())

    def binding_rep(self, b: Binding) -> str:
        if self.dynamic:
            return BOX
        return rep_of(b.type)

    def node_rep(self, n: Node) -> str:
        if self.dynamic:
            return BOX
        return rep_of(n.type)

    def emit_inst(self, text: str) -> None:
        assert self.builder is not None
        self.builder.emit(text)

    def new_reg(self, prefix: str = "r") -> str:
        assert self.builder is not None
        return self.builder.new_reg(prefix)

    def new_label(self, prefix: str = "bb") -> str:
        assert self.builder is not None
        return self.builder.new_label(prefix)

    def push_scope(self) -> None:
        self.scope_stack.append({})
        self.cleanup_stack.append([])

    def pop_scope(self) -> None:
        if not self.terminated:
            for entry in reversed(self.cleanup_stack[-1]):
                self._emit_cleanup_entry(entry)
        self.cleanup_stack.pop()
        self.scope_stack.pop()

    def find_storage(self, uid: int) -> Optional[Storage]:
        for scope in reversed(self.scope_stack):
            st = scope.get(uid)
            if st is not None:
                return st
        return self.top_storage.get(uid)

    def emit_cleanup_all(self) -> None:
        for cleanup in self.cleanup_stack:
            for entry in reversed(cleanup):
                self._emit_cleanup_entry(entry)

    def emit_return(self, val: Optional[Val], type_hint) -> None:
        if self.ctx is None:
            raise CompileError("internal: return outside function")
        if val is None:
            return
        if val.borrowed:
            raise CompileError(
                "a borrowed parameter cannot be returned", type_hint.loc
                if hasattr(type_hint, "loc") else None)
        val = self.coerce(val, self.ctx.ret_rep, type_hint)
        self.emit_cleanup_all()
        if self.ctx.ret_rep == I64:
            self.emit_inst(f"ret i64 {val.name}")
        elif self.ctx.ret_rep == F64:
            self.emit_inst(f"ret double {val.name}")
        elif self.ctx.ret_rep.startswith("REC:"):
            self.emit_inst(f"ret {self.rep_type(self.ctx.ret_rep)} {val.name}")
        else:
            self.emit_inst(f"ret %Value* {val.name}")
        self.terminated = True

    def nil_value(self) -> Val:
        if not self.nil_global_declared:
            self.nil_global_declared = True
            self.string_defs.append(
                "@lambda_nil_value = internal global %Value "
                "{ i32 5, i32 -1, i64 0, i8* null }")
        return Val(BOX, "@lambda_nil_value", immortal=True)

    def string_value(self, text: str) -> Val:
        existing = self.string_globals.get(text)
        if existing is not None:
            return Val(BOX, existing, immortal=True)
        data = text.encode("utf-8")
        self.string_counter += 1
        idx = self.string_counter
        bytes_name = f"@lambda_str_bytes_{idx}"
        val_name = f"@lambda_str_{idx}"
        escaped = "".join(f"\\{b:02X}" for b in data) + "\\00"
        self.string_defs.append(
            f"{bytes_name} = private constant [{len(data) + 1} x i8] c\"{escaped}\"")
        self.string_defs.append(
            f"{val_name} = internal global %Value {{ i32 3, i32 -1, i64 {len(data)}, "
            f"i8* getelementptr inbounds ([{len(data) + 1} x i8], "
            f"[{len(data) + 1} x i8]* {bytes_name}, i32 0, i32 0) }}")
        self.string_globals[text] = val_name
        return Val(BOX, val_name, immortal=True)

    def primitive_global(self, b: Binding) -> Val:
        op = OP_CANON.get(b.name)
        if op is None:
            raise CompileError(f"unknown primitive '{b.name}'", b.loc)
        if op == "nil":
            return self.nil_value()
        if op == "pmap":
            raise CompileError(
                "pmap must be applied directly to a provably pure function "
                "and a list", b.loc)
        if op in ("read_line", "read_int", "read_float") and not self.allow_input:
            raise CompileError(
                "terminal input is disabled; recompile with --input", b.loc)
        if op in ("write_bytes", "write_f64s", "write_i64s"):
            if not self.allow_data:
                raise CompileError(
                    "binary output is disabled; recompile with --data", b.loc)
            raise CompileError(
                "stream write primitives must be fully applied; first-class "
                "writers are not supported", b.loc)
        if op.startswith("array"):
            raise CompileError(
                "array primitives must be fully applied; first-class arrays "
                "are not supported yet", b.loc)
        if op in ("pi", "e"):
            value = math.pi if op == "pi" else math.e
            if self.dynamic:
                res = self.new_reg()
                self.emit_inst(f"{res} = call %Value* @lambda_box_float(double {float_const(value)})")
                return Val(BOX, res, owned=True)
            return Val(F64, float_const(value))
        name = PRIM_GLOBALS.get(op)
        if name is None:
            raise CompileError(
                f"primitive '{b.name}' cannot be used as a first-class value "
                f"without a direct application", b.loc)
        self.prim_decls.add(name)
        res = self.new_reg()
        self.emit_inst(f"{res} = load %Value*, %Value** {name}")
        return Val(BOX, res, immortal=True)

    def const_int_value(self, node: Node) -> Optional[int]:
        """Resolve a literal or a top-level Int literal binding."""
        if isinstance(node, Lit) and isinstance(node.value, int):
            return node.value
        if isinstance(node, Var) and node.binding is not None:
            d = node.binding.def_node
            if d is not None and isinstance(d.value, Lit) and isinstance(d.value.value, int):
                return d.value.value
        return None

    def _gen_main(self, program: Block) -> None:
        self.builder = IRBuilder()
        from typecheck import TINT as _TINT
        # `main` returns Int and is not a lowered direct function: flattened
        # chains must not build loop edges from it.  Previously the leftover
        # context from the last generated function was reused here, which both
        # picked that function's return type and made main look like a direct
        # function with boxed parameters.
        self.ctx = FnContext(I64, _TINT)
        self.ctx.is_direct = False
        self.current_lam = None
        self.scope_stack = []
        self.cleanup_stack = []
        self.terminated = False
        self.moved_uids = set()
        self.moves_allowed = True
        # Arena RC ownership is a per-function property.  main's top-level
        # bindings are globals with program lifetime, so nothing there is
        # dropped; nested blocks in main keep the old leak-only behaviour.
        self.arena_rc_active = False
        self.owned_arena_uids = {}
        self.current_arena_scope_marks = None
        self.array_meta = {}
        self.builder.raw("define i32 @main(i32 %argc, i8** %argv) {")
        self.builder.label("entry")
        self.emit_inst("call void @lambda_runtime_init()")
        self.emit_inst("call void @lambda_stack_guard()")
        # Capture process arguments so argc/argv work on every platform.
        argc_ty = self.new_reg()
        self.emit_inst(f"{argc_ty} = sext i32 %argc to i64")
        self.emit_inst(f"call void @lambda_set_args(i64 {argc_ty}, i8** %argv)")
        for name, adt in sorted(self.adt_schemas.items()):
            if adt.layout != "arena" or name not in self.adt_arenas:
                continue
            width = max((len(fields) for _, _, fields in adt.variants), default=0)
            reg = self.new_reg()
            self.emit_inst(f"{reg} = call %AdtArena* @lambda_arena_new(i64 {width})")
            self.emit_inst(f"store %AdtArena* {reg}, %AdtArena** {self.adt_arenas[name]}")
            wp = self.new_reg()
            wslot = self.new_reg()
            self.emit_inst(f"{wslot} = getelementptr %AdtArena, %AdtArena* {reg}, i32 0, i32 3")
            self.emit_inst(f"{wp} = load i64*, i64** {wslot}")
            self._arena_words_store(name, wp)
        if self.allow_data:
            self.emit_inst("call void @lambda_enable_binary_stdout()")

        # Top-level function closures first, so functions can be used as values
        # from anywhere (including top-level value initialisers).
        for d in self.top_defs:
            if not d.is_function or d.binding is None:
                continue
            lam = d.value
            if not isinstance(lam, Lam):
                continue
            if lam.captures:
                raise CompileError(
                    f"top-level function '{d.name}' unexpectedly captures variables",
                    d.loc)
            if d.binding.uid not in self.value_functions:
                continue
            info = self.ensure_function(lam)
            reps = info.capture_reps + info.param_reps + [info.ret_rep]
            if (any(rep.startswith("REC:") for rep in reps)
                    or any(info.param_borrows)):
                continue
            clo = self.emit_make_closure(lam)
            gname = self.top_function_globals[d.binding.uid]
            self.emit_inst(f"store %Value* {clo.name}, %Value** {gname}")

        for d in top_level_order(program):
            if d.binding.uid in self.top_constants:
                continue
            val = self.compile(d.value, is_tail=False)
            if val is None:
                raise CompileError("top-level value did not produce a value", d.loc)
            rep = self.binding_rep(d.binding)
            val = self.coerce(val, rep, d.value.type)
            gname = self.top_value_globals[d.binding.uid]
            if rep == I64:
                self.emit_inst(f"store i64 {val.name}, i64* {gname}")
            elif rep == F64:
                self.emit_inst(f"store double {val.name}, double* {gname}")
            elif rep.startswith("REC:"):
                ty = self.rep_type(rep)
                self.emit_inst(f"store {ty} {val.name}, {ty}* {gname}")
            else:
                val = self.ensure_owned(val)
                self.emit_inst(f"store %Value* {val.name}, %Value** {gname}")
            top_arena_rec = (
                self._arena_rc_type(d.value.type)
                if (rep == I64 and not self.dynamic and d.value.type is not None)
                else None
            )
            if (top_arena_rec is not None
                    and top_arena_rec.name in self.adt_arenas):
                # Top-level arena values (both nullary constructor singletons
                # and constructed globals) live for the full program: mark
                # their root row immortal so retain/release never recycle them.
                areg = self.new_reg()
                self.emit_inst(
                    f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[top_arena_rec.name]}")
                self.emit_inst(
                    f"call void @lambda_arena_make_immortal(%AdtArena* {areg}, i64 {val.name})")

        result = self.compile(program.body, is_tail=False)
        if result is None:
            raise CompileError("program produced no value", program.body.loc)
        rep = self.node_rep(program.body)
        result = self.coerce(result, rep, program.body.type)
        body_type = prune(program.body.type)
        body_is_print = False
        body_head = program.body
        if isinstance(body_head, App) and isinstance(body_head.func, Var):
            hb = body_head.func.binding
            if hb is not None and hb.kind == PRIM:
                body_is_print = OP_CANON.get(hb.name) in ("print", "println")
        is_gui = isinstance(body_type, TAdt) and body_type.name in ("GUI", "Screen")
        if body_is_print:
            if rep == BOX:
                self.release(result)
        elif is_gui:
            result = self.coerce(result, BOX, program.body.type)
            self.emit_inst(
                f"call void @lambda_gui_show(%Value* {result.name})")
            self.release(result)
        elif self.exit_code:
            if rep != I64:
                raise CompileError("--exit-code requires the program result to be Int", program.body.loc)
        elif self.allow_data:
            if rep == BOX:
                self.release(result)
        elif rep == I64:
            if (not self.dynamic and isinstance(body_type, TAdt)
                    and body_type.layout == "arena"):
                printer = self._ensure_adt_printer(body_type)
                if printer is not None:
                    self.emit_inst(f"call void {printer}(i64 {result.name})")
                else:
                    self.emit_inst(f"call void @lambda_print_i64(i64 {result.name})")
            elif not self.dynamic and is_bool_type(program.body.type):
                self.emit_inst(f"call void @lambda_print_bool(i64 {result.name})")
            else:
                self.emit_inst(f"call void @lambda_print_i64(i64 {result.name})")
        elif rep == F64:
            self.emit_inst(f"call void @lambda_print_float(double {result.name})")
        elif rep.startswith("REC:"):
            # Top-level product/sum values have no boxed print representation
            # yet.  Report that as a Lambda diagnostic instead of emitting a
            # call with a struct where %Value* is required (raw clang error).
            raise CompileError(
                f"a top-level {rep[4:]} value cannot be printed; bind it to a "
                f"name and pass it to a function, or project its fields",
                program.body.loc)
        else:
            if self.dynamic and isinstance(body_type, TAdt):
                printer = self._ensure_boxed_adt_printer(body_type)
                if printer is not None:
                    self.emit_inst(f"call void {printer}(%Value* {result.name})")
                    self.release(result)
                else:
                    self.emit_inst(f"call void @lambda_print_ln(%Value* {result.name})")
                    self.release(result)
            else:
                self.emit_inst(f"call void @lambda_print_ln(%Value* {result.name})")
                self.release(result)

        # Release program-lifetime globals.
        for d in self.top_defs:
            if d.binding is None:
                continue
            uid = d.binding.uid
            if d.is_function:
                if uid not in self.value_functions:
                    continue
                gname = self.top_function_globals.get(uid)
                if gname:
                    tmp = self.new_reg()
                    self.emit_inst(f"{tmp} = load %Value*, %Value** {gname}")
                    emit_release_ir(self.builder, tmp, self.atomic_rc)
            else:
                gname = self.top_value_globals.get(uid)
                if gname and self.binding_rep(d.binding) == BOX:
                    tmp = self.new_reg()
                    self.emit_inst(f"{tmp} = load %Value*, %Value** {gname}")
                    emit_release_ir(self.builder, tmp, self.atomic_rc)

        for name, g in sorted(self.adt_arenas.items()):
            reg = self.new_reg()
            self.emit_inst(f"{reg} = load %AdtArena*, %AdtArena** {g}")
            self.emit_inst(f"call void @lambda_arena_free(%AdtArena* {reg})")
        self.emit_inst("call void @lambda_profile_report()")
        self.emit_inst("call void @lambda_flush()")
        self.emit_inst("call void @lambda_stats()")
        if self.exit_code:
            status = self.new_reg()
            self.emit_inst(f"{status} = trunc i64 {result.name} to i32")
            self.emit_inst(f"ret i32 {status}")
        else:
            self.emit_inst("ret i32 0")
        self.builder.raw("}")
        self.main_text = self.builder.render()
