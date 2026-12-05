# P2 deferrals and hard limits

This file records where the P2 work stands and which pieces remain.  The
Mission definition-of-done allows P2 items to be merged or explicitly deferred
with a written reason and a tracking key.  No deferral hides a known false
proof or a silent failure: analyses warn, or the runtime reports a bounded
failure.

## P2-DEFER-1 — PR-7 full function summaries

**Landed:** restricted per-SCC summaries for the `compute_password`/reader
shape: a lazy symbolic evaluator over cursor `Int` parameters vs constants and
length atoms, ≤12 rules/≤48 paths, greatest-fixpoint verification, and
caller-side constraint facts for projected call results.  Callers only count a
summary when the callee is unconditionally proved; otherwise the caller is
suppressed, giving one root-cause warning instead of a cascade.
`Workspace/elves.lambda` now reports zero halting warnings under
`--explain-halting`.

**Remaining:** general difference-constraint domains (`x - y <= c`) and
mutual-SCC summaries.  Restricted summaries are conservative and warn when the
fragment is unsupported.

## P2-DEFER-2 — PR-8 size-change graphs

**Landed:** per-call size-change matrices (EQ/STRICT for ADT pattern children
and non-empty list tails), composition closure to a fixed point, and the
idempotent-graph strict-self-edge criterion, integrated per SCC.  Structural
match/list/mutual/permuting recursion is covered by tests; guard-deletion
mutants still warn.

**Remaining:** integer ranks do not yet feed strict edges into the graph
closure, so integer-only mutual recursion still relies on the numeric
fallback/preconditions.  Closure is capped at 4,000 graphs; beyond that the
analysis warns.

## P2-DEFER-3 — PR-9 preconditions and witnesses

**Landed:** three outcomes (`proved`, `proved under precondition ...`,
`may not halt`); one-sided integer preconditions on single-function SCCs,
checked at every visible direct call site; `--explain-halting` distinguishes
them; warnings name the violating call site/argument and add a bounded concrete
recurrent-state witness when replay confirms it.  Nine genuinely
non-terminating mutant programs still warn.

**Remaining:** general recurrent-set search, two-sided/relational
preconditions, mutual-SCC preconditions, and witnesses for float/HOF/non-tail
loops.  A conditionally proved function used as a value refuses the
conditional proof and warns.

## P2-DEFER-4 — PR-17 full Perceus reuse

**Landed:** arena row refcounts, per-arena free lists, iterative generated
destructors, a conservative owned-local-graph compiler subset, inline
allocation, the hard cap, scoped LIFO reset, an 8-thread atomic runtime
harness, and measured peak-row reduction (100x on the build/drop loop).

**Remaining:** owned parameters and transient-argument reclamation (so
accumulator-built chains reclaim every level), `pmap` arena allocation,
cross-thread sharing during arena growth, per-size-class framing beyond the
one-arena-per-width equivalence, explicit `reuse` tokens, and a full Perceus
verifier for arena handles.  See [arena-performance.md](arena-performance.md).
