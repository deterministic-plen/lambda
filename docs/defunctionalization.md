# Early-stage defunctionalization

Lambda keeps direct calls to known functions closure-free.  A function value is
only materialized in a `@gclo_N` closure global (or passed as a closure) when it
actually escapes.

## Inline predicate

`can_inline_higher_order` inlines a known higher-order helper when every
function-typed parameter is used only as a direct call head, the body contains
no nested lambda, and there are no borrowed parameters.  The escape predicate
in `_mark_function_values` consults the same source parameter types, including
in the boxed backend; this is the R1 fix.

## Verifier

`Compiler.verify_defunctionalization` runs after `_mark_function_values` and
before IR generation.  It rejects:

- a function value that escapes without being in the top-level closure set;
- a partial application that was not marked as a function value;
- an inlined higher-order call with a non-lambda function argument;
- a non-inlined call whose named function argument was not marked escaping.

This catches the R1 null-closure class of drift between the escape predicate and
the inline predicate.  It is a compiler-internal AST verifier, not a full LLVM
pass.

## Covered cases

- named function to HOF: `twice inc 40`;
- forwarding: `app → λl f. f l`;
- partial application: `ap inc`;
- function returning a function: `id → λf. f`;
- function in a data constructor: `data F = F (f: Int -> Int)`.

Function-typed data/record fields are now parsed and type-checked (`Int -> Int`
annotations).  In a lambda parameter list, an unparenthesized `Int -> Int`
still means "parameter Int, return Int" (the existing return-annotation
syntax); write a parenthesized function parameter as `λf: (Int -> Int).`.

## Pruner roots

The IR pruner keeps `main`, `@llvm.used`, `@llvm.global_ctors`, closure
globals reachable from kept code, and then transitively keeps every type
referenced by another kept type definition.  `tests/test_ir_pruning.py` covers
the `@llvm.used` anchor and a type referenced only from another type.

## Differential

`tools/hof_differential.py` compiles 19 curated higher-order programs with the
typed and boxed backends, runs both, and compares stdout.  It is a blocking CI
job (`hof-differential`).  The full-boxed-suite differential is still blocked by
unrelated boxed-backend gaps.

## Tag-dispatch verifier

`Compiler.verify_tag_dispatch` re-checks every typed `data`/sum match after type
inference: the recorded `pattern_tags` must equal the subject type's full tag
set.  Default arms are expanded by the type checker before this pass, so an
under-approximated dispatch set cannot reach code generation.  Nullary enums
are handled by their existing integer-tag checks and are not part of this AST
pass.

## Unknown callee flow

When the function argument is not a known named function or literal lambda
(function loaded from an array/data constructor, match-bound binder, unknown
closure), `can_inline_higher_order` returns false and the call uses the normal
closure ABI.  The differential cases
`higher_order_unknown_flow` (core and data) exercise this in both backends:
the compiler never assumes a finite callee set when it cannot see one.

## Still open

- Tag-dispatch closure representation and a closed-tag verifier.
- Full callee-set analysis for unknown higher-order flow.
- Linear-RC-aware environment fields, pure-bit dispatch, and pruner roots for
  tag/type references (PR-14 + PR-15/16 integration).
