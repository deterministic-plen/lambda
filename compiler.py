"""LLVM IR backend.

Design summary
--------------
* **Type-directed representation.**  Values whose static type is ``Int`` or
  ``Bool`` are unboxed ``i64`` values.  Everything else is a reference-counted
  ``%Value*``.  Arithmetic therefore never allocates in typed code.
* **Direct calls.**  A reference to a known function with the right number of
  arguments compiles to a direct call of its native entry point (all arguments
  unboxed).  Curried/partial applications go through a boxed closure wrapper.
* **Flat closures.**  A lambda's free variables are passed explicitly: at a
  direct call as extra leading parameters, and at closure creation as fields of
  a small environment struct.  There is no linked environment chain, so a loop
  body that only uses integers allocates nothing.
* **Ownership.**  Boxed function parameters, captures and local definitions are
  owned by the callee and released at every exit.  Every boxed expression
  yields a fresh owned reference.  Tail calls release the caller's locals and
  transfer argument ownership.
* **Tail calls.**  A direct call in tail position with a matching return
  representation is emitted as ``musttail``, so numeric loops run in constant
  stack space.
* **Dynamic fallback.**  If inference fails, every value is boxed and every
  call goes through the same boxed ABI.  This is what makes Z/Y-style
  fixed-point combinators work.
"""

from __future__ import annotations

import math
import os
import re
from typing import Dict, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, Def, EnumLit, If, Lam, Lit, Match, Node, PARAM, PRIM,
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

_DECL_RE = re.compile(r"^\s*declare\b.*?@([A-Za-z_][A-Za-z0-9_.]*)")
_EXTERNAL_GLOBAL_RE = re.compile(
    r"^\s*@([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*external\s+(?:global|constant)\b")
_SYMBOL_RE = re.compile(r"@([A-Za-z_][A-Za-z0-9_.]*)")


def _prune_unused_declarations(module: str) -> str:
    """Drop runtime declarations/globals the generated module never uses."""
    lines = module.splitlines(keepends=True)
    decl_indexes = set()
    decl_symbols = {}
    for idx, line in enumerate(lines):
        m = _DECL_RE.match(line) or _EXTERNAL_GLOBAL_RE.match(line)
        if m:
            decl_indexes.add(idx)
            decl_symbols[idx] = m.group(1)
    used = set()
    for idx, line in enumerate(lines):
        if idx in decl_indexes:
            continue
        used.update(_SYMBOL_RE.findall(line))
    # Type definitions are also emitted unconditionally; keep only types that
    # occur outside a type-definition line.
    type_re = re.compile(r"^\s*(%[A-Za-z_][A-Za-z0-9_]*)\s*=\s*type\b")
    type_indexes = {}
    for idx, line in enumerate(lines):
        m = type_re.match(line)
        if m:
            type_indexes[idx] = m.group(1).lstrip("%")
    type_used = set()
    type_deps: Dict[str, Set[str]] = {}
    for idx, line in enumerate(lines):
        if idx in decl_indexes:
            continue
        refs = set(re.findall(r"%([A-Za-z_][A-Za-z0-9_]*)", line))
        if idx in type_indexes:
            type_deps[type_indexes[idx]] = refs - {type_indexes[idx]}
            continue
        type_used.update(refs)
    # A type referenced only from another type definition is still required.
    pending = list(type_used)
    while pending:
        name = pending.pop()
        for dep in type_deps.get(name, ()):
            if dep not in type_used:
                type_used.add(dep)
                pending.append(dep)
    out = []
    for idx, line in enumerate(lines):
        if idx in decl_indexes and decl_symbols[idx] not in used:
            continue
        if idx in type_indexes and type_indexes[idx] not in type_used:
            continue
        out.append(line)
    # Drop unreferenced generated definitions too.  Wrappers, environment
    # destructors and temporary closures can be emitted before the compiler
    # knows they are unused; without this, even an immediately-applied lambda
    # leaves wrapper/env-dtor definitions in the module text.
    text = _prune_unused_definitions("".join(out))

    # Collapse the empty slots left by filtered declarations/global lines.
    compact = []
    blank = False
    for line in text.splitlines():
        if not line.strip():
            if blank:
                continue
            blank = True
        else:
            blank = False
        compact.append(line)
    return "\n".join(compact).strip() + "\n"


def _prune_unused_definitions(module: str) -> str:
    """Reachability-based removal of generated LLVM function/global definitions."""
    lines = module.splitlines(keepends=True)
    definitions = []  # (start, end inclusive, symbol)
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^\s*define\b.*?@([A-Za-z_][A-Za-z0-9_.]*)", line)
        if m:
            start = i
            i += 1
            while i < len(lines) and lines[i].strip() != "}":
                i += 1
            end = i
            definitions.append((start, end, m.group(1)))
            i += 1
            continue
        m = re.match(r"^\s*@([A-Za-z_][A-Za-z0-9_.]*)\s*=", line)
        if m and "external" not in line:
            definitions.append((i, i, m.group(1)))
        i += 1
    if not definitions:
        return module
    defined = {sym: (start, end) for start, end, sym in definitions}
    # Roots: main, compiler/linker anchor globals, plus every symbol mentioned
    # outside a definition.  `@llvm.used` and `@llvm.global_ctors` must never
    # be deleted merely because no generated function names them.
    root_symbols = {"main", "llvm.used", "llvm.global_ctors"}
    intervals = sorted((start, end) for start, end, _ in definitions)
    cursor = 0
    for idx, line in enumerate(lines):
        while cursor < len(intervals) and intervals[cursor][1] < idx:
            cursor += 1
        covered = (cursor < len(intervals)
                   and intervals[cursor][0] <= idx <= intervals[cursor][1])
        if covered:
            continue
        root_symbols.update(_SYMBOL_RE.findall(line))
    kept = set()
    work = [s for s in root_symbols if s in defined]
    while work:
        sym = work.pop()
        if sym in kept:
            continue
        kept.add(sym)
        start, end = defined[sym]
        body = "".join(lines[start:end + 1])
        for ref in _SYMBOL_RE.findall(body):
            if ref in defined and ref not in kept:
                work.append(ref)
    removed = bytearray(len(lines))
    for start, end, sym in definitions:
        if sym not in kept:
            removed[start:end + 1] = b"\x01" * (end - start + 1)
    return "".join(line for idx, line in enumerate(lines) if not removed[idx])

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


