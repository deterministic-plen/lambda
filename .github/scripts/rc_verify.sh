#!/usr/bin/env bash
# Verify reference counting in the generated LLVM IR of a representative
# subset of programs (PR-16).  Both dup/drop forms are checked:
#   * the default inline fast path (rc-field GEP/load/icmp/add|sub/select/store
#     and the zero-test branch to the lambda_release_zero free block);
#   * the explicit lambda_retain / lambda_release calls produced by
#     LAMBDA_EXPLICIT_RC=1.
# Each program is compiled with --keep-ir and the kept .ll is checked by
# tools/rc_verifier.py.  The verifier fails the job only on a proven RC
# violation; constructs outside its supported fragment are reported as
# "unverified".
#
# Set RC_VERIFY_STRICT=1 to also fail on unverified constructs.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

sources=(
  tests/core/hello.lambda
  tests/core/hof.lambda
  tests/closures/fix.lambda
  tests/lists/lists.lambda
  tests/lists/listchurn.lambda
  tests/data/adt_tree.lambda
  tests/strings/str_bytes_codepoints.lambda
  tests/arrays/arrayf_basic.lambda
  tests/parallel/pmap_basic.lambda
)

verifier_args=()
if [[ "${RC_VERIFY_STRICT:-0}" == "1" ]]; then
  verifier_args+=(--strict)
fi

verify_pass() {
  local label="$1" prefix="$2"
  echo "== ${label} RC IR =="
  for src in "${sources[@]}"; do
    local name="${prefix}$(basename "$src" .lambda)"
    echo "-- verify: $src"
    "$python_bin" lambda.py "$src" -o "$workdir/$name" --keep-ir \
      --no-halt-warnings
    "$python_bin" tools/rc_verifier.py "$workdir/$name.ll" \
      ${verifier_args[@]+"${verifier_args[@]}"}
  done
}

unset LAMBDA_EXPLICIT_RC || true
verify_pass "default inline" "inline_"

export LAMBDA_EXPLICIT_RC=1
verify_pass "explicit" "explicit_"

echo "rc_verify: all ${#sources[@]} programs accepted in both RC forms"
