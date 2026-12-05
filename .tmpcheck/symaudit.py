"""One-off symbol audit for csrc/ runtime: definitions vs references."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(r"C:\Users\mumuj\Documents\lambda")
CSRC = ROOT / "csrc"

# Text files that can reference runtime symbols.
skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".tmpcheck",
             "node_modules", ".uvcache"}

def repo_text_files():
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in skip_dirs for part in p.parts):
            continue
        if p.suffix.lower() not in {".py", ".c", ".h", ".cpp", ".ll", ".md",
                                    ".yml", ".yaml", ".sh", ".ps1", ".txt", ".lambda"}:
            continue
        try:
            yield p, p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

# Definitions in csrc: lines like `Type *name(args) {` at column 0-ish, not
# static forward declarations/typedefs.
def_pat = re.compile(
    r"^(?:[A-Za-z_][\w \t\*]*?)\b(lambda_[A-Za-z0-9_]+)\s*\([^;]*?\)\s*\{",
    re.MULTILINE)
static_def_pat = re.compile(
    r"^static\s+(?:[A-Za-z_][\w \t\*]*?)\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*?\)\s*\{",
    re.MULTILINE)

defs = defaultdict(list)      # name -> [(file, line)]
static_defs = defaultdict(list)
all_text = {}
for f, text in repo_text_files():
    all_text[f] = text
    if f.parent == CSRC and f.suffix == ".c":
        for m in def_pat.finditer(text):
            line = text[:m.start()].count("\n") + 1
            defs[m.group(1)].append((f.name, line))
        for m in static_def_pat.finditer(text):
            line = text[:m.start()].count("\n") + 1
            static_defs[m.group(1)].append((f.name, line))

print(f"non-static lambda_* definitions: {len(defs)}")
print(f"static definitions: {len(static_defs)}")

# Header declarations.
header = (CSRC / "runtime.h").read_text(encoding="utf-8")
decl_pat = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{]*\)\s*;")
header_decls = set()
for m in decl_pat.finditer(header):
    header_decls.add(m.group(1))
header_decls.discard("if")

print("\n=== non-static lambda_* defs with ZERO references outside csrc ===")
for name, locs in sorted(defs.items()):
    hits = []
    for f, text in all_text.items():
        if f.parent == CSRC:
            continue
        if re.search(rf"\b{re.escape(name)}\b", text):
            hits.append(f.relative_to(ROOT).as_posix())
    refs_inside_csrc = []
    for f, text in all_text.items():
        if f.parent == CSRC and f.name not in {d[0] for d in locs}:
            if re.search(rf"\b{re.escape(name)}\b", text):
                refs_inside_csrc.append(f.name)
    if not hits:
        print(f"  {name:40s} {locs}  csrc-refs={refs_inside_csrc}")

print("\n=== non-static lambda_* defs missing from runtime.h ===")
for name, locs in sorted(defs.items()):
    if name not in header_decls:
        print(f"  {name:40s} {locs}")

print("\n=== runtime.h decls with no definition anywhere in csrc ===")
all_csrc = "\n".join(t for f, t in all_text.items() if f.parent == CSRC)
for name in sorted(header_decls):
    if not re.search(rf"\b{re.escape(name)}\s*\([^;]*?\)\s*\{{", all_csrc) and \
       not re.search(rf"\b{re.escape(name)}\s*=", all_csrc) and \
       not re.search(rf"\b{re.escape(name)}\s*\[", all_csrc):
        print(f"  {name}")

print("\n=== static functions referenced nowhere else in repo ===")
for name, locs in sorted(static_defs.items()):
    if name in {"if", "for", "while", "switch"}:
        continue
    hits = []
    for f, text in all_text.items():
        matches = len(re.findall(rf"\b{re.escape(name)}\b", text))
        own = sum(1 for d in locs if d[0] == f.name) if f.parent == CSRC else 0
        if matches > own:
            hits.append(f.relative_to(ROOT).as_posix())
    if not hits:
        print(f"  {name:40s} {locs}")

# Global variables in csrc.
print("\n=== candidate dead globals (defs in csrc) ===")
glob_pat = re.compile(
    r"^(?:static\s+)?(?:const\s+)?[A-Za-z_][\w \t\*]*?\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|;)",
    re.MULTILINE)
for f, text in all_text.items():
    if f.parent != CSRC or f.suffix != ".c":
        continue
    for m in glob_pat.finditer(text):
        name = m.group(1)
        if name in {"return", "else", "break", "continue"}:
            continue
        if re.search(r"\b(struct|enum|typedef|union|size_t|int64_t|int32_t|uint64_t|char|int|double|void|FILE|Value|AdtArena|GpuKernel|const)\b", name):
            continue
        total = sum(len(re.findall(rf"\b{re.escape(name)}\b", t)) for t in all_text.values())
        if total <= 2:
            line = text[:m.start()].count("\n") + 1
            print(f"  {name:36s} {f.name}:{line} total_refs={total}")
