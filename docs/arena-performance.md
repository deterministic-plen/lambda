# Arena reclamation, performance, and PR-17 status

## Implemented

### 1. Reference-counted rows + free list

Arena `data` rows now carry a reference count (`rcs[]`), with `0` meaning a
free row:

- allocation pops a free row when available, otherwise bumps `count`;
- `lambda_arena_retain` / `lambda_arena_dec` / `lambda_arena_drop` manage
  refs; generated destructors release child rows iteratively through a
  thread-local worklist (no C-stack growth for deep values);
- a per-arena free list recycles rows; `free_head`, `free_count`, high-water,
  alloc/reclaim/reuse counters are exposed by `LAMBDA_ARENA_STATS`;
- `LAMBDA_ARENA_FRAME_LIMIT` (default 4 KiB) controls frame-limited reuse;
- locking: one lock per arena.  It is a no-op in the single-threaded runtime
  and an atomic spinlock under `LAMBDA_ATOMIC_RC`.  Atomic builds retire old
  `words`/`edges` buffers so stale readers cannot UAF across growth.

### 2. Safe owned-subset compiler insertion

Full Perceus ownership is not yet claimed.  The compiler instead proves a
conservative subset:

- arena ADTs are RC-safe when fields are scalars or other RC-safe arena ADTs;
  list/function/boxed fields keep the old leak-only path;
- a local binding is owned when it is initialized by a fresh constructor (or
  `if`/block/match of fresh values, or a call to a function whose
  greatest-fixpoint summary says it returns a fresh graph on every path);
- every use of an owned value must be borrow-safe: a non-tail call to a pure
  direct function that cannot return arena data/functions, or a constructor
  field (which retains);
- escaped, aliased, matched, captured, returned, or array/list-stored graphs
  are never freed;
- constructor fields retain borrowed values and move fresh ones; match
  extraction is borrowed; nullary constructors are immortal singletons;
- owned bindings are dropped at scope exit.  Shared graphs are retained and
  never double-freed.

### 3. Hard cap and scoped LIFO reset

- `LAMBDA_ARENA_MAX_ROWS` remains a hard row cap with a diagnosed runtime
  error.
- The cap lookup is cached once per process.  Previously it used `getenv()`
  per allocation and turned a 1M-node build from ~25 ms into seconds.
- Inline allocation fast path for constructors with up to four fields checks
  the free list/cap and writes a row directly; the runtime slow path handles
  growth, cap enforcement, and lock/atomic builds.
- Scoped LIFO reset remains for statically safe tail-recursive local data
  temporaries: marks at function entry, restore before direct tail calls.
  Drops run before the reset, and reset discards free-list entries at/above
  the mark.

### 4. Recursive-ADT benchmark outcome

`bench/adt_recursive_bench.lambda` (1,048,576-node arena tree, 10 traversals)
ran at ~1.3 s in this environment on the pre-fix cap runtime.  After the cached
cap lookup, free-list-aware inline allocation and the RC/free-list work it runs
at **~57 ms** on Windows (five runs, 55–58 ms).  The flat-array tree benchmark
is unchanged at ~237 ms; the remaining gap is array/traversal code, not arena
allocation.

## Benchmark evidence

`python tools/bench_arena_rc.py` (median of three runs, Windows):

```text
scenario                                  run ms  peak rows  reclaims  reused
loop reclaimed (cap 20000)                  ~12      2002     200000   198000
loop reclaimed (uncapped)                   ~11      2002     200000   198000
loop no reclamation                         ~13    200002          0        0
wide 1M reclaimed                           ~35   1000001    1000000        0
wide 1M no reclamation                      ~26   1000001          0        0
```

The loop peak drops from **200,002 to 2,002 rows** (100x) with reclamation,
and the same loop under `LAMBDA_ARENA_MAX_ROWS=20000` succeeds only with
reclamation.  Scoped reset (`tools/bench_arena_scope.py`) keeps a 100-iteration
build/sum loop at **1 row live**, 1M reclaims, peak 10,001 rows.

`tools/bench_arena.py` compares inline vs generic constructor allocation; its
medians are noisy (~1.0-1.3x at this scale).  The dominant measured win is the
cap-lookup fix (~100x).  `LAMBDA_NO_INLINE_ARENA=1` keeps the old path
available.

## Verified

- `pytest tests/test_arena_rc.py tests/test_arena_threads.py
  tests/test_arena_scope.py tests/test_arena_bound.py` → 13 passed.
  This covers bounded loop, free-list reuse, no-reclamation cap failure,
  shared-subtree retain, globals surviving graph drops, 200k-node iterative
  teardown, cross-arena fields, frame limit, atomic build, and an 8-thread
  runtime harness.
- Valgrind on the scoped-reclamation loop: clean.
- `LAMBDA_ARENA_STATS` now reports
  `arena rows: <count> peak=… allocs=… fresh=… reclaims=… reused=… free=… dropped=… limit=… frame_limit=…`.

## Remaining PR-17 limitations (honest TODO)

1. Ownership is a conservative subset.  Not reclaimed (safe leaks, as
   before): graphs passed directly as non-constructor call arguments, graphs
   returned through match arms/aliases, match subjects of owned values, arena
   data inside lists/generic arrays (RC-unsafe types excluded), and all
   escaped/shared data.
2. Accumulator-built chains (`mk n acc`) only free the root's direct
   references; per-level transient call arguments leak one reference.
   Owned-parameter/transient-argument reclamation is the next step.
3. `pmap` still rejects arena allocation inside workers
   (`check_pmap_function`); thread safety is verified at the runtime API level
   by the 8-thread harness, not through `pmap`.
4. Free lists are per-arena (each arena has a fixed row width, so this is
   equivalent to per-size-class here); no explicit `reuse` token is emitted.
5. No full Perceus verifier for arena row dup/drop yet; the boxed `%Value*`
   RC verifier does not cover arena handles.
