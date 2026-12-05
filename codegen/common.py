"""Shared IR data model and helpers for the LLVM backend.

``IRBuilder``/``Val``/``Storage``/``FunctionInfo``/``FnContext`` and the
primitive-name/ABI tables live here so every lowering stage can import
them without depending on the driver."""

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



def _scalar_array_kind(t) -> Optional[str]:
    """Return 'i'/'f'/'b' when *t* can use a specialized flat array."""
    if t is None:
        return None
    t = prune(t)
    if isinstance(t, TCon):
        if t.name == "Int":
            return "i"
        if t.name == "Float":
            return "f"
        if t.name == "Bool":
            return "b"
    return None

PRIM_GLOBALS = {    "add": "@lambda_prim_add",
    "sub": "@lambda_prim_sub",
    "mul": "@lambda_prim_mul",
    "div": "@lambda_prim_div",
    "mod": "@lambda_prim_mod",
    "eq": "@lambda_prim_eq",
    "lt": "@lambda_prim_lt",
    "le": "@lambda_prim_le",
    "gt": "@lambda_prim_gt",
    "ge": "@lambda_prim_ge",
    "cons": "@lambda_prim_cons",
    "head": "@lambda_prim_head",
    "tail": "@lambda_prim_tail",
    "empty": "@lambda_prim_empty",
    "not": "@lambda_prim_not", "and": "@lambda_prim_and", "or": "@lambda_prim_or",
    "str_to_int": "@lambda_prim_str_to_int",
    "int_to_str": "@lambda_prim_int_to_str",
    "str_to_list": "@lambda_prim_str_to_list",
    "str_len": "@lambda_prim_str_len",
    "str_append": "@lambda_prim_str_append",
    "str_to_arrayb": "@lambda_prim_str_to_arrayb",
    "arrayb_to_str": "@lambda_prim_arrayb_to_str",
    "argv": "@lambda_prim_argv",
    "read_file": "@lambda_prim_read_file",
    "print": "@lambda_prim_print",
    "println": "@lambda_prim_println",
    "fix": "@lambda_prim_fix",
    "int_to_float": "@lambda_prim_int_to_float",
    "float_to_int": "@lambda_prim_float_to_int",
    "str_to_float": "@lambda_prim_str_to_float",
    "float_to_str": "@lambda_prim_float_to_str",
    "sqrt": "@lambda_prim_sqrt", "sin": "@lambda_prim_sin",
    "cos": "@lambda_prim_cos", "tan": "@lambda_prim_tan",
    "asin": "@lambda_prim_asin", "acos": "@lambda_prim_acos",
    "atan": "@lambda_prim_atan", "atan2": "@lambda_prim_atan2",
    "exp": "@lambda_prim_exp", "ln": "@lambda_prim_ln",
    "log10": "@lambda_prim_log10", "log2": "@lambda_prim_log2",
    "floor": "@lambda_prim_floor", "ceil": "@lambda_prim_ceil",
    "round": "@lambda_prim_round", "trunc": "@lambda_prim_trunc",
    "pow": "@lambda_prim_pow", "abs": "@lambda_prim_abs",
    "sum": "@lambda_prim_sum", "product": "@lambda_prim_product",
    "bit_and": "@lambda_prim_bit_and", "bit_or": "@lambda_prim_bit_or",
    "bit_xor": "@lambda_prim_bit_xor", "bit_not": "@lambda_prim_bit_not",
    "shl": "@lambda_prim_shl", "shr": "@lambda_prim_shr",
    "popcount": "@lambda_prim_popcount",
    "range": "@lambda_prim_range", "map": "@lambda_prim_map",
    "pmap": "@lambda_prim_pmap",
    "immortalize": "@lambda_prim_immortalize",
    "read_line": "@lambda_prim_read_line",
    "read_int": "@lambda_prim_read_int",
    "read_float": "@lambda_prim_read_float",
}

