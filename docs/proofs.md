# Lambda-only proof assistant

There is **no Python proof checker** in this repository.  The proof assistant
and its corpus are ordinary Lambda code:

- [`lib/proof.lambda`](../lib/proof.lambda) — the assistant.
- [`proofs/proofs.lambda`](../proofs/proofs.lambda) — the checked corpus and
  final Boolean result.

The Lambda driver is only the host/compiler, exactly as it is for any other
Lambda program:

```sh
python lambda.py proofs/proofs.lambda -o proofs/proofs --no-halt-warnings
./proofs/proofs          # true
```

## Propositional logic

Propositions are a tagged union:

```lambda
data Prop =
  PTrue
| PFalse
| PVar (name: Int)
| PAnd (lhs: Prop, rhs: Prop)
| POr (lhs: Prop, rhs: Prop)
| PImp (lhs: Prop, rhs: Prop)
| PNot (value: Prop)
```

`prop-tautology` decides propositions by exhaustive truth tables over four
variables (16 assignments).  The corpus checks:

- `A → A`
- `A → (B → A)`
- `(A ∧ B) → A`
- `A → (A ∨ B)`
- `¬(A ∧ ¬A)`
- `(A → B) → (¬B → ¬A)`
- `A ∨ ¬A`
- `⊥ → ⊤` (represented by `PImp PFalse PTrue`)

This is a decision procedure, not a proof-term checker; it demonstrates that
the ordinary Lambda tagged-union and pattern-match machinery can host a
propositional logic checker.

## Peano arithmetic

`Nat` is a recursive tagged union (`Z | S pred`).  `nat-add`, `nat-mul` and
`nat-eq` are structural recursion over that union.  The corpus validates the
Peano laws over a finite range (0 through 10, and triples through 6):

- `n + 0 = n`, `0 + n = n`
- `n * 1 = n`, `n * 0 = 0`
- `a + b = b + a`
- `(a + b) + c = a + (b + c)`
- `a * (b + c) = (a * b) + (a * c)`
- concrete arithmetic: `2 + 2 = 4`, `3 * 4 = 12`

This is **finite-sample validation**, not a formal induction proof of the
universal Peano statements; a full induction proof checker is future work.
It is enough to exercise recursive tagged unions, arithmetic recursion and the
type checker’s handling of recursive data.

## Other checks

The same corpus also checks borrow reads, `clone` independence, tagged-union
payload/`None` handling, nominal `Token` fields and world snapshots.  Negative
soundness cases (borrow return, non-exhaustive and duplicate match arms) are
Lambda sources in [`tests/proofs/`](../tests/proofs/) and compile-fail through
`run_tests.py`; there is no `assert`-contract layer.
