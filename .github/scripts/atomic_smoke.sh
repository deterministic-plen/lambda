#!/usr/bin/env bash
# Force the atomic-RC runtime even for programs that do not use pmap.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
LAMBDA_ATOMIC_RC=1 "$python_bin" run_tests.py tests/parallel