OP_FN = {
    "add": "@lambda_op_add", "sub": "@lambda_op_sub", "mul": "@lambda_op_mul",
    "div": "@lambda_op_div", "mod": "@lambda_op_mod", "eq": "@lambda_op_eq",
    "lt": "@lambda_op_lt", "le": "@lambda_op_le", "gt": "@lambda_op_gt",
    "ge": "@lambda_op_ge", "cons": "@lambda_op_cons", "head": "@lambda_op_head",
    "tail": "@lambda_op_tail", "empty": "@lambda_op_empty", "not": "@lambda_op_not", "and": "@lambda_op_and", "or": "@lambda_op_or",
    "str_to_int": "@lambda_op_str_to_int", "int_to_str": "@lambda_op_int_to_str",
    "str_to_list": "@lambda_op_str_to_list", "str_len": "@lambda_op_str_len",
    "argc": "@lambda_op_argc", "argv": "@lambda_op_argv",
    "str_to_arrayb": "@lambda_op_str_to_arrayb",
    "arrayb_to_str": "@lambda_op_arrayb_to_str",
    "str_append": "@lambda_op_str_append", "read_file": "@lambda_op_read_file",
    "str_byte_at": "@lambda_op_str_byte_at", "str_utf8_at": "@lambda_op_str_utf8_at",
    "str_codepoint_at": "@lambda_op_str_codepoint_at",
    "str_byte_length": "@lambda_op_str_byte_length",
    "str_codepoint_length": "@lambda_op_str_codepoint_length",
    "str_valid_utf8": "@lambda_op_str_valid_utf8",
    "str_to_utf16le": "@lambda_op_str_to_utf16le",
    "utf16le_to_str": "@lambda_op_utf16le_to_str",
    "str_to_utf16le_bytes": "@lambda_op_str_to_utf16le_bytes",
    "utf16le_bytes_to_str": "@lambda_op_utf16le_bytes_to_str",
    "read_file_bytes": "@lambda_op_read_file_bytes",
    "read_file_io": "@lambda_read_file_io",
    "argc": "@lambda_op_argc_prim",
    "write_file": "@lambda_op_write_file",
    "print": "@lambda_op_print", "println": "@lambda_op_println",
    "fix": "@lambda_fix",
    "int_to_float": "@lambda_op_int_to_float",
    "float_to_int": "@lambda_op_float_to_int",
    "str_to_float": "@lambda_op_str_to_float",
    "float_to_str": "@lambda_op_float_to_str",
    "sqrt": "@lambda_op_sqrt", "sin": "@lambda_op_sin",
    "cos": "@lambda_op_cos", "tan": "@lambda_op_tan",
    "asin": "@lambda_op_asin", "acos": "@lambda_op_acos",
    "atan": "@lambda_op_atan", "atan2": "@lambda_op_atan2",
    "exp": "@lambda_op_exp", "ln": "@lambda_op_ln",
    "log10": "@lambda_op_log10", "log2": "@lambda_op_log2",
    "floor": "@lambda_op_floor", "ceil": "@lambda_op_ceil",
    "round": "@lambda_op_round", "trunc": "@lambda_op_trunc",
    "pow": "@lambda_op_pow", "abs": "@lambda_op_abs",
    "sum": "@lambda_op_sum", "product": "@lambda_op_product",
    "bit_and": "@lambda_op_bit_and", "bit_or": "@lambda_op_bit_or",
    "bit_xor": "@lambda_op_bit_xor", "bit_not": "@lambda_op_bit_not",
    "shl": "@lambda_op_shl", "shr": "@lambda_op_shr",
    "popcount": "@lambda_op_popcount",
    "range": "@lambda_op_range", "map": "@lambda_op_map",
    "pmap": "@lambda_op_pmap",
    "immortalize": "@lambda_op_immortalize",
    "arrayf": "@lambda_op_arrayf_new", "arrayi": "@lambda_op_arrayi_new",
    "arrayb": "@lambda_op_arrayb_new",
    "arrayf_of": "@lambda_op_arrayf_of", "arrayi_of": "@lambda_op_arrayi_of",
    "arrayb_of": "@lambda_op_arrayb_of",
    "arrayf_get": "@lambda_op_arrayf_get", "arrayf_set": "@lambda_op_arrayf_set",
    "arrayf_length": "@lambda_op_arrayf_length", "arrayf_clone": "@lambda_op_arrayf_clone",
    "arrayi_get": "@lambda_op_arrayi_get", "arrayi_set": "@lambda_op_arrayi_set",
    "arrayi_length": "@lambda_op_arrayi_length", "arrayi_clone": "@lambda_op_arrayi_clone",
    "arrayb_get": "@lambda_op_arrayb_get", "arrayb_set": "@lambda_op_arrayb_set",
    "arrayb_length": "@lambda_op_arrayb_length", "arrayb_clone": "@lambda_op_arrayb_clone",
    "arrayf_get_ro": "@lambda_op_arrayf_get", "arrayi_get_ro": "@lambda_op_arrayi_get",
    "arrayb_get_ro": "@lambda_op_arrayb_get",
    "array_of": "@lambda_arrayg_of",
    "array_new": "@lambda_op_arrayg_new",
    "array_get": "@lambda_op_arrayg_get",
    "array_set": "@lambda_op_arrayg_set",
    "array_length": "@lambda_op_arrayg_length",
    "array_clone": "@lambda_op_arrayg_clone",
    "arrayf_sum": "@lambda_op_arrayf_sum",
    "arrayi_sum": "@lambda_op_arrayi_sum",
    "arrayf_get_unchecked": "@lambda_op_arrayf_get_unchecked",
    "arrayf_pmap_into": "@lambda_op_arrayf_pmap_into",
    "world_new": "@lambda_op_world_new",
    "world_get": "@lambda_op_world_get",
    "world_set": "@lambda_op_world_set",
    "world_length": "@lambda_op_world_length",
    "world_clone": "@lambda_op_world_clone",
    "arrayi_pmap": "@lambda_op_arrayi_pmap", "arrayf_pmap": "@lambda_op_arrayf_pmap",
    "arrayi_pmap_chunk": "@lambda_op_arrayi_pmap_chunk",
    "read_line": "@lambda_op_read_line",
    "read_int": "@lambda_op_read_int",
    "read_float": "@lambda_op_read_float",
}

