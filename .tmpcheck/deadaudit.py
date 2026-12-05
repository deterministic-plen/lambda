"""Refined dead-symbol audit for csrc after the T0.1/T0.2 cleanup."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(r"C:\Users\mumuj\Documents\lambda")
CSRC = ROOT / "csrc"

csrc_text = {p.name: p.read_text(encoding="utf-8", errors="replace")
             for p in sorted(CSRC.glob("*")) if p.is_file()}

# Definitions in *.c (non-static only, plus static for reference).
nonstatic_def = re.compile(
    r"^(?!static\b)(?:[A-Za-z_][\w \t\*]*?)\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*\{",
    re.MULTILINE)
static_def = re.compile(
    r"^static\s+(?:[A-Za-z_][\w \t\*]*?)\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*\{",
    re.MULTILINE)
macro_generated = {"lambda_op_lt", "lambda_op_le", "lambda_op_gt", "lambda_op_ge"}

defs = {}
static_defs = {}
for fname, text in csrc_text.items():
    if not fname.endswith(".c"):
        continue
    for m in nonstatic_def.finditer(text):
        defs.setdefault(m.group(1), []).append(fname)
    for m in static_def.finditer(text):
        static_defs.setdefault(m.group(1), []).append(fname)
for n in macro_generated:
    defs[n] = ["rc.c(macro)"]

header = csrc_text["runtime.h"]
header_decls = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*;", header))

# All references outside each defining file (including other csrc files).
outside = {}
for p in ROOT.rglob("*"):
    if not p.is_file():
        continue
    if any(part in {".git", ".venv", "__pycache__", ".pytest_cache", ".tmpcheck",
                    "node_modules"} for part in p.parts):
        continue
    if p.suffix.lower() not in {".py", ".c", ".h", ".cpp", ".ll", ".md", ".yml",
                                ".yaml", ".sh", ".ps1", ".txt"}:
        continue
    try:
        outside[p] = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass

print("=== non-static functions referenced only inside their defining .c")
print("    (candidate: make static and drop from runtime.h)")
for name, files in sorted(defs.items()):
    defining = set(files)
    refs_elsewhere = []
    for p, text in outside.items():
        if p.parent == CSRC and p.name in defining:
            continue  # same TU definition file
        if p.parent == CSRC and p.suffix == ".h":
            # header declaration alone is not a use
            if re.search(rf"\b{re.escape(name)}\s*\(", text):
                continue
        if re.search(rf"\b{re.escape(name)}\b", text):
            refs_elsewhere.append(p.relative_to(ROOT).as_posix())
    if not refs_elsewhere:
        print(f"  {name:36s} defs={sorted(defining)}")

print("\n=== header declarations with a non-static definition elsewhere? (info)")
for name in sorted(header_decls):
    if name in defs and name not in macro_generated:
        pass

print("\n=== struct fields never referenced outside their struct definition")
struct_re = re.compile(r"typedef struct (\w+) \{(.*?)\} \w+;", re.S)
for fname, text in csrc_text.items():
    if not fname.endswith(".h"):
        continue
    for m in struct_re.finditer(text):
        sname, body = m.group(1), m.group(2)
        if sname == "StringIndex":
            continue
        # Field declarations: "Type name", "Type *name", "Type name," lines.
        for line in body.splitlines():
            line = line.split("/*")[0].strip()
            if not line or line.startswith("//"):
                continue
            fm = re.search(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*[,;]?$", line)
            if not fm:
                continue
            field = fm.group(1)
            if field in {"struct", "const"}:
                continue
            total = sum(len(re.findall(rf"\b{re.escape(field)}\b", t))
                        for t in csrc_text.values())
            if total <= 1:
                print(f"  {sname}.{field:24s} ({fname}) total_refs={total}")

print("\n=== unused global variables (defs in csrc)")
glob_pat = re.compile(
    r"^(?:static\s+)?(?:const\s+)?(?:[A-Za-z_]\w*\s+){1,2}\*?([A-Za-z_]\w*)\s*(?:=|;)",
    re.MULTILINE)
skip_words = {"return", "else", "break", "continue", "goto", "case", "default"}
for fname, text in csrc_text.items():
    if not fname.endswith(".c"):
        continue
    for m in glob_pat.finditer(text):
        name = m.group(1)
        if name in skip_words or name.startswith(("if", "for", "while", "switch")):
            continue
        if re.match(r"^[A-Z_]+$", name):
            continue
        total = sum(len(re.findall(rf"\b{re.escape(name)}\b", t))
                    for t in csrc_text.values())
        extern = name in header
        if total <= 1 and not extern:
            line = text[:m.start()].count("\n") + 1
            print(f"  {name:32s} {fname}:{line} total_refs={total}")
