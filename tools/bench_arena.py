"""Benchmark the arena-allocation fast path on a 1M-node data tree."""
from __future__ import annotations

import os
import statistics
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
sum → (λt: Tree. match t with Leaf: 0, Node v l r: (+ v (+ (local_sum l) (local_sum r))))
tree → (build 1000000)
(local_sum tree)
"""


def build(work: Path, name: str, no_inline: bool) -> Path:
    src = work / f"{name}.lambda"
    src.write_text(SOURCE.replace("local_sum", "sum"), encoding="utf-8")
    exe = work / f"{name}.exe"
    env = dict(os.environ)
    if no_inline:
        env["LAMBDA_NO_INLINE_ARENA"] = "1"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=180)
    if proc.returncode != 0:
        raise SystemExit(proc.stderr)
    return exe


def measure(exe: Path, runs: int = 9) -> float:
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        subprocess.run([str(exe)], cwd=ROOT, capture_output=True, check=True)
        times.append(time.perf_counter() - start)
    return statistics.median(times)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="arena-bench-") as tmp:
        work = Path(tmp)
        generic = build(work, "generic", True)
        inline = build(work, "inline", False)
        t_generic = measure(generic)
        t_inline = measure(inline)
    print(f"generic arena alloc: {t_generic * 1000:.1f} ms")
    print(f"inline arena alloc:  {t_inline * 1000:.1f} ms")
    print(f"speedup: {t_generic / t_inline:.2f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
