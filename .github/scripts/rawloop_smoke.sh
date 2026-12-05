#!/usr/bin/env bash
# Exercise the raw-loop pmap lowering on the array tests that support it.
# vec2_rotate/vec2_array_annotation currently hit the raw-loop capture
# limitation and are excluded here; they are covered by the normal suite.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
files=()
for f in tests/arrays/*.lambda; do
  base="$(basename "$f" .lambda)"
  case "$base" in vec2_rotate|vec2_array_annotation) continue;; esac
  files+=("$f")
done
LAMBDA_RAWLOOP=1 "$python_bin" run_tests.py "${files[@]}"
