# Reference counting and explicit dup/drop mode

Lambda values carry a reference count.  The default compiler inlines the
common retain/release fast path and calls the runtime only when a count reaches
zero.  Parallel programs use `LAMBDA_ATOMIC_RC=1`, which makes every
retain/release atomic.

`LAMBDA_EXPLICIT_RC=1` emits every dup and drop as an explicit
`@lambda_retain` / `@lambda_release` call in the IR.  This is used by the
`explicit-rc` and `explicit-rc-valgrind` CI jobs to exercise the runtime's
dup/drop entry points directly; it is slower than the inline fast path and is
not the default.

The suite's `live=0` allocation statistic, Valgrind, ASan/UBSan, and the atomic
stress jobs are the current RC validation.  `tools/rc_verifier.py` adds static
IR checks for both the default inline fast path and the explicit dup/drop form
described below.

## RC IR verifier (`tools/rc_verifier.py`)

The compiler emits dup/drop in one of two forms:

* **default (inline RC)** -- each dup/drop is an inline reference-count field
  update: `getelementptr %Value ... i32 0, i32 1`, `load i32`, `icmp sgt`,
  `add`/`sub`, `select`, `store`; a drop also branches on the new count being
  zero to an `rc_free` block that calls `lambda_release_zero`.
* **explicit RC** -- `LAMBDA_EXPLICIT_RC=1`:

  ```
  call void @lambda_retain(%Value* %x)
  call void @lambda_release(%Value* %x)
  ```

`tools/rc_verifier.py` reads the kept `.ll` (build with `--keep-ir`) and
conservatively verifies RC safety for either form.  Inline fast-path patterns
are normalised to virtual retain/release events, so the same checks run for
both.  It never false-fails correct generated IR: constructs outside the
supported fragment are reported as **unverified**, not as violations.

```
python lambda.py FILE -o OUT --keep-ir                 # default inline RC
LAMBDA_EXPLICIT_RC=1 python lambda.py FILE -o OUT --keep-ir   # explicit RC
python tools/rc_verifier.py OUT.ll            # human-readable summary
python tools/rc_verifier.py OUT.ll --json     # machine-readable report
python tools/rc_verifier.py OUT.ll --strict   # unverified constructs also fail
```

Exit status: `0` no proven violation (verified, or clean-with-unverified),
`1` proven violation, `2` unreadable/unparseable IR, `3` only with `--strict`
when unverified constructs remain.  The JSON report has `status`
(`verified` / `clean-unverified` / `violation`), `ok`, lists of `violations`
and `unverified` findings (kind, message, function, block, line, instruction)
and per-module `stats` (explicit and inline retain/release counts, indirect
call/guard counts).

### What it checks

