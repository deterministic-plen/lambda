# Typed-mode linear array discipline

Lambda's typed mode treats flat mutable arrays (`ArrayF`, `ArrayI`, `ArrayB`)
as **single-owner handles**.  `arrayf-set`, `arrayi-set` and `arrayb-set`
consume their first argument and return the same buffer, now owned by the
result.  The compiler already rejects the simplest case (a direct destructive
update of a parameter followed by a use of that parameter); `semantics.
check_linearity` extends that to the PR-15 rule set below.

This is a **static analysis pass**, not a Koka-style linear type system: it
runs after type inference, before code generation, in typed mode only, and it
does not insert `dup`/`drop` or change ownership in the IR.  It reports the
first violation as a compile-time type error.

## Ownership model

* A **consuming position** is position 0 of `arrayf-set`/`arrayi-set`/
  `arrayb-set`, a parameter that the interprocedural ownership fixpoint marks
  as consumed, or the first parameter of an immediately applied lambda whose
  body consumes it.
* A **parameter is consumed** by a function when its body passes it to a
  consuming position (of a primitive or another function), or returns it from
  the function (the caller gives up ownership).  This is a fixpoint over the
  call graph, so **recursive and mutually recursive functions are analysed**
  (Tarjan SCCs of the direct-call graph); recursive bigint/vector helpers are
  no longer skipped.
* Consumption is **committed at statement boundaries** inside a function body.
  Reads in later arguments of the same expression are tolerated (the buffer is
  still alive); a *second consume* in the same expression is rejected.  This
  matches the existing vector/bigint code, which reads a length or capacity
  while building an updated handle.
* `if`/`match` branches start from independent copies of the incoming state;
  the state after the branch is the union of what each branch may have
  consumed.  There is no path-feasibility reasoning, so a value consumed in
  any branch cannot be read after the branch even on a path that did not
  consume it.

## Rejected in typed mode

1. **Use after consume (2.4).**  Reading a handle after it was consumed by a
   destructive update or by a call that takes ownership:

   ```lambda
   f → (λa.
     b → (arrayi-set a 0 1)
     (arrayi-get a 0))          ; error: 'a' was consumed ...
   ```

2. **Alias binding (C9).**  A bare bind of a mutable array to a second name:
   `g → a` is rejected; `g → (arrayi-clone a)` is the explicit separate
   handle.

3. **Same handle twice in one call (C9).**  Passing one handle to a consuming
   position and another argument of the same call is rejected outside
   recursive function groups, as is consuming the same handle twice:

   ```lambda
   h → (λx y. (arrayi-get (arrayi-set x 0 1) 0))
   f → (λa. (h a a))           ; error: consumed more than once in one call
   ```

4. **Use of a local handle after a user function consumes it.**  The
   ownership fixpoint propagates a callee's consuming parameters to callers,
   including through recursive helpers:

   ```lambda
   set1 → (λa. (arrayi-set a 0 1))
   f → (λa. b → (set1 a) (arrayi-get a 0))   ; error
   ```

5. **Second consume in one expression.**  `(arrayi-set (arrayi-set a 0 1) 1 2)`
   is fine (the second set consumes the *result*), but
   `(h a (arrayi-set a 0 1))` with `h` consuming its first argument is
   rejected.

6. **Closures that consume or let a captured handle escape.**  A nested
   closure that calls a destructive update on a captured array, returns it,
   or stores it into a data value/list/array is rejected: the captured handle
   is still owned by the enclosing function.

7. **Closures used after the captured array is consumed.**  A closure used
   after its captured array was consumed in an earlier statement is rejected
   (`linear_closure_capture`).  A closure that *escapes* (passed to a
   higher-order function, stored, returned) is conservative: it is rejected
   when the captured array is consumed anywhere in the enclosing function.

8. **Recursive violations.**  Recursive functions are checked, so a recursive
   function that consumes its parameter and then passes the same (dead) handle
   to the recursive call, reads it after a destructive update, or passes one
   handle to two consuming positions is rejected exactly like the
   non-recursive case.

## Accepted in typed mode

* Correct in-place chains: `b → (arrayi-set a 0 1)`, then
  `c → (arrayi-set b 1 9)`, then read `c` (`linear_inplace_chain`).
* A single consume per path, including one consume inside a loop/recursion
  where the fresh result is threaded onward (`array_consume_reuse`; recursive
  in-place helpers such as `lib/bigint.lambda` and `tests/programs/brainf.
  lambda`).
* Recursive read-only helpers: a parameter that is only read by `array*-get`,
  `array*-length`, `array*-sum` etc. is never consumed, so recursive and
  mutually recursive read-only functions are accepted, including when the
  same handle is passed down unchanged (`rec_readonly`, `rec_mutual`).
* Read-only closures used before the consume (`closure_read_before`): a
  closure that only reads its captured array is accepted while every use of
  the closure happens before the array is consumed, even if the array is
  consumed later in the same function.
* Escaping read-only closures whose captured array is never consumed: passing
  or returning such a closure is allowed (reference counting keeps the array
  alive).

## Relationship to the compiler check and to `--dynamic`