CMP_OP = {"eq": "eq", "lt": "slt", "le": "sle", "gt": "sgt", "ge": "sge"}

class IRBuilder:
    __slots__ = ("lines", "reg", "label_count", "allocas", "current_label")

    def __init__(self) -> None:
        self.lines: List[str] = []
        self.reg = 0
        self.label_count = 0
        self.allocas: List[str] = []
        self.current_label: Optional[str] = None

    def new_reg(self, prefix: str = "r") -> str:
        name = f"%{prefix}{self.reg}"
        self.reg += 1
        return name

    def new_label(self, prefix: str = "bb") -> str:
        name = f"{prefix}{self.label_count}"
        self.label_count += 1
        return name

    def emit(self, text: str) -> None:
        self.lines.append("  " + text)

    def raw(self, text: str) -> None:
        self.lines.append(text)

    def label(self, name: str) -> None:
        self.current_label = name
        self.lines.append(f"{name}:")

    def new_alloca(self, ty: str) -> str:
        name = self.new_reg("a")
        self.allocas.append(f"  {name} = alloca {ty}")
        return name

    def render(self) -> str:
        lines = list(self.lines)
        if self.allocas:
            idx = 0
            for i, line in enumerate(lines):
                if line.strip() == "entry:":
                    idx = i + 1
                    break
            lines[idx:idx] = self.allocas
        return "\n".join(lines)

def emit_retain_ir(b: IRBuilder, value: str, atomic: bool = False) -> None:
    """Inline the common reference-count increment.

    Compiler-generated boxed values are never null (``nil`` is a real immortal
    value), so the fast path needs only a load/select/store.  Parallel programs
    use the runtime's atomic functions instead.  ``LAMBDA_EXPLICIT_RC`` turns
    every increment/decrement into an explicit runtime dup/drop call for the
    RC-verification subset."""
    if atomic or os.environ.get("LAMBDA_EXPLICIT_RC"):
        b.emit(f"call void @lambda_retain(%Value* {value})")
        return
    rcp = b.new_reg()
    b.emit(f"{rcp} = getelementptr %Value, %Value* {value}, i32 0, i32 1")
    rc = b.new_reg()
    b.emit(f"{rc} = load i32, i32* {rcp}")
    pos = b.new_reg()
    b.emit(f"{pos} = icmp sgt i32 {rc}, 0")
    inc = b.new_reg()
    b.emit(f"{inc} = add i32 {rc}, 1")
    new = b.new_reg()
    b.emit(f"{new} = select i1 {pos}, i32 {inc}, i32 {rc}")
    b.emit(f"store i32 {new}, i32* {rcp}")