* **Dup/drop recognition.** Explicit `lambda_retain` / `lambda_release` calls
  are used directly.  The compiler's inline dup (rc-field GEP, load, `icmp
  sgt`, `add 1`, `select`, store) and inline drop (same with `sub 1`, plus
  the `icmp eq 0`/`and` zero test, the conditional branch and the `rc_free`
  block that calls `lambda_release_zero` on the same value) are matched
  exactly and rewritten as virtual dup/drop events; the free block is folded
  into the drop.
* **Operand shape.** Every dup/drop target has to be a `%Value*` SSA value,
  parameter or `%Value` global -- not `null`, `undef`, a constant expression,
  or a value of another type (including a `%Value*` *slot* such as a
  function's mutable global, whose address is not a `%Value*`).
* **Double drop / release after last reference.** A basic-block CFG is built
  from the IR and walked with a refcount-style must/may analysis.  Owned boxed
  parameters and captures (`%capN`/`%parN` without `nocapture`/`readonly`)
  enter with one reference; a value produced by a `%Value*`-returning call or
  loaded from a `%Value*` slot starts with one tracked reference.  A dup/drop
  reached with zero tracked references on any provable path is a violation.
  Merge points union the possible counts, so an arm that dropped the value and
  a later release after the merge are caught; loops iterate to a fixpoint so a
  release in a later iteration is caught (counts saturate at 4 so the loop
  lattice stays finite and saturation never invents a zero).
* **Return after drop.** `ret %Value*` of a value whose last tracked reference
  was released is a violation: the caller would receive a dangling value.
* **Closure guards.** A `lambda_check_function(%Value* C)` is verified when it
  dominates an indirect call whose callee pointer is loaded from the code field
  of `C`; otherwise the guard is reported as `unverified`.  An indirect call
  with no recognised guard is `unverified` as well.
* **Null closures.** `lambda_check_function(%Value* null)`; `null` passed for
  an internal function parameter the callee uses as a closure; and `null`
  passed to a known higher-order runtime primitive (the `map`/`pmap` family)
  are violations.

### Supported fragment

Both dup/drop forms: explicit `lambda_retain`/`lambda_release` calls and the
default inline fast-path patterns emitted by the compiler.  Straight-line code
and basic blocks connected by `br`, `switch`, `ret` and `unreachable`; loops;
`%Value*` `phi` nodes whose inputs are tracked; direct and indirect calls;
literal-condition branches (only the feasible edge is followed); the
compiler's ownership conventions for boxed parameters, captures and
`%Value*`-returning calls.  IR with no RC calls/patterns at all (e.g. fully
constant-folded `hello`, arena-only `adt_tree`) verifies trivially.  Explicit
and default builds made with `--dynamic` are checked the same way as typed
builds; `LAMBDA_ATOMIC_RC=1` builds emit the explicit call form and are checked
by the explicit path.

### Not supported (reported as unverified, never as a failure)

* An inline fast-path pattern that does not match the compiler's exact shape is
  reported as `inline-rc-unrecognised`; the ownership analysis is then skipped
  for that whole function, so an unrecognised pattern can never false-fail.
* Calls are not modelled as consuming their arguments, and distinct SSA names
  are not assumed to be disjoint or aliased.  Both choices can only hide a
  bug, never invent one.
* A `%Value*` `phi` with an input the analysis cannot track, and an indirect
  call whose closure cannot be traced to a guarded object, are `unverified`.
* Functions containing an unsupported terminator (`invoke`, `indirectbr`, ...)
  are skipped and reported as `unsupported-function`.
* Per-function exit balance (leaks), the linear/borrow discipline (`&` /
  `linear`), atomic mode, and the 2.4 use-after-consume rules are not checked
  here; those belong to the type checker and the linear-ownership work.
* Retaining a borrowed (`nocapture readonly`) parameter is accepted: generated
  IR may retain a borrowed value to hand ownership to a consuming callee.  The
  borrowed reference itself starts at zero tracked references, so releasing it
  without such a retain is still caught.
* Ownership balance is only proven up to the abstract counts above; a value
  whose ownership is not tracked is reported as `untracked-release`, not
  failed.

### Tests and CI

* `tests/test_rc_verifier.py` compiles a representative set (hello, hof, a
  closure program, list/listchurn and data programs) with the default inline
  RC **and** with `LAMBDA_EXPLICIT_RC=1`, asserts the verifier accepts the
  generated IR, and asserts handcrafted negative IR is rejected (explicit
  double release, inline-pattern double release, release dead on one branch,
  explicit null closure, unguarded indirect call reported as unverified,
  `--json` report shape).
* `.github/scripts/rc_verify.sh` compiles a nine-program subset in both RC
  forms and runs the verifier on each kept `.ll`; set `RC_VERIFY_STRICT=1` to
  also fail on unverified constructs.




## Arena row RC (PR-17)

Arena `data` handles are a separate RC domain from boxed `%Value*`:

- arena rows carry `rcs[]`; `0` is free, positive is live;
- generated `@lambda_adt_free_<Type>` destructors release child rows
  iteratively through a thread-local worklist;
- allocation reuses a per-arena free-list row or bumps; `LAMBDA_ARENA_STATS`
  reports allocs/reclaims/reused/peak/free/dropped;
- ownership insertion is conservative: only fresh local graphs whose uses are
  borrow-safe are dropped; escaped/shared/list/boxed-field graphs are retained
  or left to the hard cap;
- the per-arena lock is a no-op in single-threaded mode and an atomic spinlock
  under `LAMBDA_ATOMIC_RC`; atomic builds retire old buffers rather than free
  them while readers may hold stale pointers;
- `tools/rc_verifier.py` covers boxed `%Value*` RC; arena-handle dup/drop
  verification is still a documented TODO.
