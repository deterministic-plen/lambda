"""Audit the warning-only halting analysis over the shipped Lambda corpus.

Reports the distinct warned function names and the number of units that could
not be compiled here.  Advisory: the corpus includes programs that need
--data/--input or intentionally fail type checking.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
GROUPS = ["tests", "examples", "learn", "simulations", "bootstrap"]
WARN_RE = re.compile(r"recursion in '([^']+)' may not halt")
SKIP_PARTS = ("tests/diagnostics", "tests/proofs")


def main() -> int:
    sources = []
    for group in GROUPS:
        base = ROOT / group
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.lambda")):
            rel = path.relative_to(ROOT).as_posix()
            if any(part in rel for part in SKIP_PARTS):
                continue
            sources.append(path)
    warned = set()
    warned_units = 0
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="halting-audit-") as tmp:
        exe = str(pathlib.Path(tmp) / "out")
        for i, src in enumerate(sources):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "lambda.py"), str(src),
                 "-o", exe + str(i)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=180,
            )
            if proc.returncode != 0:
                skipped += 1
                continue
            found = WARN_RE.findall(proc.stderr)
            if found:
                warned_units += 1
                warned.update(found)
    print(f"halting audit: {len(sources)} units, {warned_units} warned units, "
          f"{len(warned)} distinct warned functions, {skipped} skipped")
    for name in sorted(warned):
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
