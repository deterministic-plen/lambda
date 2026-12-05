#!/usr/bin/env bash
# Mutant corpus for the halting analysis (PR-5..PR-9).
#
# Every mutant is a *genuinely non-terminating* program: an exit guard was
# deleted or its direction weakened so the recursion has no reachable exit for
# the shown initial argument.  The analysis is warning-only, so the gate is
# that compiling each mutant still emits a "may not halt" warning: a mutant
# that is silently accepted would be a false proof.
#
# The call arguments deliberately lie outside a proved precondition where the
# definition is only conditionally terminating (wrong_direction,
# equality_sentinel, no_exit): a *conditional* proof is not an unconditional
# one, and the call-site check must notice.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$root"
python_bin="${PYTHON:-python3}"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# Guard `p < 5` exits for small p but increments p after the guard fails:
# g(5) -> g(6) -> ... has no exit.  Terminates only under p <= 4.
cat >"$workdir/wrong_direction.lambda" <<'LAMBDA'
g → (λp. if (< p 5) then 0 else (g (+ p 1)))
(g 5)
LAMBDA

# Equality sentinel from the original false proof: `== 0` is not a decreasing
# exit from -1 (the value moves away from 0 forever).
cat >"$workdir/equality_sentinel.lambda" <<'LAMBDA'
down → (λn. if (== n 0) then 0 else (down (- n 1)))
(down -1)
LAMBDA

# Same shape with the step direction flipped: n == 0 never becomes true when
# starting above 0 and increasing.  Terminates only under n <= 0.
cat >"$workdir/no_exit.lambda" <<'LAMBDA'
loop → (λn. if (== n 0) then 0 else (loop (+ n 1)))
(loop 1)
LAMBDA

# Two guards, neither of which is reached in the failing direction.
cat >"$workdir/wrong_branch.lambda" <<'LAMBDA'
g → (λp. if (< p 5) then 0 else if (== p 5) then 0 else (g (+ p 1)))
(g 6)
LAMBDA

# Adjacent guards send the parameter in opposite directions: 0 -> 1 -> 0.
cat >"$workdir/insufficient_guard.lambda" <<'LAMBDA'
ping → (λn. if (> n 0) then (ping (- n 1)) else (ping (+ n 1)))
(ping 0)
LAMBDA

# The bound is recomputed from the changing parameter (`i < i+1` is always
# true), so there is no stable well-founded rank.
cat >"$workdir/unstable_bound.lambda" <<'LAMBDA'
up → (λi. let lim = (+ i 1) in if (< i lim) then (up (+ i 1)) else 0)
(up 0)
LAMBDA

# A `match` default arm is not a lower bound: -1 never matches 0.
cat >"$workdir/match_default_sentinel.lambda" <<'LAMBDA'
down → (λn. match n 0 → 0 | _ → (down (- n 1)))
(down -1)
LAMBDA

# PR-8: swapping two Tree parameters forever never consumes a subterm, so no
# size-change graph in the closure has a strict self-edge.
cat >"$workdir/permuting_no_descent.lambda" <<'LAMBDA'
data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)
f → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (f u t))
(f (Node 1 Leaf Leaf) Leaf)
LAMBDA

# PR-7/PR-8: a mutual cycle with no structural or numeric descent.
cat >"$workdir/mutual_cycle.lambda" <<'LAMBDA'
f → (λn: Int. (g n))
g → (λn: Int. (f n))
(f 0)
LAMBDA

for src in "$workdir"/*.lambda; do
  err="$workdir/$(basename "$src").err"
  if "$python_bin" lambda.py "$src" -o "$workdir/out" 2>"$err"; then :; fi
  if ! grep -q "may not halt" "$err"; then
    echo "halting mutant did not warn: $src" >&2
    cat "$err" >&2
    exit 1
  fi
done
echo "halting mutants: PASS"
