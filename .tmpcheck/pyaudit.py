"""Audit lambda.py / runtime.py top-level symbols for references."""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(r"C:\Users\mumuj\Documents\lambda")
texts = {}
for p in ROOT.rglob("*"):
    if not p.is_file():
        continue
    if any(x in p.parts for x in (".venv", "__pycache__", ".tmpcheck", ".git",
                                  ".pytest_cache", "node_modules")):
        continue
    if p.suffix.lower() not in {".py", ".c", ".h", ".cpp", ".ll", ".md", ".yml",
                                ".yaml", ".sh", ".ps1"}:
        continue
    try:
        texts[p] = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass

for mod in ("lambda.py", "runtime.py"):
    path = ROOT / mod
    src = texts[path]
    tree = ast.parse(src)
    print(f"\n=== {mod} top-level symbols ===")
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        name = node.name
        total = 0
        for p, t in texts.items():
            n = len(re.findall(rf"\b{re.escape(name)}\b", t))
            if p == path:
                n = max(0, n - 1)  # drop the definition itself
            total += n
        marker = "  <-- no refs" if total == 0 else ""
        print(f"  {name:32s} {node.lineno:5d} refs={total}{marker}")

    # also module-level assignments
    print(f"  --- module globals ---")
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    name = target.id
                    total = sum(max(0, len(re.findall(rf"\b{re.escape(name)}\b", t)) - 1
                                    if p == path else
                                    len(re.findall(rf"\b{re.escape(name)}\b", t)))
                                for p, t in texts.items())
                    marker = "  <-- no refs" if total == 0 else ""
                    print(f"  {name:32s} {node.lineno:5d} refs={total}{marker}")
