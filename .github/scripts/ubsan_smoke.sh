#!/usr/bin/env bash
# Runtime UBSan subset: trap undefined behavior in emitted runtime + generated C.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
export LAMBDA_CFLAGS="-fsanitize=undefined -fno-sanitize-recover=undefined"
for src in tests/core/hello.lambda tests/arrays/arrayf_basic.lambda \
           tests/lists/listchurn.lambda tests/strings/str_bytes_codepoints.lambda \
           tests/data/adt_tree.lambda; do
  name="$(basename "$src" .lambda)"
  "$python_bin" lambda.py "$src" -o "$workdir/$name"
  "$workdir/$name" >/dev/null
done
echo "ubsan smoke: PASS"
