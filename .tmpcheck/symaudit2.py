"""Improved cross-reference audit: csrc definitions vs IR declarations vs compiler emissions."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(r"C:\Users\mumuj\Documents\lambda")
CSRC = ROOT / "csrc"

csrc_text = {}
for p in sorted(CSRC.glob("*")):
    csrc_text[p.name] = p.read_text(encoding="utf-8", errors="replace")
all_csrc = "\n".join(csrc_text.values())

# Definitions: any of these shapes:
#   Type *name(args) {
#   static Type name(args) {
# plus function-generating macros expanded by hand below.
def_re = re.compile(
    r"^(?:static\s+)?(?:[A-Za-z_][\w \t\*]*?)\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*\{",
    re.MULTILINE)
defs = {}
for fname, text in csrc_text.items():
    if not fname.endswith(".c"):
        continue
    for m in def_re.finditer(text):
        defs.setdefault(m.group(1), []).append(fname)
# Macro-generated definitions.
for m in re.finditer(r"^\s*([A-Z][A-Z0-9_]*)\s*\(\s*[A-Za-z_]", all_csrc, re.MULTILINE):
    pass
macro_funcs = {"lambda_op_lt", "lambda_op_le", "lambda_op_gt", "lambda_op_ge"}
for n in macro_funcs:
    defs.setdefault(n, ["rc.c (CMP_OP macro)"])

# Header declarations.
header = csrc_text["runtime.h"]
decl_re = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*;")
header_decls = set(decl_re.findall(header)) - {"if", "while", "for", "switch"}

runtime_py = (ROOT / "runtime.py").read_text(encoding="utf-8")
py_decl_re = re.compile(r"@(lambda_[A-Za-z0-9_]+)\s*\(")
py_decls = set(py_decl_re.findall(runtime_py))

compiler_py = (ROOT / "compiler.py").read_text(encoding="utf-8")
emitted = set(re.findall(r"@(lambda_[A-Za-z0-9_]+)", compiler_py))

# Every reference outside csrc.
outside = {}
for p in ROOT.rglob("*"):
    if not p.is_file() or p.name in csrc_text:
        continue
    if any(part in {".git", ".venv", "__pycache__", ".pytest_cache", ".tmpcheck",
                    "node_modules"} for part in p.parts):
        continue
    if p.suffix.lower() not in {".py", ".c", ".h", ".cpp", ".ll", ".md", ".yml",
                                ".yaml", ".sh", ".txt"}:
        continue
    try:
        outside[p] = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass

def refs_outside(name):
    return [p.relative_to(ROOT).as_posix() for p, t in outside.items()
            if re.search(rf"\b{re.escape(name)}\b", t)]

print(f"C definitions: {len(defs)}")
print(f"runtime.py declarations: {len(py_decls)}")
print(f"compiler.py emitted callees: {len(emitted)}")

print("\n=== compiler emits @lambda_* that csrc does not define ===")
for n in sorted(emitted - set(defs)):
    print(f"  {n}  (declared in runtime.py: {n in py_decls})")

print("\n=== runtime.py declares @lambda_* that csrc does not define ===")
for n in sorted(py_decls - set(defs)):
    print(f"  {n}  (emitted by compiler: {n in emitted})")

print("\n=== csrc defines lambda_* absent from runtime.py IR decls ===")
for n in sorted(set(defs) - py_decls):
    print(f"  {n:42s} defs={defs[n]} outside-refs={len(refs_outside(n))}")

print("\n=== csrc defines internal helpers (non-lambda prefix) not in header ===")
for n in sorted(set(defs) - header_decls - {d for d in defs if d.startswith("lambda_")}):
    print(f"  {n:42s} defs={defs[n]} outside-refs={len(refs_outside(n))}")

print("\n=== csrc lambda_* defs absent from runtime.h ===")
for n in sorted(d for d in defs if d.startswith("lambda_") and d not in header_decls):
    print(f"  {n:42s} defs={defs[n]}")

print("\n=== runtime.h declares but no csrc definition (orphan decls) ===")
for n in sorted(header_decls - set(defs)):
    if not n.startswith(("lambda_", "x", "pool", "value", "int", "make", "tag",
                         "fail", "as_", "both", "apply", "out_", "format", "print",
                         "read", "pmap", "raw")):
        continue
    print(f"  {n:42s} outside-refs={len(refs_outside(n))}")

print("\n=== ALL csrc lambda_* defs never referenced outside csrc and not in runtime.py decls ===")
for n in sorted(d for d in defs if d.startswith("lambda_")):
    if n in py_decls:
        continue
    ro = refs_outside(n)
    if not ro:
        print(f"  {n:42s} defs={defs[n]}")