The compiler's own direct destructive-update check still applies; the two
checks overlap for the simplest case.  `--dynamic` and `--allow-dynamic`
compile in the boxed backend and deliberately do **not** run this pass:
borrows are turned off there and the documented trade-off is that aliasing is
possible.  `--allow-dynamic` therefore accepts the aliasing programs (with a
warning that the program is being compiled dynamically); typed mode is the
linear contract.

`lib/bigint.lambda` and other in-place libraries already thread the single
owner through recursion.  They are accepted because the analysis models the
call-graph ownership fixpoint.  Two conservative carve-outs keep those
libraries compiling without weakening the user-facing rules:

* **Recursive in-place move + borrow.**  Inside a recursive function group,
  one handle passed to a consuming position *and* to a read-only position of
  the same call is allowed.  This is the `lib/bigint.lambda` `bi-fib` pattern
  `(bi-add! b b)` (move `b`, read `b`); the algorithm reads each limb before
  overwriting it.  The same call in non-recursive code is rejected as a C9
  alias, and two consuming positions are rejected even inside recursive
  groups.
* **Closure of a recursive helper that aliases its owner.**  `bi-sub!` captures
  `a` in its recursive helper and also passes `a` as the helper's owned
  accumulator (`(go 0 0 a)`).  Because the consume and the closure call happen
  in the same statement, the statement-boundary tolerance accepts it.

## Limitations

* **Analysis pass, not a type system.**  There are no `own`/`&` types for
  arrays in the type checker; `: linear`/`own` parameter annotations only opt
  out of borrow inference.  The check can be bypassed by dynamic mode by
  design, and there is no IR ownership annotation or verifier here (that is
  PR-16).
* **May-consumption joins.**  A handle consumed on one branch is treated as
  consumed after the branch on every path, and a user function that consumes
  its parameter only conditionally is treated as always consuming at call
  sites.  This is conservative (it can reject safe programs) but sound for
  use-after-consume in the analysed fragment.
* **Recursive move+borrow carve-out.**  As above, `(f a a)` inside a
  recursive function where only one position consumes is not diagnosed.
* **Escaping closures are conservative.**  Passing a read-only closure to a
  higher-order function while consuming the captured array later in the same
  function is rejected even if the higher-order function calls the closure
  before the consume; the analysis does not track when the caller invokes it.
* **Anonymous lambda bodies are not separately checked for internal
  use-after-consume.**  Their capture effects are checked (read/consume/
  escape), but a local handle created and consumed inside an immediately
  applied anonymous lambda body is not exhaustively flow-checked.
* **Generic `Array<T>`.**  `array-set`/`array-get` on the boxed generic array
  are not in the consuming set (the existing `array_generic_token` test reads
  both handles after `array-set`); the single-owner convention is documented
  but enforced only for `ArrayF`/`ArrayI`/`ArrayB`.
* **Top-level binding sequences are only checked inside function bodies.**
  Top-level `name → expr` definitions are not a function body, so sequential
  top-level use-after-consume is not diagnosed.
* **Arena `data` ownership** is a separate conservative RC subset: constructors own
  arena refs, match extraction is borrowed, nullary constructors are immortal,
  and only provably unescaped local graphs are dropped.  See
  `docs/arena-performance.md`.
* **Storing arrays in data/aggregates is not tracked as an ownership
  transfer** (except for closure captures, where it is rejected).
* **Returned arrays transfer ownership**: returning a parameter counts as
  consuming it; a caller that keeps using the argument after such a call is
  rejected.

## Tests

`tests/arrays/`:

| case | expectation |
|-|-|
| `array_consume_reuse` | 2.4 use-after-consume rejected |
| `linear_user_consume_reuse` | use after a consuming user call rejected |
| `linear_duplicate_consume` | same handle twice rejected (C9) |
| `linear_alias_rejected` | alias binding rejected (C9) |
| `linear_double_set` | second consumer of the same source rejected (C9) |
| `linear_inplace_chain` | correct in-place chain accepted and runs |
| `linear_closure_capture` | closure used after consume rejected |
| `linear_closure_read_before` | read-only closure used before consume accepted |
| `linear_closure_escape` | escaping closure with a consumed capture rejected |
| `linear_closure_escape_ok` | escaping read-only closure whose capture is never consumed accepted |
| `linear_closure_consumes` | closure that consumes its capture rejected |
| `linear_closure_returned` | closure capturing a consumed handle and returned rejected |
| `linear_own_annotation` | `: own` parameter accepted |
| `linear_recursive_readonly` | recursive read-only helper accepted |
| `linear_recursive_thread` | recursive in-place threading accepted |
| `linear_recursive_uaf` | recursive use-after-consume rejected |
| `linear_recursive_read_after_set` | recursive read after a destructive update rejected |
| `linear_recursive_duplicate` | recursive duplicate consume rejected |
| `linear_mutual_recursion` | mutually recursive read-only helpers accepted |

`tests/arrays/test_linearity_analysis.py` unit-tests the pass directly:
recursive SCC detection, the ownership fixpoint over recursive and mutually
recursive groups, the read/consume/escape capture effects, and the
accept/reject decisions.

`tests/semantics/` covers the borrow/world rules; this pass runs in the same
typed-mode pipeline.
