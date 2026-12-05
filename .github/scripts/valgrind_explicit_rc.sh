#!/usr/bin/env bash
# Explicit dup/drop IR + Valgrind smoke: catches a broken RC call pair.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
export LAMBDA_EXPLICIT_RC=1
for src in tests/core/hof.lambda tests/arrays/array_clone.lambda \
           tests/lists/listchurn.lambda tests/parallel/pmap_basic.lambda; do
  name="$(basename "$src" .lambda)"
  "$python_bin" lambda.py "$src" -o "$workdir/$name"
  LAMBDA_STATS=1 valgrind --quiet --error-exitcode=99 --leak-check=no \
    "$workdir/$name" >/dev/null 2>"$workdir/$name.err"
  if ! grep -q 'live=0' "$workdir/$name.err"; then
    echo "explicit-RC valgrind smoke: missing live=0 for $src" >&2
    cat "$workdir/$name.err" >&2
    exit 1
  fi
done
echo "explicit-RC valgrind smoke: PASS"
