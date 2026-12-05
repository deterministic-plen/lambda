"""Benchmark PR-17 reference-counted arena reclamation.

Reports build time, run time, arena row high-water mark and reclaim/reuse
counts for a build-and-drop loop with the refcounted arena enabled vs. the
legacy no-reclamation baseline (``LAMBDA_NO_ARENA_RC=1``), plus a 1M-node
build/traverse/drop scenario.

Usage:
    python tools/bench_arena_rc.py            # medians of 3 runs
    python tools/bench_arena_rc.py --runs 5
"""
from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LAMBDA = "\u03bb"
ARROW = "->"

BUILD = f"""build {ARROW} ({LAMBDA}n: Int.
  if (<= n 0) then Leaf
  else l {ARROW} (/ (- n 1) 2) r {ARROW} (- (- n 1) l) (Node n (build l) (build r)))
"""

TSUM = (f"tsum {ARROW} ({LAMBDA}t: Tree. match t with Leaf: 0, "
        "Node v l r: (+ v (+ (tsum l) (tsum r))))\n")

# Loop: 100 iterations x ~2000 fresh rows.  `keep` makes the tail-call
# arguments contain arena data, so only refcounted reclamation can bound it.
LOOP_SOURCE = f"""data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

""" + BUILD + TSUM + f"""
loop {ARROW} ({LAMBDA}k: Int acc: Int keep: Tree.
  if (== k 0) then acc
  else
    t {ARROW} (build 2000)
    s {ARROW} (tsum t)
    (loop (- k 1) (+ acc s) keep))

keep {ARROW} (build 1)
(loop 100 0 keep)
"""

# 1M-node balanced tree: build, traverse, drop.  The tree is locally owned and
# unescaped, so the generated destructor frees all rows before the program
# ends; the no-reclamation build leaks the same allocation volume.
WIDE_SOURCE = """data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

""" + BUILD + TSUM + f"""
run {ARROW} ({LAMBDA}n: Int.
  t {ARROW} (build n)
  s {ARROW} (tsum t)
  (== s s))

(run 1000000)
"""

STAT_RE = re.compile(
    r"arena rows: (\d+) peak=(\d+) allocs=(\d+) fresh=(\d+) "
    r"reclaims=(\d+) reused=(\d+) free=(\d+) dropped=(\d+)")
STAT_KEYS = ("rows", "peak", "allocs", "fresh", "reclaims", "reused",
             "free", "dropped")


def compile_program(work: Path, name: str, source: str, *,
                    no_rc: bool) -> Path:
    src = work / f"{name}.lambda"
    src.write_text(source, encoding="utf-8")
    exe = work / name
    env = dict(os.environ)
    for key in ("LAMBDA_NO_ARENA_RC", "LAMBDA_NO_ARENA_SCOPE",
                "LAMBDA_ATOMIC_RC", "LAMBDA_ARENA_MAX_ROWS",
                "LAMBDA_ARENA_FRAME_LIMIT"):
        env.pop(key, None)
    if no_rc:
        env["LAMBDA_NO_ARENA_RC"] = "1"
        env["LAMBDA_NO_ARENA_SCOPE"] = "1"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=300)
    if proc.returncode != 0:
        raise SystemExit(proc.stderr)
    return exe


def parse_stats(stderr: str) -> dict:
    totals = {key: 0 for key in STAT_KEYS}
    for match in STAT_RE.finditer(stderr):
        for index, key in enumerate(STAT_KEYS):
            totals[key] += int(match.group(index + 1))
    return totals


