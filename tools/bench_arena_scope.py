"""Benchmark scoped arena reclamation on a build/drop tail loop."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)
build → (λn: Int.
  if (<= n 0) then Leaf
  else l → (/ (- n 1) 2) r → (- (- n 1) l) (Node n (build l) (build r)))
tsum → (λt: Tree. match t with Leaf: 0, Node v l r: (+ v (+ (tsum l) (tsum r))))
loop → (λk: Int acc: Int.
  if (== k 0) then acc
  else t → (build 10000) s → (tsum t) (loop (- k 1) (+ acc s)))
(loop 100 0)
"""


def build(work: Path, no_scope: bool) -> Path:
    src = work / "loop.lambda"
    src.write_text(SOURCE, encoding="utf-8")
    exe = work / ("unscoped" if no_scope else "scoped")
    env = dict(os.environ)
    if no_scope:
        env["LAMBDA_NO_ARENA_SCOPE"] = "1"
    p = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=180)
    if p.returncode != 0:
        raise SystemExit(p.stderr)
    return exe


def run(exe: Path, cap: str):
    env = dict(os.environ)
    env["LAMBDA_ARENA_MAX_ROWS"] = cap
    env["LAMBDA_ARENA_STATS"] = "1"
    start = time.perf_counter()
    p = subprocess.run([str(exe)], cwd=ROOT, capture_output=True, text=True,
                       env=env, timeout=180)
    return time.perf_counter() - start, p


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="arena-scope-") as tmp:
        work = Path(tmp)
        scoped = build(work, False)
        unscoped = build(work, True)
        seconds, p = run(scoped, "20000")
        rows = [line for line in p.stderr.splitlines() if line.startswith("arena rows:")]
        print(f"scoped: exit={p.returncode} stdout={p.stdout.strip()} "
              f"time={seconds * 1000:.1f} ms {rows[-1] if rows else ''}")
        seconds, p = run(unscoped, "20000")
        print(f"unscoped: exit={p.returncode} stderr={p.stderr.strip()[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
