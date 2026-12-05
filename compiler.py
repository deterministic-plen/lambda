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

# Backward-compatible facade: the implementation lives in codegen/.
from codegen import Compiler  # noqa: F401
from codegen.common import (  # noqa: F401
    ArenaCleanup, CMP_OP, FnContext, FunctionInfo, IRBuilder, OP_FN, PRIM_GLOBALS, Storage, Val, _scalar_array_kind, emit_release_ir, emit_retain_ir, float_const, is_array_type, is_bool_type,
)
from codegen.pruner import (  # noqa: F401
    _DECL_RE, _EXTERNAL_GLOBAL_RE, _SYMBOL_RE, _prune_unused_declarations, _prune_unused_definitions
)

__all__ = [
    "Compiler",
    "ArenaCleanup",
    "CMP_OP",
    "FnContext",
    "FunctionInfo",
    "IRBuilder",
    "OP_FN",
    "PRIM_GLOBALS",
    "Storage",
    "Val",
    "_scalar_array_kind",
    "emit_release_ir",
    "emit_retain_ir",
    "float_const",
    "is_array_type",
    "is_bool_type",
    "_DECL_RE",
    "_EXTERNAL_GLOBAL_RE",
    "_SYMBOL_RE",
    "_prune_unused_declarations",
    "_prune_unused_definitions",
]