def run_program(exe: Path, *, cap: int | None = None,
                runs: int = 3) -> tuple[float, int, dict, str]:
    env = dict(os.environ)
    for key in ("LAMBDA_NO_ARENA_RC", "LAMBDA_NO_ARENA_SCOPE",
                "LAMBDA_ARENA_MAX_ROWS", "LAMBDA_ARENA_STATS"):
        env.pop(key, None)
    env["LAMBDA_ARENA_STATS"] = "1"
    if cap is not None:
        env["LAMBDA_ARENA_MAX_ROWS"] = str(cap)
    warmup = 1 if runs >= 3 else 0
    times = []
    last = None
    for index in range(runs + warmup):
        start = time.perf_counter()
        last = subprocess.run([str(exe)], cwd=ROOT, capture_output=True,
                              text=True, env=env, timeout=300)
        elapsed = time.perf_counter() - start
        if index >= warmup:
            times.append(elapsed)
    assert last is not None
    return statistics.median(times), last.returncode, parse_stats(last.stderr), \
        last.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--loop-tree", type=int, default=2000)
    parser.add_argument("--wide-tree", type=int, default=1_000_000)
    args = parser.parse_args()

    loop_source = LOOP_SOURCE.replace("build 2000", f"build {args.loop_tree}")
    wide_source = WIDE_SOURCE.replace("(run 1000000)", f"(run {args.wide_tree})")

    rows = []
    with tempfile.TemporaryDirectory(prefix="arena-rc-bench-") as tmp:
        work = Path(tmp)
        rc_exe = compile_program(work, "loop_rc", loop_source, no_rc=False)
        no_rc_exe = compile_program(work, "loop_no_rc", loop_source, no_rc=True)

        for label, exe, cap in (
            ("loop reclaimed (cap 20000)", rc_exe, 20000),
            ("loop reclaimed (uncapped)", rc_exe, None),
            ("loop no reclamation", no_rc_exe, None),
        ):
            seconds, code, stats, _out = run_program(exe, cap=cap,
                                                     runs=args.runs)
            rows.append((label, seconds, code, stats))

        wide_rc = compile_program(work, "wide_rc", wide_source, no_rc=False)
        wide_no_rc = compile_program(work, "wide_no_rc", wide_source,
                                     no_rc=True)
        for label, exe in (
            (f"wide {args.wide_tree} reclaimed", wide_rc),
            (f"wide {args.wide_tree} no reclamation", wide_no_rc),
        ):
            seconds, code, stats, _out = run_program(exe, runs=args.runs)
            rows.append((label, seconds, code, stats))

        capped_no_rc = run_program(no_rc_exe, cap=20000, runs=1)
        capped_rc = run_program(rc_exe, cap=20000, runs=1)

    print(f"PR-17 arena reclamation benchmark "
          f"(Windows-style run, {args.runs} run median)")
    print(f"loop: {args.loop_tree}-node tree x 100 iterations; "
          f"wide: one {args.wide_tree}-node build/traverse/drop")
    print()
    header = (f"{'scenario':38s} {'run ms':>9s} {'exit':>4s} "
              f"{'peak rows':>10s} {'reclaims':>10s} {'reused':>10s} "
              f"{'rows(hw)':>10s} {'free@exit':>9s} {'live@exit':>9s}")
    print(header)
    print("-" * len(header))
    for label, seconds, code, stats in rows:
        live = stats["rows"] - stats["free"] - stats["dropped"]
        print(f"{label:38s} {seconds * 1000:9.1f} {code:4d} "
              f"{stats['peak']:10d} {stats['reclaims']:10d} "
              f"{stats['reused']:10d} {stats['rows']:10d} "
              f"{stats['free']:9d} {live:9d}")
    print()
    print("rows(hw) is the arena's high-water row count; free@exit are reclaimed")
    print("rows waiting in the free list, live@exit = rows(hw) - free - dropped.")
    print()
    loop = rows[0][3]
    baseline = rows[2][3]
    print(f"loop peak rows: reclaimed={loop['peak']} "
          f"no-reclamation={baseline['peak']} "
          f"ratio={baseline['peak'] / max(loop['peak'], 1):.0f}x")
    print(f"loop run time:  rc={rows[1][1] * 1000:.1f} ms "
          f"no-rc={rows[2][1] * 1000:.1f} ms")
    print(f"cap 20000: reclaimed exit={capped_rc[1]} "
          f"no-reclamation exit={capped_no_rc[1]} "
          f"(row limit exceeded expected for the baseline)")
    print()
    print("baseline (no reclamation) diagnostics: "
          + ("ADT arena row limit exceeded" if capped_no_rc[1] != 0
             else "unexpectedly succeeded"))
    wide = rows[3][3]
    print(f"wide drop: reclaims={wide['reclaims']} rows@exit={wide['rows']} "
          f"peak={wide['peak']} (peak is the live tree; reclaims drop it)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
