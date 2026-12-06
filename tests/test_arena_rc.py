"""PR-17: reference-counted arena rows, free-list reuse and bounded peak.

The arena used to be an append-only bump store.  This suite pins the completed
behaviour:

* rows carry a reference count and are recycled through a per-arena free list;
* generated destructors drop provably owned, non-escaping local ``data`` graphs
  (iteratively, so large values do not overflow the C stack);
* a build/drop loop runs with a bounded row high-water mark, while the same
  program compiled with ``LAMBDA_NO_ARENA_RC=1`` exceeds the row cap;
* data shared with a global or through another graph is retained, never freed
  while a reference remains;
* ``LAMBDA_ARENA_FRAME_LIMIT`` and the atomic-RC build still work.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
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

# A tail loop that carries a live `keep` tree: the LIFO scope reset cannot be
# used (arena data appears in the tail-call arguments), so this program is
# bounded only by the refcounted arena reclamation.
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

# The same tree is reachable through two fields of a new constructor.  The
# constructor must retain it twice; dropping the container must not free it
# while its own binding still uses it.
SHARE_SOURCE = f"""data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

""" + BUILD + TSUM + f"""
share {ARROW} ({LAMBDA}n: Int.
  s {ARROW} (build 12)
  u {ARROW} (Node 99 s s)
  v {ARROW} (tsum u)
  (== v (+ 99 (+ (tsum s) (tsum s)))))

(share 0)
"""

# `shared` is a program-lifetime global.  Each `mix` call stores it in a fresh
# node (retaining it), drops that graph, then reads the global again.
GLOBAL_SOURCE = f"""data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

build {ARROW} ({LAMBDA}n: Int.
  if (<= n 0) then Leaf
  else l {ARROW} (/ (- n 1) 2) (Node n (build l) (build l)))

tsum {ARROW} ({LAMBDA}t: Tree. match t with Leaf: 0, Node v l r: (+ v (+ (tsum l) (tsum r))))

shared {ARROW} (build 6)

mix {ARROW} ({LAMBDA}n: Int.
  t {ARROW} (Node n shared Leaf)
  s {ARROW} (tsum t)
  s)

loop {ARROW} ({LAMBDA}k: Int acc: Int.
  if (== k 0) then acc
  else s {ARROW} (mix k) (loop (- k 1) (+ acc s)))

(== (loop 500 0) 130250)
"""

WIDE_SOURCE = """data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

""" + BUILD + TSUM + f"""
run {ARROW} ({LAMBDA}n: Int.
  t {ARROW} (build n)
  s {ARROW} (tsum t)
  (== s s))

(run 200000)
"""

# Two arena data types where one constructor field lives in the other type's
# arena: the destructor must free the child row in the child arena.
CROSS_SOURCE = f"""data B = B0 | B1 (value: Int)
data A = A0 | A1 (b: B, value: Int)

mkb {ARROW} ({LAMBDA}n: Int. (B1 n))
mka {ARROW} ({LAMBDA}n: Int. (A1 (mkb n) n))

sumb {ARROW} ({LAMBDA}b: B. match b with B0: 0, B1 v: v)
suma {ARROW} ({LAMBDA}a: A. match a with A0: 0, A1 b v: (+ v (sumb b)))

run {ARROW} ({LAMBDA}n: Int.
  a {ARROW} (mka n)
  s {ARROW} (suma a)
  s)

(run 5)
"""

DEEP_SOURCE = f"""data Chain = Nil | Link (value: Int, next: Chain)

mk {ARROW} ({LAMBDA}n: Int acc: Chain.
  if (== n 0) then (Link 0 acc)
  else (mk (- n 1) (Link n acc)))

clen {ARROW} ({LAMBDA}c: Chain acc: Int.
  match c with Nil: acc, Link v rest: (clen rest (+ acc 1)))

run {ARROW} ({LAMBDA}n: Int.
  c {ARROW} (mk n Nil)
  s {ARROW} (clen c 0)
  s)

(run 200000)
"""

PMAP_SOURCE = """data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

