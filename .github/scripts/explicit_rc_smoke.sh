#!/usr/bin/env bash
# Exercise the explicit dup/drop IR mode on a representative subset.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
export LAMBDA_EXPLICIT_RC=1
"$python_bin" run_tests.py tests/core tests/arrays/arrayf_basic.lambda \
  tests/arrays/array_clone.lambda tests/lists/listchurn.lambda \
  tests/closures/fix.lambda tests/data/adt_tree.lambda \
  tests/strings/str_bytes_codepoints.lambda tests/parallel/pmap_basic.lambda
