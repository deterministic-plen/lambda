#!/usr/bin/env bash
# PR-17 arena reclamation gate: reference-counted rows, per-arena free list,
# bounded peak memory on a build/drop loop, and no false frees for shared or
# global data.
#
#   * tests/test_arena_rc.py    -- new refcount/free-list/bounded-peak tests
#   * tests/test_arena_scope.py -- existing LIFO scope-reset behaviour
#   * tests/test_arena_bound.py -- hard cap diagnostic with no reclamation
#   * tests/data                -- typed suite group with arena fixtures
#
# Set ARENA_BENCH=1 to also run tools/bench_arena_rc.py and print the
# rows/peak/time before/after table.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"

echo "== arena reclamation pytest =="
"$python_bin" -m pytest -q \
  tests/test_arena_rc.py \
  tests/test_arena_scope.py \
  tests/test_arena_bound.py \
  tests/test_arena_threads.py

echo "== typed data suite =="
"$python_bin" run_tests.py data

if [[ "${ARENA_BENCH:-0}" == "1" ]]; then
  echo "== arena reclamation benchmark =="
  "$python_bin" tools/bench_arena_rc.py
fi

echo "arena reclaim gate: OK"