""" + BUILD + TSUM + f"""
shared {ARROW} (build 1000)
worker {ARROW} ({LAMBDA}i: Int. (tsum shared))
xs {ARROW} (arrayi-pmap worker 2000)
(arrayi-get xs 1999)
"""

STAT_RE = re.compile(
    r"arena rows: (\d+) peak=(\d+) allocs=(\d+) fresh=(\d+) "
    r"reclaims=(\d+) reused=(\d+) free=(\d+) dropped=(\d+)")
STAT_KEYS = ("rows", "peak", "allocs", "fresh", "reclaims", "reused",
             "free", "dropped")


def compile_program(tmp_path: Path, name: str, source: str,
                    env_extra: dict | None = None,
                    flags: tuple[str, ...] = ()) -> Path:
    src = tmp_path / f"{name}.lambda"
    src.write_text(source, encoding="utf-8")
    exe = tmp_path / name
    env = dict(os.environ)
    env.pop("LAMBDA_NO_ARENA_RC", None)
    env.pop("LAMBDA_NO_ARENA_SCOPE", None)
    env.pop("LAMBDA_ATOMIC_RC", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings", *flags],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=180)
    assert proc.returncode == 0, proc.stderr
    return exe


def run_program(exe: Path, env_extra: dict | None = None,
                timeout: int = 180) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("LAMBDA_ARENA_MAX_ROWS", None)
    env.pop("LAMBDA_ARENA_FRAME_LIMIT", None)
    env.pop("LAMBDA_ARENA_STATS", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([str(exe)], cwd=ROOT, capture_output=True, text=True,
                          env=env, timeout=timeout)


def arena_stats(stderr: str) -> dict:
    totals = {key: 0 for key in STAT_KEYS}
    matches = list(STAT_RE.finditer(stderr))
    assert matches, f"no arena stats in stderr: {stderr!r}"
    for match in matches:
        for index, key in enumerate(STAT_KEYS):
            totals[key] += int(match.group(index + 1))
    return totals


def test_rc_reclaims_build_drop_loop_under_cap(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "loop", LOOP_SOURCE)
    run = run_program(exe, {"LAMBDA_ARENA_MAX_ROWS": "20000",
                            "LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "1996400"
    stats = arena_stats(run.stderr)
    # 100 iterations x ~2000 fresh rows, recycled through the free list: the
    # row high-water mark stays just above one iteration's live graph.
    assert stats["peak"] <= 20000, stats
    assert stats["peak"] < 2200, stats
    assert stats["reclaims"] >= 150000, stats
    assert stats["reused"] >= 100000, stats
    # Dropped rows are recycled, not leaked: few rows remain at exit.
    assert stats["free"] <= 2500, stats


def test_without_rc_reclamation_the_cap_is_hit(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "loop_no_rc", LOOP_SOURCE,
                          {"LAMBDA_NO_ARENA_RC": "1"})
    run = run_program(exe, {"LAMBDA_ARENA_MAX_ROWS": "20000"})
    assert run.returncode != 0
    assert "ADT arena row limit exceeded" in run.stderr
    assert "LAMBDA_ARENA_MAX_ROWS" in run.stderr


def test_shared_subtree_is_retained_and_never_double_freed(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "share", SHARE_SOURCE)
    run = run_program(exe, {"LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "true"
    stats = arena_stats(run.stderr)
    # The dropped container and the shared tree are both reclaimed exactly
    # once; a missing retain would trip the runtime's double-release check.
    assert stats["reclaims"] >= 13, stats
    assert stats["free"] >= 1, stats


def test_global_data_survives_graph_drops(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "global_shared", GLOBAL_SOURCE)
    run = run_program(exe, {"LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "true"
    stats = arena_stats(run.stderr)
    assert stats["reclaims"] >= 500, stats


def test_large_tree_is_torn_down_iteratively(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "wide", WIDE_SOURCE)
    run = run_program(exe, {"LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "true"
    stats = arena_stats(run.stderr)
    assert stats["reclaims"] >= 190000, stats


def test_cross_arena_fields_reclaim_in_child_arena(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "cross", CROSS_SOURCE)
    run = run_program(exe, {"LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "10"
    stats = arena_stats(run.stderr)
    # One row reclaimed in arena A and one in arena B; freeing the child with
    # the parent's arena pointer would fail/corrupt instead.
    assert stats["reclaims"] == 2, stats


def test_deep_chain_drop_does_not_crash(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "deep", DEEP_SOURCE)
    run = run_program(exe)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "200001"


def test_frame_limit_disables_recycling(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "loop_frame", LOOP_SOURCE)
    # Rows in this program are (3 + 2) * 8 = 40 bytes; a smaller frame limit
    # makes reclamation count the rows but refuse to recycle them, so the cap
    # is hit even though the graph is dropped.
    run = run_program(exe, {"LAMBDA_ARENA_MAX_ROWS": "20000",
                            "LAMBDA_ARENA_FRAME_LIMIT": "8"})
    assert run.returncode != 0
    assert "ADT arena row limit exceeded" in run.stderr


def test_atomic_rc_build_reclaims_under_cap(tmp_path: Path) -> None:
    exe = compile_program(tmp_path, "loop_atomic", LOOP_SOURCE,
                          {"LAMBDA_ATOMIC_RC": "1"})
    run = run_program(exe, {"LAMBDA_ARENA_MAX_ROWS": "20000",
                            "LAMBDA_ARENA_STATS": "1"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "1996400"
    stats = arena_stats(run.stderr)
    assert stats["peak"] < 2200, stats
    assert stats["reclaims"] >= 150000, stats


def test_pmap_workers_read_shared_arena_safely(tmp_path: Path) -> None:
    # Programs using pmap are compiled in the atomic-RC variant.  The workers
    # only read an arena data graph (the front end still rejects arena
    # allocation inside pmap), which exercises the atomic words-pointer loads.
    exe = compile_program(tmp_path, "pmap_read", PMAP_SOURCE)
    serial = run_program(exe, {"LAMBDA_THREADS": "1"})
    assert serial.returncode == 0, serial.stderr
    parallel = run_program(exe, {"LAMBDA_THREADS": "8"})
    assert parallel.returncode == 0, parallel.stderr
    assert parallel.stdout.strip() == serial.stdout.strip() == "8987"


MUTUAL_UNSAFE_SOURCE = f"""data A = A0 | A1 (b: B, label: String)
data B = B0 | B1 (a: A)

