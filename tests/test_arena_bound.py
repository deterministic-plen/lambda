"""PR-17 partial: the arena row cap is enforced and diagnosed."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SOURCE = """data Box = Box (v: Int)
data Stack = Nil | Cons (head: Box, tail: Stack)
build → (λn: Int acc: Stack.
  if (== n 0) then acc
  else (build (- n 1) (Cons (Box n) acc)))
(build 100000 Nil)
"""


def test_arena_row_cap_reports_error(tmp_path: Path) -> None:
    src = tmp_path / "arena.lambda"
    src.write_text(SOURCE, encoding="utf-8")
    exe = tmp_path / "arena"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    env = dict(os.environ)
    env["LAMBDA_ARENA_MAX_ROWS"] = "20"
    run = subprocess.run([str(exe)], cwd=ROOT, capture_output=True, text=True,
                         env=env, timeout=120)
    assert run.returncode != 0
    assert "ADT arena row limit exceeded" in run.stderr
    assert "LAMBDA_ARENA_MAX_ROWS" in run.stderr