class Compiler:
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

    # ------------------------------------------------------------------
    # top-level setup
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # function metadata / wrappers
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # function bodies
    # ------------------------------------------------------------------
    def _drain_functions(self) -> None:
        idx = 0
        while idx < len(self.pending_infos):
            info = self.pending_infos[idx]
            idx += 1
            if info.generated:
                continue
            self._gen_function_body(info)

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

    def _type_mentions_arena_data(self, t) -> bool:
        t = prune(t)
        if isinstance(t, TAdt):
            return t.layout == "arena"
        if isinstance(t, TFun):
            return True
        if isinstance(t, TList):
            return self._type_mentions_arena_data(t.elem)
        if isinstance(t, TArrayG):
            return self._type_mentions_arena_data(t.elem)
        return False

    def _direct_children(self, node: Node) -> List[Node]:
        out: List[Node] = []
        slots = set()
        for cls in type(node).__mro__:
            slots.update(getattr(cls, "__slots__", ()))
        for slot in slots:
            if slot in ("loc", "binding", "type", "scheme", "def_node", "lam"):
                continue
            value = getattr(node, slot, None)
            if isinstance(value, Node):
                out.append(value)
            elif isinstance(value, (list, tuple)):
                out.extend(v for v in value if isinstance(v, Node))
        return out

    def _tail_expressions(self, node: Node) -> List[Node]:
        if isinstance(node, Lam):
            return []
        if isinstance(node, Block):
            return self._tail_expressions(node.body)
        if isinstance(node, If):
            return (self._tail_expressions(node.then)
                    + self._tail_expressions(node.else_))
        if isinstance(node, Match):
            out: List[Node] = []
            for _pat, arm in node.arms:
                out.extend(self._tail_expressions(arm))
            return out
        if isinstance(node, Borrow):
            return self._tail_expressions(node.value)
        return [node]

    def _contains_local_var(self, node: Node, uids: set) -> bool:
        for n in walk(node):
            if isinstance(n, Var) and n.binding is not None and n.binding.uid in uids:
                return True
        return False

    def _arena_scope_candidate(self, lam: Lam) -> bool:
        def dbg(msg):
            if os.environ.get("LAMBDA_DEBUG_SCOPE"):
                print("scope:", msg)
        if self.dynamic or os.environ.get("LAMBDA_NO_ARENA_SCOPE") == "1":
            dbg("disabled")
            return False
        body = lam.body
        candidates = []
        seen_blocks = set()

        def collect_blocks(node: Node) -> None:
            if isinstance(node, Lam):
                return
            if isinstance(node, Block):
                if id(node) in seen_blocks:
                    return
                seen_blocks.add(id(node))
                for d in node.defs:
                    if (d.binding is not None and d.value.type is not None
                            and isinstance(prune(d.value.type), TAdt)
                            and prune(d.value.type).layout == "arena"):
                        candidates.append(d.binding.uid)
                    collect_blocks(d.value)
                collect_blocks(node.body)
                return
            for child in self._direct_children(node):
                collect_blocks(child)

        collect_blocks(body)
        if not candidates:
            dbg("no candidate defs")
            return False
        dbg(f"candidates {candidates}")
        candidate_uids = set(candidates)
        parent: Dict[int, Node] = {}
        nested_lam: Dict[int, bool] = {}
        stack = [(body, None, False)]
        while stack:
            cur, par, inside = stack.pop()
            if isinstance(cur, Lam):
                inside = True
            parent[id(cur)] = par
            nested_lam[id(cur)] = inside
            for child in self._direct_children(cur):
                stack.append((child, cur, inside))
        tail_ids = {id(t) for t in self._tail_expressions(body)}
        for n in walk(body):
            if not (isinstance(n, Var) and n.binding is not None
                    and n.binding.uid in candidate_uids):
                continue
            if nested_lam.get(id(n)):
                dbg("captured in lambda")
                return False
            par = parent.get(id(n))
            if not isinstance(par, App) or n not in par.args:
                dbg("unsafe use")
                return False
            b = par.func.binding if isinstance(par.func, Var) else None
            if b is None or not b.is_function or b.def_node is None:
                dbg("callee not direct function")
                return False
            callee = b.def_node.value
            if not isinstance(callee, Lam):
                dbg("callee not lambda")
                return False
            if not self.lambda_purity.get(id(callee), False):
                dbg("callee not pure")
                return False
            pos = par.args.index(n)
            if pos >= len(getattr(callee, "params", ())):
                dbg("callee arity/borrow")
                return False
            # Data parameters are often scalar I64 values, for which borrow
            # inference leaves param_borrows false.  Purity plus a non-data
            # return type is the property the reset needs: the callee cannot
            # retain or return the argument through a visible result.
            if self._type_mentions_arena_data(callee.body.type):
                dbg("callee returns data/function")
                return False
            if id(par) in tail_ids:
                dbg("used in tail call")
                return False
        # No arena data may be passed to a tail call: the reset happens before
        # that call and would free it while the callee can still observe it.
        for tail in self._tail_expressions(body):
            if isinstance(tail, App):
                for arg in tail.args:
                    if (arg.type is not None
                            and self._type_mentions_arena_data(arg.type)):
                        dbg("tail argument contains arena data")
                        return False
        read_only = {
            "add", "sub", "mul", "div", "mod", "neg", "eq", "lt", "le", "gt",
            "ge", "not", "and", "or", "arrayi-get", "arrayf-get", "arrayb-get",
            "arrayi-get-ro", "arrayf-get-ro", "arrayb-get-ro", "arrayi-length",
            "arrayf-length", "arrayb-length", "head", "tail", "empty?", "int->str",
            "str->int", "str->list", "str-len", "str-byte-at", "str-codepoint-at",
            "str-byte-length", "str-codepoint-length", "float->int", "int->float",
        }
        for app in (n for n in walk(body) if isinstance(n, App)):
            if not any(a.type is not None and self._type_mentions_arena_data(a.type)
                       for a in app.args):
                continue
            ab = app.func.binding if isinstance(app.func, Var) else None
            if ab is None:
                dbg("data passed through unknown call")
                return False
            if ab.kind == PRIM:
                if ab.name not in read_only:
                    dbg(f"data passed to primitive {ab.name}")
                    return False
            elif not (ab.is_function and ab.def_node is not None and ab.def_node.value
                      is not None and isinstance(ab.def_node.value, Lam)
                      and self.lambda_purity.get(id(ab.def_node.value), False)):
                dbg(f"data passed to non-pure call {ab.name}")
                return False
            elif self._type_mentions_arena_data(ab.def_node.value.body.type):
                dbg(f"data passed to data-returning call {ab.name}")
                return False
        dbg("candidate OK")
        return True

    # ------------------------------------------------------------------
    # PR-17: reference-counted arena ownership
    # ------------------------------------------------------------------
    def _canon_adt(self, t) -> Optional[TAdt]:
        """Return the schema ``TAdt`` behind a (possibly instantiated) type."""
        t = prune(t)
        if not isinstance(t, TAdt):
            return None
        return t._schema if t._schema is not None else t

    def _arena_rc_type(self, t) -> Optional[TAdt]:
        """The schema when *t* is an arena data type safe to reference count.

        A type qualifies when every variant field is a scalar (Int/Bool/Float)
        or another qualifying arena data type.  Types holding lists, functions,
        strings, generic arguments or boxed values keep the old leak-only
        behaviour: no generated destructor can free their rows safely because
        the other field kinds are not reference counted here.
        """
        rec = self._canon_adt(t)
        if rec is None or rec.layout != "arena":
            return None
        if not self._arena_rc_safe(rec):
            return None
        return rec

    def _arena_rc_safe(self, rec: TAdt) -> bool:
        # Optimistic cycle assumption: a recursive reference that is still
        # being checked is assumed safe; its own variant loop decides.
        if rec.name in self.arena_rc_safe:
            return self.arena_rc_safe[rec.name]
        if rec.name in self._arena_rc_inprogress:
            return True
        self._arena_rc_inprogress.add(rec.name)
        ok = True
        for _variant, _tag, fields in rec.variants:
            for _fname, ftype in fields:
                ft = prune(ftype)
                if isinstance(ft, TCon) and ft.name in ("Int", "Bool", "Float"):
                    continue
                child = self._canon_adt(ft)
                if (child is None or child.layout != "arena"
                        or not self._arena_rc_safe(child)):
                    ok = False
                    break
            if not ok:
                break
        self._arena_rc_inprogress.discard(rec.name)
        self.arena_rc_safe[rec.name] = ok
        return ok

    def _direct_lam(self, node: Node) -> Optional[Lam]:
        if isinstance(node, Var) and node.binding is not None:
            b = node.binding
            if b.is_function and b.lam is not None:
                return b.lam
        return None

    def _ctor_app_rec(self, node: Node) -> Optional[TAdt]:
        """If *node* calls a data-constructor function, its arena result type."""
        if not isinstance(node, App):
            return None
        head, args = self.flatten_app(node)
        if not (isinstance(head, Var) and head.binding is not None):
            return None
        template = self.ctor_calls.get(head.binding.uid)
        if template is None or len(args) != len(template.args):
            return None
        return self._arena_rc_type(template.type)

    def _nullary_ctor_rec(self, node: Node) -> Optional[TAdt]:
        """If *node* is a nullary constructor value (`Leaf`), its arena type."""
        if not (isinstance(node, Var) and node.binding is not None):
            return None
        b = node.binding
        if b.kind != TOP_DEF or b.def_node is None:
            return None
        value = b.def_node.value
        if isinstance(value, DataCtor) and not value.args:
            return self._arena_rc_type(value.type)
        return None

    @staticmethod
    def _lam_arity(lam: Lam) -> int:
        return len(getattr(lam, "param_bindings", None) or getattr(lam, "params", ()))

    def _is_owned_arena_expr(self, node: Optional[Node]) -> Optional[TAdt]:
        """Does *node* definitely evaluate to a freshly owned data graph?

        Only constructors and calls to functions with an owned-return summary
        (plus if/block/match compositions of them) qualify.  A variable or a
        field extraction is a borrow of someone else's reference and never
        qualifies.  The caller drops these values at scope exit.
        """
        if node is None:
            return None
        rec = self._arena_rc_type(node.type) if node.type is not None else None
        if rec is None:
            return None
        cached = self._owned_expr_memo.get(id(node), None)
        if cached is not None:
            return cached
        result: Optional[TAdt] = None
        if isinstance(node, DataCtor):
            if node.data_name == rec.name:
                result = rec
        elif isinstance(node, Var):
            # A nullary constructor is an immortal singleton; taking/dropping
            # a reference to it is a no-op, so it can be treated as owned.
            if self._nullary_ctor_rec(node) is not None:
                result = rec
        elif isinstance(node, If):
            then_rec = self._is_owned_arena_expr(node.then)
            else_rec = self._is_owned_arena_expr(node.else_)
            if (then_rec is not None and else_rec is not None
                    and then_rec.name == rec.name and else_rec.name == rec.name):
                result = rec
        elif isinstance(node, Block):
            result = self._is_owned_arena_expr(node.body)
        elif isinstance(node, Match):
            arm_recs = [self._is_owned_arena_expr(arm) for _pat, arm in node.arms]
            if arm_recs and all(r is not None and r.name == rec.name
                                for r in arm_recs):
                result = rec
        elif isinstance(node, App):
            # Literal constructor calls are compiled as DataCtor expressions
            # by compile_app, so they own their fields like any other ctor.
            if self._ctor_app_rec(node) is not None:
                result = rec
                self._owned_expr_memo[id(node)] = result
                return result
            head, args = self.flatten_app(node)
            lam = self._direct_lam(head)
            if (lam is not None and len(args) == self._lam_arity(lam)
                    and self.owned_return_fns.get(id(lam), False)):
                result = rec
        self._owned_expr_memo[id(node)] = result
        return result

    def _tail_owned_expr(self, node: Node) -> bool:
        """Does tail expression *node* definitely produce a fresh owned graph?"""
        if isinstance(node, Block):
            return self._tail_owned_expr(node.body)
        if isinstance(node, If):
            return (self._tail_owned_expr(node.then)
                    and self._tail_owned_expr(node.else_))
        if isinstance(node, DataCtor):
            return self._arena_rc_type(node.type) is not None
        if isinstance(node, Var):
            return self._nullary_ctor_rec(node) is not None
        if isinstance(node, Match):
            return all(self._tail_owned_expr(arm)
                       for _pat, arm in node.arms)
        if isinstance(node, App):
            if self._ctor_app_rec(node) is not None:
                return True
            head, args = self.flatten_app(node)
            lam = self._direct_lam(head)
            if lam is None or len(args) != self._lam_arity(lam):
                return False
            if not self.owned_return_fns.get(id(lam), False):
                return False
            # The callee summary only claims ownership when the callee's own
            # result type is the same rc-safe arena type.
            return self._arena_rc_type(lam.body.type) is not None
        return False

    def _compute_owned_return_fns(self, program: Node) -> None:
        """Greatest-fixpoint summary: every returning path yields a fresh graph.

        Starting from "all functions returning an rc-safe arena type are
        owned" and falsifying those with a borrowed return path gives the
        strongest sound summary: recursion through a tail call (for example an
        accumulator loop that wraps its accumulator in a fresh constructor)
        stays owned, while returning a parameter, a field, or the result of a
        non-owning function is rejected.
        """
        lams = [n for n in walk(program) if isinstance(n, Lam)]
        self.owned_return_fns = {id(lam): False for lam in lams}
        candidates = [lam for lam in lams
                      if self._arena_rc_type(lam.body.type) is not None]
        for lam in candidates:
            self.owned_return_fns[id(lam)] = True
        changed = True
        while changed:
            changed = False
            for lam in candidates:
                if not self.owned_return_fns[id(lam)]:
                    continue
                if not self._tail_owned_expr(lam.body):
                    self.owned_return_fns[id(lam)] = False
                    changed = True

    def _flat_call_root(self, node: Node, parent: Dict[int, Node]) -> Node:
        """The outermost application of the flat call whose argument is *node*."""
        par = parent.get(id(node))
        if not (isinstance(par, App) and any(node is a for a in par.args)):
            return node
        cur: Node = par
        nxt = parent.get(id(cur))
        while isinstance(nxt, App) and nxt.func is cur:
            cur = nxt
            nxt = parent.get(id(cur))
        return cur

    def _arena_owned_binding_safe(self, lam: Lam, uid: int) -> bool:
        """Can the local binding *uid* be dropped at the end of its scope?

        The value is owned (its definition is a fresh graph), so every use is
        a borrow of that reference.  Borrows are only safe while the owner is
        alive: passing the value to a provably pure function that cannot return
        arena data, or storing it into a constructor field (which retains it),
        is fine; returning it, matching it, capturing it in a lambda, passing
        it to unknown/impure/array-mutating calls or into a tail call (locals
        are released before the tail call) is not.
        """
        body = lam.body
        parent: Dict[int, Node] = {}
        inside_lam: Dict[int, bool] = {}
        stack: List[Tuple[Node, Optional[Node], bool]] = [(body, None, False)]
        while stack:
            cur, par, inside = stack.pop()
            if isinstance(cur, Lam):
                inside = True
            parent[id(cur)] = par
            inside_lam[id(cur)] = inside
            for child in self._direct_children(cur):
                stack.append((child, cur, inside))
        tail_ids = {id(t) for t in self._tail_expressions(body)}
        for n in walk(body):
            if not (isinstance(n, Var) and n.binding is not None
                    and n.binding.uid == uid):
                continue
            if inside_lam.get(id(n), True):
                return False
            par = parent.get(id(n))
            if isinstance(par, DataCtor) and any(n is a for a in par.args):
                # Constructors own their fields; compile_data_ctor retains a
                # borrowed field so the new graph holds its own reference.
                continue
            if isinstance(par, App) and any(n is a for a in par.args):
                root = self._flat_call_root(n, parent)
                if (isinstance(root, App) and id(root) not in tail_ids
                        and self._ctor_app_rec(root) is not None):
                    # A constructor call is compiled as a DataCtor expression;
                    # the store retains a borrowed field (see above).
                    continue
            if not (isinstance(par, App) and any(n is a for a in par.args)):
                return False
            root = self._flat_call_root(n, parent)
            if not isinstance(root, App) or id(root) in tail_ids:
                return False
            head, args = self.flatten_app(root)
            if not any(n is a for a in args):
                return False
            callee = self._direct_lam(head)
            if callee is None or len(args) != self._lam_arity(callee):
                return False
            if not self.lambda_purity.get(id(callee), False):
                return False
            # A pure function that returns arena data or a function can hand
            # the borrow to its caller; only scalar/enum results are safe.
            if self._type_mentions_arena_data(callee.body.type):
                return False
        return True

    def _compute_owned_arena_bindings(self, lam: Lam) -> Dict[int, TAdt]:
        """Local bindings of *lam* that are freshly owned and safely droppable."""
        candidates: Dict[int, TAdt] = {}

        def visit(node: Node) -> None:
            if isinstance(node, Lam):
                return
            if isinstance(node, Block):
                for d in node.defs:
                    if d.binding is None or d.is_function:
                        continue
                    rec = self._arena_rc_type(d.value.type)
                    if rec is not None and self._is_owned_arena_expr(d.value) is not None:
                        candidates[d.binding.uid] = rec
                    visit(d.value)
                visit(node.body)
                return
            for child in self._direct_children(node):
                visit(child)

        visit(lam.body)
        owned: Dict[int, TAdt] = {}
        for uid, rec in candidates.items():
            if self._arena_owned_binding_safe(lam, uid):
                owned[uid] = rec
        return owned

    def _prepare_arena_reclamation(self, program: Node) -> None:
        self.arena_rc_safe = {}
        self._arena_rc_inprogress = set()
        self._owned_expr_memo = {}
        for rec in self.adt_schemas.values():
            if rec.layout == "arena":
                self._arena_rc_safe(rec)
        self._compute_owned_return_fns(program)

    def _emit_cleanup_entry(self, entry) -> None:
        if isinstance(entry, ArenaCleanup):
            areg = self.new_reg()
            self.emit_inst(
                f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[entry.rec.name]}")
            fn = self._ensure_arena_free_fn(entry.rec)
            step = self.new_reg()
            self.emit_inst(
                f"{step} = bitcast void (%AdtArena*, i64)* {fn} to i8*")
            self.emit_inst(
                f"call void @lambda_arena_drop(%AdtArena* {areg}, i8* {step}, i64 {entry.reg})")
            return
        name, immortal = entry
        if not immortal:
            emit_release_ir(self.builder, name, self.atomic_rc)

    def _ensure_arena_free_fn(self, rec: TAdt) -> str:
        """Emit (once) the recursive destructor for an rc-safe arena type.

        ``free_T(arena, id)`` drops one reference; when that was the last one it
        reads the row, queues each arena-data field for teardown (so the C stack
        does not grow with the data depth) and reclaims the row.
        """
        rec = rec._schema if rec._schema is not None else rec
        cached = self.arena_free_fns.get(rec.name)
        if cached is not None:
            return cached
        fn = "@lambda_adt_free_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        # Register before generating the body so recursive (and mutually
        # recursive) types reference the same function name.
        self.arena_free_fns[rec.name] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(%AdtArena* %arena, i64 %id) inlinehint {{")
        b.label("entry")
        dec = b.new_reg("rc")
        b.emit(f"{dec} = call i64 @lambda_arena_dec(%AdtArena* %arena, i64 %id)")
        last = b.new_reg("last")
        b.emit(f"{last} = icmp ne i64 {dec}, 0")
        free_bb = b.new_label("arena_free_node")
        done_bb = b.new_label("arena_free_done")
        b.emit(f"br i1 {last}, label %{free_bb}, label %{done_bb}")
        b.label(free_bb)
        tag = b.new_reg("tag")
        b.emit(f"{tag} = call i64 @lambda_arena_tag(%AdtArena* %arena, i64 %id)")
        default_bb = b.new_label("arena_free_bad")
        reclaim_bb = b.new_label("arena_free_reclaim")
        cases: List[Tuple[int, str]] = []
        arms: List[Tuple[str, List[Tuple[int, str, str]]]] = []
        for _variant, variant_tag, fields in rec.variants:
            arena_fields: List[Tuple[int, str, str]] = []
            for j, (_fname, ftype) in enumerate(fields):
                child = self._canon_adt(ftype)
                if child is not None and child.layout == "arena":
                    arena_fields.append(
                        (j, self._ensure_arena_free_fn(child),
                         self.adt_arenas[child.name]))
            if arena_fields:
                arm_bb = b.new_label("arena_free_arm")
                cases.append((variant_tag, arm_bb))
                arms.append((arm_bb, arena_fields))
            else:
                cases.append((variant_tag, reclaim_bb))
        case_text = " ".join(
            f"i64 {tagv}, label %{bb}" for tagv, bb in cases)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {case_text} ]")
        for arm_bb, arena_fields in arms:
            b.label(arm_bb)
            for j, child_fn, child_arena_g in arena_fields:
                child = b.new_reg("child")
                b.emit(f"{child} = call i64 @lambda_arena_get(%AdtArena* %arena, i64 %id, i64 {j})")
                step = b.new_reg("step")
                b.emit(f"{step} = bitcast void (%AdtArena*, i64)* {child_fn} to i8*")
                # A field of another data type lives in that type's arena; the
                # worklist must be given the child's arena, not the parent's.
                child_arena = b.new_reg("carena")
                b.emit(f"{child_arena} = load %AdtArena*, %AdtArena** {child_arena_g}")
                b.emit(f"call void @lambda_arena_enqueue_drop(%AdtArena* {child_arena}, i8* {step}, i64 {child})")
            b.emit(f"br label %{reclaim_bb}")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.label(reclaim_bb)
        b.emit(f"call void @lambda_arena_reclaim(%AdtArena* %arena, i64 %id)")
        b.emit("ret void")
        b.label(done_bb)
        b.emit("ret void")
        b.raw("}")
        self.functions.append(b.render())
        return fn

    def _arena_words_load(self, data_name: str, dest: str) -> None:
        if self.atomic_rc:
            self.emit_inst(
                f"{dest} = load atomic i64*, i64** {self.adt_words[data_name]} seq_cst, align 8")
        else:
            self.emit_inst(f"{dest} = load i64*, i64** {self.adt_words[data_name]}")

    def _arena_words_store(self, data_name: str, value: str) -> None:
        if self.atomic_rc:
            self.emit_inst(
                f"store atomic i64* {value}, i64** {self.adt_words[data_name]} seq_cst, align 8")
        else:
            self.emit_inst(f"store i64* {value}, i64** {self.adt_words[data_name]}")

    def _emit_arena_scope_marks(self) -> Optional[dict]:
        marks = {}
        for name in sorted(self.adt_arenas):
            areg = self.new_reg()
            self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[name]}")
            rows = self.new_reg()
            self.emit_inst(f"{rows} = call i64 @lambda_arena_mark(%AdtArena* {areg})")
            edges = self.new_reg()
            self.emit_inst(f"{edges} = call i64 @lambda_arena_mark_edges(%AdtArena* {areg})")
            marks[name] = (areg, rows, edges)
        return marks

    def _emit_arena_scope_reset(self) -> None:
        marks = getattr(self, "current_arena_scope_marks", None)
        if not marks:
            return
        for _name, (areg, rows, edges) in marks.items():
            self.emit_inst(
                f"call void @lambda_arena_reset(%AdtArena* {areg}, i64 {rows}, i64 {edges})")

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

    # ------------------------------------------------------------------
    # representation helpers
    # ------------------------------------------------------------------
    def binding_rep(self, b: Binding) -> str:
        if self.dynamic:
            return BOX
        return rep_of(b.type)

    def node_rep(self, n: Node) -> str:
        if self.dynamic:
            return BOX
        return rep_of(n.type)

    def coerce(self, val: Val, target: str, type_hint) -> Val:
        if val.rep == target:
            return val
        if target == BOX:
            return self.box(val, type_hint)
        if target == F64:
            return self.unbox_float(val)
        if target == I64:
            if val.rep == F64:
                raise CompileError(
                    "cannot implicitly convert Float to Int; use float->int",
                    getattr(type_hint, "loc", None))
            return self.unbox(val, type_hint)
        if target.startswith("REC:"):
            if val.rep == BOX:
                return self._unbox_record(val, target)
            raise CompileError(
                "cannot implicitly convert to a product type",
                getattr(type_hint, "loc", None))
        raise CompileError(f"cannot coerce {val.rep} to {target}")

    def _rec_size(self, rep: str, type_hint) -> int:
        t = getattr(type_hint, "type", None)
        if isinstance(t, TSum):
            return (1 + t.max_words) * 8
        rec = self.record_schemas.get(rep[4:])
        if isinstance(rec, TSum):
            return (1 + rec.max_words) * 8
        if isinstance(rec, TRecord):
            return len(rec.fields) * 8
        # Data-backed arena/boxed values already use I64/BOX, not REC.
        return 8

    def box(self, val: Val, type_hint) -> Val:
        if val.rep.startswith("REC:"):
            # Copy the inline struct into an ArrayB value so it can live in a
            # list or generic array.  All fields are scalar words, so bytes are
            # a complete value copy and the normal ArrayB RC/free path applies.
            ty = self.rep_type(val.rep)
            slot = self.builder.new_alloca(ty)
            self.emit_inst(f"store {ty} {val.name}, {ty}* {slot}")
            raw = self.new_reg()
            self.emit_inst(f"{raw} = bitcast {ty}* {slot} to i8*")
            size = self._rec_size(val.rep, type_hint)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_box_record_bytes(i8* {raw}, "
                f"i64 {size})")
            return Val(BOX, res, owned=True)
        if val.rep == BOX:
            return val
        if val.rep == F64:
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_box_float(double {val.name})")
            return Val(BOX, res, owned=True)
        fn = "@lambda_box_bool" if (not self.dynamic and is_bool_type(type_hint)) else "@lambda_box_int"
        res = self.new_reg()
        self.emit_inst(f"{res} = call %Value* {fn}(i64 {val.name})")
        return Val(BOX, res, owned=True)

    def _unbox_record(self, val: Val, target: str) -> Val:
        ty = self.rep_type(target)
        raw = self.new_reg()
        self.emit_inst(f"{raw} = call i8* @lambda_record_bytes(%Value* {val.name})")
        ptr = self.new_reg()
        self.emit_inst(f"{ptr} = bitcast i8* {raw} to {ty}*")
        res = self.new_reg()
        self.emit_inst(f"{res} = load {ty}, {ty}* {ptr}")
        if val.owned:
            # The boxed bytes were only needed for the load; the value is now
            # an inline copy.  Release the box so array/list elements do not
            # leak when they are matched or projected.
            self.release(val)
        return Val(target, res)

    def unbox(self, val: Val, type_hint) -> Val:
        if val.rep == I64:
            return val
        if val.rep.startswith("REC:"):
            raise CompileError(
                "product values have no implicit scalar conversion",
                getattr(type_hint, "loc", None))
        if val.rep == F64:
            raise CompileError(
                "cannot implicitly convert Float to Int; use float->int",
                getattr(type_hint, "loc", None))
        fn = "@lambda_get_bool" if (not self.dynamic and is_bool_type(type_hint)) else "@lambda_get_int"
        res = self.new_reg()
        self.emit_inst(f"{res} = call i64 {fn}(%Value* {val.name})")
        self.release(val)
        return Val(I64, res)

    def unbox_float(self, val: Val) -> Val:
        if val.rep == F64:
            return val
        if val.rep != BOX:
            raise CompileError("cannot implicitly convert Int to Float; use int->float")
        res = self.new_reg()
        self.emit_inst(f"{res} = call double @lambda_get_float(%Value* {val.name})")
        self.release(val)
        return Val(F64, res)

    def retain(self, val: Val) -> Val:
        if val.rep == BOX and not val.immortal:
            emit_retain_ir(self.builder, val.name, self.atomic_rc)
            val.owned = True
        return val

    def ensure_owned(self, val: Val) -> Val:
        if val.rep == BOX and val.borrowed:
            raise CompileError(
                "a borrowed inspection cannot be consumed, stored, or returned")
        if val.rep == BOX and not val.owned and not val.immortal:
            return self.retain(val)
        return val

    def release(self, val: Optional[Val]) -> None:
        if val is None:
            return
        if val.rep == BOX and val.owned and not val.immortal:
            emit_release_ir(self.builder, val.name, self.atomic_rc)
            val.owned = False

    def emit_inst(self, text: str) -> None:
        assert self.builder is not None
        self.builder.emit(text)

    def new_reg(self, prefix: str = "r") -> str:
        assert self.builder is not None
        return self.builder.new_reg(prefix)

    def new_label(self, prefix: str = "bb") -> str:
        assert self.builder is not None
        return self.builder.new_label(prefix)

    # ------------------------------------------------------------------
    # scope / cleanup
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # constants
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # expressions
    # ------------------------------------------------------------------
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

    def _emit_inline_arena_alloc(self, areg: str, data_name: str,
                                 tag: int, raws: List[str]) -> str:
        """Inline the common-case arena allocation fast path.

        The bump is inlined only when the arena has room in its current
        capacity, no row cap is configured, and the free list is empty.  Cap
        enforcement, growth and free-list reuse stay in the runtime slow path.
        The fresh row's reference count starts at one, matching the runtime
        allocator; every generated destructor expects that invariant.
        """
        cap_slot = self.new_reg()
        self.emit_inst(f"{cap_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 0")
        cap = self.new_reg()
        self.emit_inst(f"{cap} = load i64, i64* {cap_slot}")
        count_slot = self.new_reg()
        self.emit_inst(f"{count_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 1")
        count = self.new_reg()
        self.emit_inst(f"{count} = load i64, i64* {count_slot}")
        limit = self.new_reg()
        self.emit_inst(f"{limit} = load i64, i64* @lambda_arena_row_limit")
        free_slot = self.new_reg()
        self.emit_inst(f"{free_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 8")
        free_head = self.new_reg()
        self.emit_inst(f"{free_head} = load i64, i64* {free_slot}")
        has_room = self.new_reg()
        self.emit_inst(f"{has_room} = icmp slt i64 {count}, {cap}")
        no_cap = self.new_reg()
        self.emit_inst(f"{no_cap} = icmp eq i64 {limit}, 0")
        under_limit = self.new_reg()
        self.emit_inst(f"{under_limit} = icmp slt i64 {count}, {limit}")
        cap_ok = self.new_reg()
        self.emit_inst(f"{cap_ok} = or i1 {no_cap}, {under_limit}")
        room = self.new_reg()
        self.emit_inst(f"{room} = and i1 {has_room}, {cap_ok}")
        free_empty = self.new_reg()
        self.emit_inst(f"{free_empty} = icmp slt i64 {free_head}, 0")
        fast_ok = self.new_reg()
        self.emit_inst(f"{fast_ok} = and i1 {room}, {free_empty}")
        fast_bb = self.new_label("arena_fast")
        slow_bb = self.new_label("arena_slow")
        merge_bb = self.new_label("arena_alloc")
        self.emit_inst(f"br i1 {fast_ok}, label %{fast_bb}, label %{slow_bb}")
        self.builder.label(fast_bb)
        fast_id = count
        next_count = self.new_reg()
        self.emit_inst(f"{next_count} = add i64 {fast_id}, 1")
        self.emit_inst(f"store i64 {next_count}, i64* {count_slot}")
        rcs_slot = self.new_reg()
        self.emit_inst(f"{rcs_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 7")
        rcs = self.new_reg()
        self.emit_inst(f"{rcs} = load i64*, i64** {rcs_slot}")
        rc_slot = self.new_reg()
        self.emit_inst(f"{rc_slot} = getelementptr i64, i64* {rcs}, i64 {fast_id}")
        self.emit_inst(f"store i64 1, i64* {rc_slot}")
        fast_wslot = self.new_reg()
        self.emit_inst(f"{fast_wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
        fast_words = self.new_reg()
        self.emit_inst(f"{fast_words} = load i64*, i64** {fast_wslot}")
        self.emit_inst(f"br label %{merge_bb}")
        self.builder.label(slow_bb)
        slow_id = self.new_reg()
        self.emit_inst(
            f"{slow_id} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {tag})")
        slow_wslot = self.new_reg()
        self.emit_inst(f"{slow_wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
        slow_words = self.new_reg()
        self.emit_inst(f"{slow_words} = load i64*, i64** {slow_wslot}")
        self._arena_words_store(data_name, slow_words)
        self.emit_inst(f"br label %{merge_bb}")
        self.builder.label(merge_bb)
        self.terminated = False
        idreg = self.new_reg()
        self.emit_inst(
            f"{idreg} = phi i64 [ {fast_id}, %{fast_bb} ], [ {slow_id}, %{slow_bb} ]")
        words = self.new_reg()
        self.emit_inst(
            f"{words} = phi i64* [ {fast_words}, %{fast_bb} ], [ {slow_words}, %{slow_bb} ]")
        width = self.adt_widths.get(data_name, 0) + 1
        off = self.new_reg()
        self.emit_inst(f"{off} = mul i64 {idreg}, {width}")
        row = self.new_reg()
        self.emit_inst(f"{row} = getelementptr i64, i64* {words}, i64 {off}")
        self.emit_inst(f"store i64 {tag}, i64* {row}")
        for j, raw in enumerate(raws):
            slot = self.new_reg()
            self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
            self.emit_inst(f"store i64 {raw}, i64* {slot}")
        return idreg

    def compile_data_ctor(self, node: DataCtor) -> Val:
        adt = self.adt_schemas.get(node.data_name)
        if not self.dynamic and adt is not None and adt.layout == "arena":
            arena = self.adt_arenas.get(node.data_name)
            if arena is None:
                raise CompileError(f"no arena for data {node.data_name}", node.loc)
            info = adt.variant(node.variant)
            if info is None:
                raise CompileError(f"unknown data variant '{node.variant}'", node.loc)
            _, fields = info
            areg = self.new_reg()
            self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
            raws = []
            for arg, (_, ftype) in zip(node.args, fields):
                v = self.compile(arg, is_tail=False)
                if v is None:
                    raise CompileError("data field produced no value", arg.loc)
                if (isinstance(ftype, TList)
                        and isinstance(ftype.elem, TAdt)
                        and ftype.elem.layout == "arena"):
                    v = self.ensure_owned(v)
                    raw = self.new_reg()
                    self.emit_inst(
                        f"{raw} = call i64 @lambda_arena_attach_list(%AdtArena* {areg}, %Value* {v.name})")
                    raws.append(raw)
                    continue
                frep = rep_of(ftype)
                v = self.coerce(v, frep, ftype)
                if frep == I64:
                    field_rec = (None if self.arena_rc_disabled
                                 else self._arena_rc_type(ftype))
                    if (field_rec is not None
                            and self._is_owned_arena_expr(arg) is None):
                        # A borrowed field: the constructor takes its own
                        # reference.  A fresh ctor/call result is moved instead
                        # and needs no retain.  Different arena data types have
                        # different arenas (and row ids), so retain in the
                        # child's arena, not the constructor's.
                        if field_rec.name == node.data_name:
                            retain_arena = areg
                        else:
                            retain_arena = self.new_reg()
                            self.emit_inst(
                                f"{retain_arena} = load %AdtArena*, %AdtArena** {self.adt_arenas[field_rec.name]}")
                        self.emit_inst(
                            f"call void @lambda_arena_retain(%AdtArena* {retain_arena}, i64 {v.name})")
                    raws.append(v.name)
                elif frep == F64:
                    raw = self.new_reg()
                    self.emit_inst(f"{raw} = bitcast double {v.name} to i64")
                    raws.append(raw)
                else:
                    raise CompileError(
                        "arena ADT field is not scalar/ADT", arg.loc)
            nfields = len(raws)
            if self.atomic_rc:
                # Shared arenas: allocate and fill under the per-arena lock so
                # a concurrent grow cannot move the row between the two steps.
                if 0 < nfields <= 4:
                    fn = f"@lambda_arena_alloc{nfields}"
                    args = ", ".join(["%AdtArena* " + areg, "i64 " + str(node.tag)]
                                      + ["i64 " + r for r in raws])
                    idreg = self.new_reg()
                    self.emit_inst(f"{idreg} = call i64 {fn}({args})")
                else:
                    idreg = self.new_reg()
                    self.emit_inst(
                        f"{idreg} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {node.tag})")
                    for j, raw in enumerate(raws):
                        self.emit_inst(
                            f"call void @lambda_arena_set(%AdtArena* {areg}, i64 {idreg}, i64 {j}, i64 {raw})")
                wslot = self.new_reg()
                self.emit_inst(f"{wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
                words = self.new_reg()
                self.emit_inst(f"{words} = load i64*, i64** {wslot}")
                self._arena_words_store(node.data_name, words)
                return Val(I64, idreg)
            if nfields <= 4 and os.environ.get("LAMBDA_NO_INLINE_ARENA") != "1":
                idreg = self._emit_inline_arena_alloc(
                    areg, node.data_name, node.tag, raws)
                return Val(I64, idreg)
            if 0 < nfields <= 4:
                fn = f"@lambda_arena_alloc{nfields}"
                args = ", ".join(["%AdtArena* " + areg, "i64 " + str(node.tag)]
                                  + ["i64 " + r for r in raws])
                idreg = self.new_reg()
                self.emit_inst(f"{idreg} = call i64 {fn}({args})")
                wslot = self.new_reg()
                self.emit_inst(f"{wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
                words = self.new_reg()
                self.emit_inst(f"{words} = load i64*, i64** {wslot}")
                self._arena_words_store(node.data_name, words)
                return Val(I64, idreg)
            idreg = self.new_reg()
            self.emit_inst(f"{idreg} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {node.tag})")
            words_ptr = self.new_reg()
            wp_slot = self.new_reg()
            self.emit_inst(f"{wp_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
            self.emit_inst(f"{words_ptr} = load i64*, i64** {wp_slot}")
            off = self.new_reg()
            self.emit_inst(f"{off} = mul i64 {idreg}, {self.adt_widths.get(node.data_name, 0) + 1}")
            row = self.new_reg()
            self.emit_inst(f"{row} = getelementptr i64, i64* {words_ptr}, i64 {off}")
            self._arena_words_store(node.data_name, words_ptr)
            for j, raw in enumerate(raws):
                slot = self.new_reg()
                self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                self.emit_inst(f"store i64 {raw}, i64* {slot}")
            return Val(I64, idreg)
        vals = []
        for a in node.args:
            v = self.compile(a, is_tail=False)
            if v is None:
                raise CompileError("data field produced no value", a.loc)
            v = self.coerce(v, BOX, a.type)
            v = self.ensure_owned(v)
            vals.append(v)
        lst = self.nil_value()
        for v in reversed(vals):
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_cons(%Value* {v.name}, %Value* {lst.name})")
            lst = Val(BOX, res, owned=True)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = call %Value* @lambda_box_int(i64 {node.tag})")
        res = self.new_reg()
        self.emit_inst(f"{res} = call %Value* @lambda_cons(%Value* {tag}, %Value* {lst.name})")
        return Val(BOX, res, owned=True)

    def compile_sum(self, node: SumLit) -> Val:
        schema = self.record_schemas.get(node.sum_name)
        if not isinstance(schema, TSum):
            raise CompileError(f"unknown sum type '{node.sum_name}'", node.loc)
        info = schema.variant(node.variant)
        if info is None:
            raise CompileError(f"unknown variant '{node.variant}'", node.loc)
        _, fields = info
        if len(fields) != len(node.args):
            raise CompileError(
                f"'{node.variant}' expects {len(fields)} payload fields",
                node.loc)
        rep = "REC:" + node.sum_name
        ty = self.rep_type(rep)
        all_float = schema.word_rep == F64
        cur = "undef"
        tag_reg = self.new_reg()
        self.emit_inst(f"{tag_reg} = insertvalue {ty} {cur}, i64 {node.tag}, 0")
        cur = tag_reg
        for i in range(schema.max_words):
            if all_float:
                word = "0.0"
                if i < len(fields):
                    arg = node.args[i]
                    ftype = fields[i][1]
                    fval = self.compile(arg, is_tail=False)
                    if fval is None:
                        raise CompileError("sum payload produced no value", arg.loc)
                    fval = self.coerce(fval, F64, ftype)
                    word = fval.name
                nxt = self.new_reg()
                self.emit_inst(
                    f"{nxt} = insertvalue {ty} {cur}, double {word}, {i + 1}")
            else:
                word = "0"
                if i < len(fields):
                    arg = node.args[i]
                    ftype = fields[i][1]
                    fval = self.compile(arg, is_tail=False)
                    if fval is None:
                        raise CompileError("sum payload produced no value", arg.loc)
                    fval = self.coerce(fval, rep_of(ftype), ftype)
                    if rep_of(ftype) == F64:
                        word_reg = self.new_reg()
                        self.emit_inst(
                            f"{word_reg} = bitcast double {fval.name} to i64")
                        word = word_reg
                    else:
                        word = fval.name
                nxt = self.new_reg()
                self.emit_inst(
                    f"{nxt} = insertvalue {ty} {cur}, i64 {word}, {i + 1}")
            cur = nxt
        return Val(rep, cur)

    def compile_record(self, node: RecordLit) -> Val:
        rec = self.record_schemas.get(node.record_name)
        if rec is None:
            raise CompileError(
                f"unknown product type '{node.record_name}'", node.loc)
        rep = "REC:" + node.record_name
        ty = self.rep_type(rep)
        cur = "undef"
        for idx, (arg, (_, ftype)) in enumerate(zip(node.args, rec.fields)):
            fval = self.compile(arg, is_tail=False)
            if fval is None:
                raise CompileError("record field produced no value", arg.loc)
            frep = rep_of(ftype)
            fval = self.coerce(fval, frep, ftype)
            nxt = self.new_reg()
            self.emit_inst(
                f"{nxt} = insertvalue {ty} {cur}, "
                f"{self.rep_type(frep)} {fval.name}, {idx}")
            cur = nxt
        return Val(rep, cur)

    def compile_record_field(self, node: RecordField) -> Val:
        value = self.compile(node.value, is_tail=False)
        if value is None:
            raise CompileError("record field base produced no value", node.loc)
        rep = "REC:" + node.record_name
        value = self.coerce(value, rep, node.value.type)
        rec = self.record_schemas.get(node.record_name)
        if rec is None:
            raise CompileError(
                f"unknown product type '{node.record_name}'", node.loc)
        idx = None
        ftype = None
        for i, (fname, ft) in enumerate(rec.fields):
            if fname == node.field_name:
                idx, ftype = i, ft
                break
        if idx is None:
            raise CompileError(
                f"'{node.record_name}' has no field '{node.field_name}'",
                node.loc)
        res = self.new_reg()
        self.emit_inst(
            f"{res} = extractvalue {self.rep_type(rep)} {value.name}, {idx}")
        return Val(rep_of(ftype), res)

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

    def raw_wrapper(self, info: FunctionInfo) -> str:
        if info.raw_name:
            return info.raw_name
        if any(rep.startswith("REC:") for rep in info.capture_reps):
            raise CompileError("product captures are not supported by raw pmap")
        info.raw_name = f"@rawpm_{info.id}"
        ty, fields, cap_idx, _ = self._env_layout(info, 1)
        b = IRBuilder()
        b.raw(f"define internal double {info.raw_name}(i8* %env_raw, i64 %i) {{")
        b.label("entry")
        env = b.new_reg("env")
        b.emit(f"{env} = bitcast i8* %env_raw to {ty}*")
        args = []
        for idx, cap, rep in zip(cap_idx, info.captures, info.capture_reps):
            field = self._load_env_field(b, ty, env, idx, self.rep_type(rep))
            if rep == BOX:
                b.emit(f"call void @lambda_retain(%Value* {field})")
                args.append(f"%Value* {field}")
            elif rep == I64:
                args.append(f"i64 {field}")
            elif rep == F64:
                args.append(f"double {field}")
            else:
                raise CompileError("raw pmap capture layout unsupported")
        args.append("i64 %i")
        res = b.new_reg("pmres")
        b.emit(f"{res} = call double {info.direct_name}({', '.join(args)})")
        b.emit(f"ret double {res}")
        b.raw("}")
        self.functions.append(b.render())
        return info.raw_name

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

    def compile_pmap_raw(self, lam: Lam, n: Val) -> Val:
        info = self.ensure_function(lam)
        if info.param_reps != [I64] or info.ret_rep != F64 or any(info.param_borrows):
            raise CompileError("raw pmap requires one non-borrowed Int parameter and Float result")
        raw = self.raw_wrapper(info)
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
            f"{res} = call %Value* @lambda_arrayf_pmap_raw(i8* {env_raw}, "
            f"double (i8*, i64)* {raw}, i64 {n.name})")
        return Val(BOX, res, owned=True)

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

    def compile_match(self, node: Match, is_tail: bool) -> Optional[Val]:
        subject_type = prune(node.subject.type)
        if isinstance(subject_type, TAdt):
            if not self.dynamic and subject_type.layout == "arena":
                return self.compile_adt_arena_match(node, subject_type, is_tail)
            return self.compile_adt_match(node, subject_type, is_tail)
        if isinstance(subject_type, TSum):
            return self.compile_sum_match(node, subject_type, is_tail)
        subject = self.compile(node.subject, is_tail=False)
        if subject is None:
            raise CompileError("match subject produced no value", node.subject.loc)
        if self.dynamic or subject.rep == BOX:
            tag = self.new_reg()
            self.emit_inst(f"{tag} = call i64 @lambda_get_int(%Value* {subject.name})")
            self.release(subject)
        elif subject.rep == I64:
            tag = subject.name
        else:
            raise CompileError("match subject must be an enum", node.subject.loc)

        arms = []
        enum_name = None
        for pattern, arm in node.arms:
            info = self.variant_tags.get(pattern)
            if info is None:
                raise CompileError(f"unknown enum variant '{pattern}'", arm.loc)
            name, arm_tag = info
            if enum_name is None:
                enum_name = name
            elif enum_name != name:
                raise CompileError(
                    f"match mixes variants of {enum_name} and {name}", arm.loc)
            arms.append((arm_tag, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore_branch_state() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("match_default")
        arm_bbs = [self.new_label("match_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _), bb in zip(arms, arm_bbs)
        )
        self.emit_inst(
            f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        if is_tail:
            for bb, (_, arm) in zip(arm_bbs, arms):
                self.builder.label(bb)
                self.terminated = False
                restore_branch_state()
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("match_merge")
        for bb, (_, arm) in zip(arm_bbs, arms):
            self.builder.label(bb)
            self.terminated = False
            restore_branch_state()
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")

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

    def compile_adt_arena_match(self, node: Match, rec: TAdt,
                                is_tail: bool) -> Optional[Val]:
        arena = self.adt_arenas.get(rec.name)
        if arena is None:
            raise CompileError(f"no arena for data {rec.name}", node.loc)
        subject = self.compile(node.subject, is_tail=False)
        if subject is None or subject.rep != I64:
            raise CompileError("arena data subject must be an i64 node id", node.subject.loc)
        areg = self.new_reg()  # retained for diagnostics only; rows use the cache
        self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
        words_ptr = self.new_reg()
        self._arena_words_load(rec.name, words_ptr)
        subj_off = self.new_reg()
        self.emit_inst(f"{subj_off} = mul i64 {subject.name}, {self.adt_widths.get(rec.name, 0) + 1}")
        subject_row = self.new_reg()
        self.emit_inst(f"{subject_row} = getelementptr i64, i64* {words_ptr}, i64 {subj_off}")
        tag = self.new_reg()
        self.emit_inst(f"{tag} = load i64, i64* {subject_row}")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown data variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("arena_default")
        arm_bbs = [self.new_label("arena_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_fields(idx: int, fields) -> None:
            self.push_scope()
            bindings = node.arm_bindings[idx] if idx < len(node.arm_bindings) else []
            row = subject_row
            for j, ((_, ftype), bnd) in enumerate(zip(fields, bindings)):
                slot = self.new_reg()
                self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                raw = self.new_reg()
                self.emit_inst(f"{raw} = load i64, i64* {slot}")
                if (isinstance(ftype, TList)
                        and isinstance(ftype.elem, TAdt)
                        and ftype.elem.layout == "arena"):
                    lst = self.new_reg()
                    self.emit_inst(
                        f"{lst} = call %Value* @lambda_arena_get_list(%AdtArena* {areg}, i64 {raw})")
                    self.scope_stack[-1][bnd.uid] = Storage(BOX, lst)
                    self.cleanup_stack[-1].append((lst, False))
                    continue
                frep = rep_of(ftype)
                if frep == F64:
                    val = self.new_reg()
                    self.emit_inst(f"{val} = bitcast i64 {raw} to double")
                    self.scope_stack[-1][bnd.uid] = Storage(F64, val)
                else:
                    self.scope_stack[-1][bnd.uid] = Storage(I64, raw)

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_fields(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("arena_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_fields(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("data match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

    def compile_adt_match(self, node: Match, rec: TAdt,
                          is_tail: bool) -> Optional[Val]:
        subject = self.compile(node.subject, is_tail=False)
        if subject is None or subject.rep != BOX:
            raise CompileError("data match subject must be boxed", node.subject.loc)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = call i64 @lambda_adt_tag(%Value* {subject.name})")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown data variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        # Each arm needs the subject for field extraction; take one retained
        # copy per arm and release the original before switching.
        # One retained copy is enough: only the selected switch arm executes
        # and releases it after extracting its fields.
        copy = self.retain(subject)
        copy_slot = self.builder.new_alloca("%Value*")
        self.emit_inst(f"store %Value* {copy.name}, %Value** {copy_slot}")
        self.release(subject)

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("adt_default")
        arm_bbs = [self.new_label("adt_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_fields(idx: int, fields) -> None:
            self.push_scope()
            copy = self.new_reg()
            self.emit_inst(f"{copy} = load %Value*, %Value** {copy_slot}")
            bindings = node.arm_bindings[idx] if idx < len(node.arm_bindings) else []
            for j, bnd in enumerate(bindings):
                ftype = fields[j][1]
                raw = self.new_reg()
                self.emit_inst(f"{raw} = call %Value* @lambda_adt_field(%Value* {copy}, i64 {j})")
                if self.dynamic:
                    # The boxed backend keeps every field boxed, including
                    # scalar data fields; only the typed arena path unboxes.
                    self.scope_stack[-1][bnd.uid] = Storage(BOX, raw)
                    self.cleanup_stack[-1].append((raw, False))
                    continue
                frep = rep_of(ftype)
                val = self.coerce(Val(BOX, raw, owned=True), frep, ftype)
                self.scope_stack[-1][bnd.uid] = Storage(frep, val.name)
                if frep == BOX:
                    self.cleanup_stack[-1].append((val.name, False))
            self.emit_inst(f"call void @lambda_release(%Value* {copy})")

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_fields(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    # Fields bound from the arena/list are owned.  Reading a
                    # field for the return value retains it (compile_var), so
                    # the binding's own reference can be released here even
                    # when the arm returns that field.  A tail return bypasses
                    # pop_scope's cleanup, hence the explicit loop.
                    for entry in reversed(self.cleanup_stack[-1]):
                        self._emit_cleanup_entry(entry)
                    self.cleanup_stack[-1].clear()
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("adt_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_fields(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("data match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

    def compile_sum_match(self, node: Match, rec: TSum,
                          is_tail: bool) -> Optional[Val]:
        subject = self.compile(node.subject, is_tail=False)
        if subject is None:
            raise CompileError("match subject produced no value", node.subject.loc)
        rep = "REC:" + rec.name
        if subject.rep != rep:
            subject = self.coerce(subject, rep, node.subject.type)
        ty = self.rep_type(rep)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = extractvalue {ty} {subject.name}, 0")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown sum variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("sum_default")
        arm_bbs = [self.new_label("sum_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_payload(arm_idx: int, fields) -> None:
            self.push_scope()
            bindings = (node.arm_bindings[arm_idx]
                        if arm_idx < len(node.arm_bindings) else [])
            for j, bnd in enumerate(bindings):
                ftype = fields[j][1]
                frep = rep_of(ftype)
                if rec.word_rep == F64:
                    word = self.new_reg()
                    self.emit_inst(
                        f"{word} = extractvalue {ty} {subject.name}, {j + 1}")
                    self.scope_stack[-1][bnd.uid] = Storage(F64, word)
                else:
                    word = self.new_reg()
                    self.emit_inst(
                        f"{word} = extractvalue {ty} {subject.name}, {j + 1}")
                    if frep == F64:
                        val = self.new_reg()
                        self.emit_inst(f"{val} = bitcast i64 {word} to double")
                        self.scope_stack[-1][bnd.uid] = Storage(F64, val)
                    else:
                        self.scope_stack[-1][bnd.uid] = Storage(I64, word)

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_payload(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("sum_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_payload(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("sum match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            elif common.startswith("REC:"):
                sty = self.rep_type(common)
                self.emit_inst(f"store {sty} {value.name}, {sty}* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        if common.startswith("REC:"):
            sty = self.rep_type(common)
            self.emit_inst(f"{res} = load {sty}, {sty}* {slot}")
            return Val(common, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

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

    # ------------------------------------------------------------------
    # applications
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # primitives
    # ------------------------------------------------------------------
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

    def const_int_value(self, node: Node) -> Optional[int]:
        """Resolve a literal or a top-level Int literal binding."""
        if isinstance(node, Lit) and isinstance(node.value, int):
            return node.value
        if isinstance(node, Var) and node.binding is not None:
            d = node.binding.def_node
            if d is not None and isinstance(d.value, Lit) and isinstance(d.value.value, int):
                return d.value.value
        return None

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

    # ------------------------------------------------------------------
    # GPU source generation for arrayf-pmap
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # program entry point
    # ------------------------------------------------------------------
    def _ensure_adt_printer(self, rec: TAdt) -> Optional[str]:
        """Emit a constructor/field printer for an arena-assigned data type."""
        if self.dynamic or rec.layout != "arena":
            return None
        if getattr(self, "legacy_product_names", set()) and rec.name in self.legacy_product_names:
            return None
        if rec._schema is not None:
            rec = rec._schema
        arena = self.adt_arenas.get(rec.name)
        words_g = self.adt_words.get(rec.name)
        if arena is None or words_g is None:
            return None
        key = rec.name
        cached = self.adt_printers.get(key)
        if cached is not None:
            return cached
        fn = "@print_adt_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        self.adt_printers[key] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(i64 %id) {{")
        b.label("entry")
        areg = b.new_reg()
        b.emit(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
        wp = b.new_reg()
        if self.atomic_rc:
            b.emit(f"{wp} = load atomic i64*, i64** {words_g} seq_cst, align 8")
        else:
            b.emit(f"{wp} = load i64*, i64** {words_g}")
        off = b.new_reg()
        b.emit(f"{off} = mul i64 %id, {self.adt_widths.get(rec.name, 0) + 1}")
        row = b.new_reg()
        b.emit(f"{row} = getelementptr i64, i64* {wp}, i64 {off}")
        tag = b.new_reg()
        b.emit(f"{tag} = load i64, i64* {row}")
        default_bb = b.new_label("print_default")
        labels = []
        for variant, arm_tag, _fields in rec.variants:
            labels.append((variant, arm_tag, self.new_label("print_arm")))
        cases = " ".join(f"i64 {tagv}, label %{bb}"
                         for _v, tagv, bb in labels)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")
        for variant, _tagv, bb in labels:
            b.label(bb)
            name_val = self.string_value(variant)
            b.emit(f"call void @lambda_print_ln(%Value* {name_val.name})")
            info = rec.variant(variant)
            fields = info[1] if info is not None else ()
            for j, (_fname, ftype) in enumerate(fields):
                slot = b.new_reg()
                b.emit(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                raw = b.new_reg()
                b.emit(f"{raw} = load i64, i64* {slot}")
                ft = prune(ftype)
                if isinstance(ft, TCon) and ft.name in ("Int", "Bool"):
                    b.emit(f"call void @lambda_print_i64(i64 {raw})")
                elif isinstance(ft, TCon) and ft.name == "Float":
                    dbl = b.new_reg()
                    b.emit(f"{dbl} = bitcast i64 {raw} to double")
                    b.emit(f"call void @lambda_print_float(double {dbl})")
                elif isinstance(ft, TAdt) and ft.layout == "arena":
                    nested = self._ensure_adt_printer(ft)
                    if nested is not None:
                        b.emit(f"call void {nested}(i64 {raw})")
                else:
                    placeholder = self.string_value("<field>")
                    b.emit(f"call void @lambda_print_ln(%Value* {placeholder.name})")
            b.emit("ret void")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.raw("}")
        self.functions.append(b.render())
        return fn

    def _ensure_boxed_adt_printer(self, rec: TAdt) -> Optional[str]:
        """Emit a constructor/field printer for the boxed data representation."""
        if rec._schema is not None:
            rec = rec._schema
        if getattr(self, "legacy_product_names", set()) and rec.name in self.legacy_product_names:
            return None
        key = "boxed:" + rec.name
        cached = self.adt_printers.get(key)
        if cached is not None:
            return cached
        fn = "@print_adt_boxed_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        self.adt_printers[key] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(%Value* %v) {{")
        b.label("entry")
        tag = b.new_reg()
        b.emit(f"{tag} = call i64 @lambda_adt_tag(%Value* %v)")
        default_bb = b.new_label("print_boxed_default")
        labels = []
        for variant, arm_tag, _fields in rec.variants:
            labels.append((variant, arm_tag, self.new_label("print_boxed_arm")))
        cases = " ".join(f"i64 {tagv}, label %{bb}"
                         for _v, tagv, bb in labels)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")
        for variant, _tagv, bb in labels:
            b.label(bb)
            name_val = self.string_value(variant)
            b.emit(f"call void @lambda_print_ln(%Value* {name_val.name})")
            info = rec.variant(variant)
            fields = info[1] if info is not None else ()
            for j, (_fname, ftype) in enumerate(fields):
                field = b.new_reg()
                b.emit(f"{field} = call %Value* @lambda_adt_field(%Value* %v, i64 {j})")
                ft = prune(ftype)
                if isinstance(ft, TCon) and ft.name in ("Int", "Bool"):
                    val = b.new_reg()
                    b.emit(f"{val} = call i64 @lambda_get_int(%Value* {field})")
                    b.emit(f"call void @lambda_print_i64(i64 {val})")
                elif isinstance(ft, TCon) and ft.name == "Float":
                    val = b.new_reg()
                    b.emit(f"{val} = call double @lambda_get_float(%Value* {field})")
                    b.emit(f"call void @lambda_print_float(double {val})")
                elif isinstance(ft, TAdt):
                    nested = self._ensure_boxed_adt_printer(ft)
                    if nested is not None:
                        b.emit(f"call void {nested}(%Value* {field})")
                else:
                    b.emit(f"call void @lambda_print_ln(%Value* {field})")
                b.emit(f"call void @lambda_release(%Value* {field})")
            b.emit("ret void")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.raw("}")
        self.functions.append(b.render())
        return fn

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
            if (rep == I64 and isinstance(d.value, DataCtor)
                    and not d.value.args
                    and self._arena_rc_type(d.value.type) is not None):
                # Nullary constructors are shared singletons: mark the row
                # immortal so retain/release never recycle program-lifetime
                # data that other values keep referencing.
                areg = self.new_reg()
                self.emit_inst(
                    f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[d.value.data_name]}")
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


