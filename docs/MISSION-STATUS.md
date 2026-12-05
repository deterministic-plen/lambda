# Mission status — current working tree

This is the **authoritative current-status snapshot** for the repository.  Start
at [`STATUS.md`](STATUS.md) for the status entry point, and see
[`P2-DEFERRED.md`](P2-DEFERRED.md) for the written reasons behind every
remaining limit.  Historical review/audit logs are archived under
[`archive/`](archive/README.md) and are not current status.

Baseline: the current repository `HEAD` at the start of the mission, per user
instruction; the historical `7341aa7` baseline in Mission.md was not checked
out.  Work is in the working tree only — no commits or branches.

## P0/P1 status

P0/P1 gates remain met.  Main landed areas:

- PR-1 R1/R2 fixes and typed/dynamic/allow-dynamic modes.
- PR-2 worker alternate stacks, release-worklist cleanup, GUI overflow checks.
- PR-3 generic `data`, unannotated match inference, generic accessors.
- PR-5/6 path-sensitive guards, stable bounded ranks, no-wrap checks.
- PR-11 lazy codepoint index (ratified permanent design; width-class storage rejected under T1.5).
- PR-13 CI hardening (dynamic suite blocking, atomic/rawloop/UBSan/Valgrind/
  RC/HOF/halting/string jobs).
- PR-14 function annotations, defunctionalization/tag verifiers, HOF
  differential (documented closure-ABI deviation).
- PR-15 typed linear-array analysis (documented carve-outs).
- PR-16 explicit/inline RC verifier, atomic/Valgrind coverage.

## P2 status

### PR-4 — landed

Pruner scans are linear; `tools/bench_pruner.py` reports N=800/1600 around
0.006 s / 0.011 s (ratio ~2x).

### PR-7 — restricted summaries landed

Per-SCC symbolic summaries cover cursor `Int` vs constants/length atoms, with
greatest-fixpoint verification and caller-side projected-call facts.  Callers
only count unconditionally proved callees; otherwise they are suppressed to one
root-cause warning.  `Workspace/elves.lambda` gives zero halting warnings and
`--explain-halting` shows `compute_password` using the `read_signed_no`
summary.  Remaining: general difference-constraint domains and mutual-SCC
summaries.

### PR-8 — size-change graphs landed (structural domain)

Per-call matrices (EQ/STRICT for ADT pattern children and non-empty list tails),
composition closure, and the idempotent-graph strict-self-edge criterion are
integrated per SCC.  Match/list/mutual/permuting structural recursion is
covered.  Remaining: integer ranks feeding strict graph edges, and the 4,000
graph closure cap falls back to warning.

### PR-9 — preconditions + witnesses landed

Three outcomes are reported: proved, proved under a checked one-sided integer
precondition, and may not halt.  Warnings name the violating call site and
argument and add a bounded replay-confirmed recurrent-state witness when
available; `--explain-halting` distinguishes the outcomes.  Remaining: general
recurrent-set search, relational/two-sided and mutual-SCC preconditions,
float/HOF/non-tail witnesses.

### PR-10 — landed

F6 prints data constructor/fields recursively in typed and boxed modes; AOT
no-output notice; built-in-redefinition warning is a suspicious-stderr marker;
C7 raw-loop verdict recorded.

### PR-12 — landed

`lib/read-result.lambda`: `ReadOk`/`ReadEof`/`ReadErr`, `read-byte`,
`read-codepoint`, `read-line-result`, `read-file-result`, `file-exists?`;
non-exhaustive matches rejected; EOF reader proved by the string-index boundary
summary.

### PR-17 — reference-counted arena/free list landed for a safe subset

- Arena rows carry refcounts; per-arena free list; frame limit; iterative
  generated destructors; per-arena lock (atomic under `LAMBDA_ATOMIC_RC`).
- Conservative owned-local-graph compiler analysis inserts drops and retains;
  shared/escaped/list-field graphs are never freed.
- Inline constructor fast path and cached row cap; scoped LIFO reset also
  remains.
- Measured `tools/bench_arena_rc.py`: build/drop loop peak rows 200,002 →
  2,002 (100x); cap 20,000 succeeds only with reclamation; 1M-node tree drops
  1M rows; 8-thread runtime harness recycles 32k allocs with peak ≤16 rows.
- Remaining: owned parameters/transient arguments, `pmap` arena allocation,
  cross-thread arena sharing during growth, explicit reuse tokens, full
  arena-RC verifier.  See [arena-performance.md](arena-performance.md).

### Deferred P2 with written reasons

See [P2-DEFERRED.md](P2-DEFERRED.md) for the restricted-summary, size-change,
precondition/witness and PR-17 ownership limits.

## Verification at current state

- Typed Lambda suite: **344/344** Windows and Linux.
- Dynamic suite: **344/344** Windows and Linux.
- Root pytest: **114 passed, 3 skipped** on Windows.
- Pi suite: **47 passed**.
- Shipped examples: **38/38**.
- Halting unit/e2e tests: **42 passed**; mutant corpus **PASS** (9 correct
  mutants warn); audit **378 units / 57 warned units / 37 distinct**.
- Arena: **13** focused pytest tests; arena reclaim smoke **25/25 data**;
  Valgrind P1 subset **13 programs PASS**; atomic **11/11**; UBSan **PASS**;
  raw-loop **48/48**; RC verify **9 programs in both RC forms**; explicit-RC
  smoke **30/30**.
- Benchmarks: pruner ~2x linear; arena reclaim 100x peak-row reduction; scoped
  loop 1M reclaims at peak 10,001 rows; inline-vs-generic allocation medians
  are noisy (~1.0–1.3x) and are reported honestly.

## Known deviations / limits

- PR-11's lazy codepoint index is the ratified permanent design; width-class storage is intentionally not implemented.
- PR-14 retains the closure ABI instead of a tagged dispatcher; verifiers and
  the differential cover correctness.
- PR-15 is an analysis pass with documented bigint/vector carve-outs.
- PR-16 verifier models boxed RC, not aliasing/leaks or arena handles.
- PR-7/8/9/17 each have the restricted-domain limits listed above and in
  [P2-DEFERRED.md](P2-DEFERRED.md).  No false proofs are claimed.

Detailed focused documents:

- [arena-performance.md](arena-performance.md)
- [P2-DEFERRED.md](P2-DEFERRED.md)
- [read-result.md](read-result.md)
- [strings.md](strings.md)
- [linearity.md](linearity.md)
- [rc.md](rc.md)
- [defunctionalization.md](defunctionalization.md)