mkb {ARROW} ({LAMBDA}n: Int. (B1 (A1 B0 "ok")))
run {ARROW} ({LAMBDA}n: Int.
  b {ARROW} (mkb n)
  match b with B0: 0, B1 a: match a with A0: 0, A1 _ s: (str-len s))

(run 1)
"""

RECORD_ESCAPE_SOURCE = f"""data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)
type Wrap = {{ tree: Tree, extra: Int }}

wrap {ARROW} ({LAMBDA}t: Tree. {{ tree: t, extra: 7 }})
unwrap_sum {ARROW} ({LAMBDA}w: Wrap.
  match w.tree with Leaf: w.extra, Node v _ _: (+ v w.extra))

run {ARROW} ({LAMBDA}n: Int.
  t {ARROW} (Node n Leaf Leaf)
  w {ARROW} (wrap t)
  (unwrap_sum w))

(run 35)
"""


def test_mutually_recursive_unsafe_adt_does_not_mark_partner_rc_safe(
        tmp_path: Path) -> None:
    exe = compile_program(MUTUAL_UNSAFE_SOURCE, tmp_path / "mutual_unsafe")
    res = run_program(exe, {"LAMBDA_ARENA_STATS": "1"})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "2"


def test_record_wrapping_arena_row_prevents_premature_drop(
        tmp_path: Path) -> None:
    exe = compile_program(RECORD_ESCAPE_SOURCE, tmp_path / "record_escape")
    res = run_program(exe)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "42"
