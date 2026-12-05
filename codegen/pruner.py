"""Linear-time pruning of unused LLVM declarations, globals and types.

Works on the emitted module text; kept separate from lowering so the
pruner can be unit tested on its own (``tools/bench_pruner.py``)."""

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
