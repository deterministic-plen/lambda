"""Compare IR declarations in runtime.py against csrc/runtime.h prototypes."""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(r"C:\Users\mumuj\Documents\lambda")
sys.path.insert(0, str(REPO))
import runtime  # noqa: E402


def split_params(text: str):
    text = text.strip()
    if not text or text == "void":
        return []
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


# --- runtime.py IR declarations -------------------------------------------------
ir = {}
for m in re.finditer(
        r"declare\s+[^@]*@([A-Za-z_]\w*)\s*\(([^)]*(?:\([^)]*\)[^)]*)*)\)", runtime.RUNTIME_IR_DECLS):
    name, params = m.group(1), m.group(2)
    ir[name] = len(split_params(params))

# --- csrc/runtime.h prototypes --------------------------------------------------
header = (REPO / "csrc" / "runtime.h").read_text(encoding="utf-8")
header = re.sub(r"//[^\n]*", "", header)
header = re.sub(r"/\*.*?\*/", "", header, flags=re.S)
hdr = {}
protos = re.findall(
    r"[A-Za-z_][\w \t\*]*?\b([A-Za-z_]\w*)\s*\(([^;{)]*(?:\([^;{)]*\)[^;{)]*)*)\)\s*;",
    header, flags=re.S)
for name, params in protos:
    if name in {"if", "while", "for", "switch", "return", "sizeof"}:
        continue
    hdr[name] = len(split_params(" ".join(params.split())))

print(f"IR declarations: {len(ir)}, header prototypes: {len(hdr)}")
diffs = 0
for name in sorted(set(ir) & set(hdr)):
    if ir[name] != hdr[name]:
        print(f"ARITY MISMATCH {name}: IR={ir[name]} header={hdr[name]}")
        diffs += 1
missing_in_header = sorted(set(ir) - set(hdr))
missing_in_ir = sorted(n for n in set(hdr) - set(ir) if n.startswith("lambda_"))
print(f"declared in IR but not header: {missing_in_header}")
print(f"lambda_* in header but not IR: {missing_in_ir}")
print(f"arity mismatches: {diffs}")
