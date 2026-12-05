"""Benchmark the module pruner at the Mission PR-4 sizes."""
from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compiler import _prune_unused_declarations  # noqa: E402


def make_module(n: int) -> str:
    lines = ['declare i64 @runtime_fn_%d(i64)' % i for i in range(20)]
    lines.append('define internal i64 @f0() {')
    lines.append('entry:')
    lines.append('  ret i64 0')
    lines.append('}')
    for i in range(1, n):
        lines.append(f'define internal i64 @f{i}() {{')
        lines.append('entry:')
        lines.append(f'  %r = call i64 @f{i-1}()')
        lines.append('  ret i64 %r')
        lines.append('}')
    lines.append('define i32 @main() {')
    lines.append('entry:')
    lines.append(f'  %v = call i64 @f{n-1}()')
    lines.append('  ret i32 0')
    lines.append('}')
    return "\n".join(lines) + "\n"


def bench(n: int, runs: int = 5) -> float:
    module = make_module(n)
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        _prune_unused_declarations(module)
        times.append(time.perf_counter() - start)
    return statistics.median(times)


def main() -> int:
    small, large = bench(800), bench(1600)
    print(f"pruner N=800 median={small:.4f}s")
    print(f"pruner N=1600 median={large:.4f}s")
    print(f"ratio={large / small:.2f} (linear ~2x)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