def emit_release_ir(b: IRBuilder, value: str, atomic: bool = False) -> None:
    """Inline the reference-count decrement; call the runtime only when the
    last reference goes away.  Parallel programs use the atomic runtime.
    ``LAMBDA_EXPLICIT_RC`` emits the explicit drop call."""
    if atomic or os.environ.get("LAMBDA_EXPLICIT_RC"):
        b.emit(f"call void @lambda_release(%Value* {value})")
        return
    free = b.new_label("rc_free")
    done = b.new_label("rc_done")
    rcp = b.new_reg()
    b.emit(f"{rcp} = getelementptr %Value, %Value* {value}, i32 0, i32 1")
    rc = b.new_reg()
    b.emit(f"{rc} = load i32, i32* {rcp}")
    pos = b.new_reg()
    b.emit(f"{pos} = icmp sgt i32 {rc}, 0")
    dec = b.new_reg()
    b.emit(f"{dec} = sub i32 {rc}, 1")
    new = b.new_reg()
    b.emit(f"{new} = select i1 {pos}, i32 {dec}, i32 {rc}")
    b.emit(f"store i32 {new}, i32* {rcp}")
    last = b.new_reg()
    b.emit(f"{last} = icmp eq i32 {new}, 0")
    drop = b.new_reg()
    b.emit(f"{drop} = and i1 {pos}, {last}")
    b.emit(f"br i1 {drop}, label %{free}, label %{done}")
    b.label(free)
    b.emit(f"call void @lambda_release_zero(%Value* {value})")
    b.emit(f"br label %{done}")
    b.label(done)

class Val:
    __slots__ = ("rep", "name", "owned", "immortal", "borrowed")
    def __init__(self, rep: str, name: str, owned: bool = False,
                 immortal: bool = False, borrowed: bool = False) -> None:
        self.rep = rep
        self.name = name
        self.owned = owned
        self.immortal = immortal
        self.borrowed = borrowed

    def __repr__(self) -> str:  # pragma: no cover
        return f"Val({self.rep},{self.name},owned={self.owned})"

class Storage:
    __slots__ = ("rep", "name", "is_global")

    def __init__(self, rep: str, name: str, is_global: bool = False) -> None:
        self.rep = rep
        self.name = name
        self.is_global = is_global

class ArenaCleanup:
    """Scope-exit release of an owned arena ``data`` value.

    ``cleanup_stack`` entries are normally ``(ssa_name, immortal)`` pairs for
    boxed values; arena values are tracked with this class instead so the
    cleanup emitter knows to call the generated destructor for the right arena
    and data type (PR-17 reference-counted arena reclaim).
    """

    __slots__ = ("reg", "rec")

    def __init__(self, reg: str, rec: TAdt) -> None:
        self.reg = reg
        self.rec = rec

class FunctionInfo:
    __slots__ = (
        "lam", "id", "captures", "capture_reps", "capture_types",
        "params", "param_reps", "param_types", "ret_rep", "ret_type",
        "arity", "direct_name", "wrapper_names", "env_type_names",
        "raw_name", "raw_loop_name", "env_dtors", "generated", "generating", "param_borrows",
    )

    def __init__(self) -> None:
        self.lam: Optional[Lam] = None
        self.id = 0
        self.captures: List[Binding] = []
        self.capture_reps: List[str] = []
        self.capture_types: List[object] = []
        self.params: List[Binding] = []
        self.param_reps: List[str] = []
        self.param_types: List[object] = []
        self.ret_rep = BOX
        self.ret_type = None
        self.arity = 0
        self.param_borrows = []
        self.direct_name = ""
        self.raw_name = ""
        self.raw_loop_name = ""
        self.wrapper_names: List[str] = []
        self.env_type_names: List[str] = []
        self.env_dtors: List[str] = []
        self.generated = False
        self.generating = False

class FnContext:
    __slots__ = ("ret_rep", "ret_type", "nparams", "param_reps",
                 "is_direct", "params")

    def __init__(self, ret_rep: str, ret_type, nparams: int = 0,
                 param_reps: Optional[List[str]] = None,
                 is_direct: bool = False, params=None) -> None:
        self.ret_rep = ret_rep
        self.ret_type = ret_type
        self.nparams = nparams
        self.param_reps = list(param_reps or [])
        # ``is_direct`` marks a lowered direct function (not a closure body);
        # ``params`` holds its loaded parameter values so a flattened dispatch
        # can turn self tail calls into loop edges.
        self.is_direct = is_direct
        self.params = list(params or [])

def is_bool_type(t) -> bool:
    if t is None:
        return False
    t = prune(t)
    return isinstance(t, TCon) and t.name == "Bool"

def is_array_type(t) -> bool:
    if t is None:
        return False
    t = prune(t)
    return isinstance(t, TCon) and t.name in ("ArrayI", "ArrayF", "ArrayB")

def float_const(x: float) -> str:
    """A decimal LLVM double literal that round-trips to *x*."""

    text = repr(float(x))
    if text in ("inf", "-inf", "nan"):
        raise CompileError("float literal must be finite")
    lower = text.lower()
    if "e" in lower:
        if "." not in text:
            idx = lower.index("e")
            text = text[:idx] + ".0" + text[idx:]
    elif "." not in text:
        text += ".0"
    return text
