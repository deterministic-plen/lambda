"""PR-17 scoped arena reclamation for safe tail-recursive temporaries."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SOURCE = """data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)
build → (λn: Int.
  if (<= n 0) then Leaf
  else l → (/ (- n 1) 2) r → (- (- n 1) l) (Node n (build l) (build r)))
tsum → (λt: Tree. match t with Leaf: 0, Node v l r: (+ v (+ (tsum l) (tsum r))))
loop → (λk: Int acc: Int.
  if (== k 0) then acc
  else
    t → (build 10000)
    s → (tsum t)
    (loop (- k 1) (+ acc s)))
(loop 100 0)
"""


def compile_scope(tmp_path: Path, name: str, no_scope: bool) -> Path:
    src = tmp_path / f"{name}.lambda"
    src.write_text(SOURCE, encoding="utf-8")
    exe = tmp_path / name
    env = dict(os.environ)
    if no_scope:
        env["LAMBDA_NO_ARENA_SCOPE"] = "1"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return exe


def test_scoped_arena_bounds_tail_loop(tmp_path: Path) -> None:
    scoped = compile_scope(tmp_path, "scoped", no_scope=False)
    unscoped = compile_scope(tmp_path, "unscoped", no_scope=True)
    env = dict(os.environ)
    env["LAMBDA_ARENA_MAX_ROWS"] = "20000"
    ok = subprocess.run([str(scoped)], cwd=ROOT, capture_output=True,
                        text=True, env=env, timeout=120)
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.strip() == "12363100"
    bad = subprocess.run([str(unscoped)], cwd=ROOT, capture_output=True,
                         text=True, env=env, timeout=120)
    assert bad.returncode != 0
    assert "ADT arena row limit exceeded" in bad.stderr
