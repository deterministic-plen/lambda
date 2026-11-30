# Lambda — minimal documentation

## Motivation

Lambda is a small, eagerly evaluated, statically typed functional language that
stays close to the lambda calculus while compiling to native code:

- definitions are `name → value`, application is prefix, and currying is real;
- type checking is always on (the old `--strict` flag is gone);
- data is immutable, effects are explicit primitives, and arrays/worlds follow a
  single-owner discipline;
- recursive self-calls use `musttail`, so tail-recursive state machines run in
  constant stack space;
- `data`/`enum`/`type` cover products and tagged unions, and `match` is
  exhaustive unless a deliberate `_`/`default` arm is added;
- the same source can be compiled with a boxed fallback for differential
  debugging (`--dynamic`) but there is no untyped execution mode.

## Quick start

```sh
python lambda.py hello.lambda -o hello
./hello
```

```lambda
; hello.lambda
(println "hello")
```

A program is a block of definitions followed by exactly one final expression.
The runtime prints that final value, so ending in `(println x)` prints `x`
twice; end with the bare value to print once. Comments start with `;`.

## Core syntax

**Motivation:** the smallest syntax that still supports currying, local
definitions, and readable blocks.

**Syntax**

```text
name → expression              ; one atomic value on the right
(λx y. expression)             ; curried function
(f a b)                        ; application = ((f a) b)
x → value  ...  result         ; local definition inside a block
```

A definition takes exactly one atom, so compound right-hand sides need
parentheses. A block may contain definitions followed by one final expression.

```lambda
add → (λx y. (+ x y))
square → (λx. (* x x))
answer → (square (add 2 3))
answer
```

## Types and strict checking

**Motivation:** catch errors before native code is emitted, and make function
contracts explicit where they matter.

**Syntax**

```text
λx: Type. ...           ; parameter annotation
λx: Type -> Type. ...   ; explicit return type
Array<Int>              ; alias for ArrayI
Array<Token>            ; boxed generic array
```

Inference covers `Int`, `Float`, `Bool`, `String`, lists, products, sums,
arrays and function types. Numeric operators are homogeneous; unconstrained
numeric variables default to `Int`.

```lambda
inc → (λx: Int -> Int. (+ x 1))
(inc 41)                       ; 42

; Type checking is always on; this is rejected:
; (inc "not an Int")
```

`--allow-dynamic` is only a fallback for programs that fail inference;
`--dynamic` requests the boxed backend for a program that already type-checks.

## Data, enums, and `match`

**Motivation:** model real data with nominal products and tagged unions instead
of encoded tuples and sentinel values.

**Syntax**

```text
enum Color (Red, Green, Blue)
type Point (x: Float, y: Float)                 ; scalar unboxed product
type Token = (kind: Kind, value: [Int])          ; boxed data-backed product
data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)

match value
  Variant a b → expression
| Other → expression

match n 0 → expression | _ → expression          ; literal match
```

Variant matches must cover every variant unless a `_`/`default` arm is used.
Literal matches require a `_`/`default`.

Equality is structural for `Int`, `Float`, `Bool`, `String`, enums and lists of
those values.  Records, `data` values, functions and arrays are rejected by the
type checker rather than compared by identity.  Type arguments on `data` (for
example `Box<Int>`) are checked statically; the runtime representation is still
erased/boxed.

```lambda
type Shape (
  Circle (r: Float)
| Rect (w: Float, h: Float)
| Point
)

area → (λs: Shape.
  match s
    Circle r → (* 3.141592653589793 (* r r))
  | Rect w h → (* w h)
  | Point → 0.0)

(area (Rect 2.0 3.0))          ; 6.0
```

Character literals are `Int` values: `'['` is `91`, `']'` is `93`. The subject
of a literal match may use string indexing:

```lambda
kind → (λs: String.
  match s[0] 'a' → "starts with a"
  | _ → "other")
```

## Recursion, tail calls, and halting

**Motivation:** loops are just recursion, and self-recursion must not consume
native stack. A warning-only analysis flags recursive calls whose rank is not
obviously decreasing.

**Syntax**

```text
name → (λx. if ... then ... else (name smaller))     ; tail recursion
loop (x → init) (y → init) body        ; body calls (recur x y)
```

`loop` lowers to a local recursive function; `recur` is the recursive call.
The compiler emits `musttail` when the call is in tail position.

```lambda
sum-to → (λn.
  loop (i → 0) (acc → 0)
    if (> i n) then acc
    else (recur (+ i 1) (+ acc i)))

(sum-to 100000)                ; 5000050000
```

`--no-halt-warnings` suppresses the termination warning; it does not change
execution.

## Arrays

**Motivation:** flat numeric buffers for numerical code, unified with a safe
boxed `Array<T>` for richer elements.

**Syntax**

```text
(arrayi n init) / (arrayf n init) / (arrayb n init)   ; flat buffers
(arrayi-of [1, 2, 3])                                 ; from a list
#[10, 20, 30]                                         ; literal sugar
array-new / array-of / array-get / array-set /
array-length / array-clone                            ; generic API
```

- `Array<Int>` is `ArrayI`, `Array<Float>` is `ArrayF`, `Array<Bool>` is
  `ArrayB`; these lower to flat arrays.
- Other `Array<T>` elements (strings, lists, `Token`, sums, nested arrays) use a
  boxed slot array.
- `array-set` consumes and returns the array; `clone` is the explicit
  independent-copy path. There is no mutable-handle API.

```lambda
is → #[10, 20, 30]
updated → (array-set is 0 99)          ; consumes is

a → #[1, 2, 3]
b → (array-clone a)                    ; independent copy
c → (array-set a 0 9)                  ; consumes a

[(array-get updated 0), (array-length updated),
 (array-get b 0), (array-get c 0)]     ; [99, 3, 1, 9]
```

Generic arrays of data-backed products:

```lambda
enum Kind (Num, Op)
type Token = (kind: Kind, value: [Int])

t → (Token Num [1, 2])
tokens → #[t]
(array-length tokens)                               ; 1
```

## Strings and characters

**Motivation:** strings are immutable UTF-8 values, but indexing should be
character-oriented rather than byte-oriented; bytes remain available explicitly.

**Syntax**

```text
s[i]                   ; character accessor, lowered to str-char-at
str-char-at            ; Unicode scalar value as Int, -1 out of range
str-codepoint-at       ; explicit codepoint accessor
str-byte-at / str-byte-length
str-len                ; byte length
str-codepoint-length   ; number of codepoints
```

```lambda
s → "A😀é"
[s[0], s[1], s[2], s[9],
 (str-codepoint-length s), (str-byte-length s)]
; [65, 128512, 233, -1, 3, 7]
```

`str-char-at` is expressed over Unicode scalar values; combining sequences and
grapheme clusters are not one unit.

## Ownership and borrows

**Motivation:** avoid reference-count churn for read-only inspection without
giving up single-owner mutation.

**Syntax**

```text
λ&xs. ...          ; explicit read-only borrow parameter
λxs: linear. ...   ; force a consuming parameter
```

A parameter is inferred as borrowed when it is only inspected and not returned,
stored, captured, or passed to a consuming position. Borrow inference covers
arrays `ArrayF/ArrayI/ArrayB`, strings and lists. A borrowed function argument
receives a retained copy when an older consuming primitive needs ownership.

```lambda
length → (λs: String. (str-len s))      ; inferred borrow
first → (λ&xs: [Int]. (head xs))         ; explicit borrow

[(length "lambda"), (first [10, 20])]   ; [6, 10]
```

Direct use-after-consume is rejected; array aliasing is not diagnosed, so the
single-owner convention must still be respected by the programmer.

## Purity and effects

**Motivation:** keep optimization and parallel execution predictable while
allowing explicit IO and state where needed.

Purity is a conservative compile-time analysis, not a full effect type system:

- CSE only shares provably pure calls;
- `pmap`/`array-pmap` require provably pure functions;
- a parameter declared `pure` accepts only a provably pure function;
- arrays, worlds, printing, terminal input, file IO, `cycle`, `fix` and
  `immortalize` are impure primitives.

```lambda
apply-pure → (λf: pure x: Int. (f x))
double → (λx. (* x 2))
par → (pmap (λp x. (+ x 1)) [1, 2, 3])

[(apply-pure double 21), (head par)]   ; [42, 2]
```

The `pure` annotation is checked at call sites; an impure argument is a
compile-time error. `λp` marks a lambda whose body must pass the purity check.

## World state

**Motivation:** explicit, linear in-place state without general mutable
variables.

A `World` is nominal and linear. Passing a world consumes it; `world-set` returns
the next world; the only explicit retention path is `world-clone`.

```lambda
w → (world-new 1)
snapshot → (world-clone w)
next → (world-set w 0 5)
[(world-get snapshot 0), (world-get next 0)]     ; [0, 5]
```

## IO

**Motivation:** model IO as a state transition with a tagged result, so failure
cannot be confused with an empty value.

```lambda
include "lib/io.lambda"

s0 → (io-state 0)
event → (io-event "data.csv")
out → (io-step s0 event)
match (IOOutcome-result out)
  Ok text → (str-len text)
| Err code → -1
```

`io-step` has the discipline `(state, event) → (new_state, result)`.
`read-file` remains as a legacy convenience primitive.

## Debugger and profiler

**Motivation:** simple cycle/state visibility without a debugger runtime.

```lambda
go → (λn acc.
  if (== n 0) then acc
  else (go (- n 1) (cycle (+ acc 1))))

(go 3 0)
```

With `LAMBDA_TRACE=1`, each `cycle` prints its state; `LAMBDA_PROFILE=1` prints
the cycle/CPU summary at exit. `cycle` is impure and cannot enter `pmap`/`λp`.

## GUI

**Motivation:** a headless-safe framebuffer layer that is ordinary Lambda, with
a native window where available.

```lambda
include "lib/GUI.lambda"

g0 → (canvas 320 200)
g1 → (Rectangle g0 10 10 120 40 16711680)
g2 → (circle g1 220 80 40 65280)
g3 → (button g2 10 120 120 40 "OK")
g3
```

`Screen(width, height, pixels: ArrayB)` produces `width*height*3` BGR bytes.
Returning a `Screen` opens a native window on Windows; on Linux/macOS or with
`LAMBDA_GUI_HEADLESS=1`, the runtime writes a PPM image to `LAMBDA_GUI_OUT`.
`Event`/`EventKind` are nominal input values; native event acquisition is still
future work.

## Proof assistant

The proof assistant is ordinary Lambda, not Python:

- `lib/proof.lambda` contains a tagged-union propositional logic
  (`PTrue/PFalse/PAnd/POr/PImp/PNot`) with an exhaustive truth-table checker,
  a Peano `Nat` union with recursive addition/multiplication/equality, and
  finite Peano-law checks;
- `proofs/proofs.lambda` is the corpus; a failing claim makes the result
  `false`.

```sh
python lambda.py proofs/proofs.lambda -o proofs/proofs --no-halt-warnings
./proofs/proofs
# true
```

Peano laws are validated over a finite range; this is a sanity checker, not a
universal induction proof system. Negative soundness cases live in
`tests/proofs/`.

## Complete sample

```lambda
; Documentation tour: expression evaluator + classification.
data Expr =
  Lit (value: Int)
| Add (lhs: Expr, rhs: Expr)
| Mul (lhs: Expr, rhs: Expr)

eval → (λe: Expr.
  match e
    Lit v → v
  | Add a b → (+ (eval a) (eval b))
  | Mul a b → (* (eval a) (eval b)))

sum-list → (λxs: [Expr].
  loop (rest → xs) (acc → 0)
    if (empty? rest) then acc
    else (recur (tail rest) (+ acc (eval (head rest)))))

exprs → [ (Add (Lit 2) (Mul (Lit 3) (Lit 4))), (Add (Lit 5) (Lit 6)) ]

classify → (λc: Int.
  match c 43 → 1 | 45 → 2 | 42 → 3 | _ → 0)

s → "A😀é"
[(sum-list exprs), (eval (Add (Lit 1) (Lit 2))),
 (classify 43), (classify (s[0]))]
```

Output after compiling and running:

```text
[25, 3, 1, 0]
```

## Useful commands

```sh
python lambda.py program.lambda -o program
python lambda.py program.lambda -o program --no-halt-warnings
python lambda.py program.lambda -o program --dynamic
python lambda.py program.lambda -o program --data
python lambda.py program.lambda -o program --exit-code
python run_tests.py
python run_tests.py tests/proofs
python editors/test_highlight.py
```

Type checking is always on. `--allow-dynamic` is a warned fallback, `--dynamic`
selects the boxed backend for already-checked programs, and `--data` suppresses
the final value print for binary `write-*` output.

## Further reading

- [README.md](README.md) — full language/runtime guide
- [docs/data-model.md](docs/data-model.md) — arrays, products, and purity
- [docs/strings.md](docs/strings.md) — Unicode and indexing details
- [docs/io.md](docs/io.md) — IO state machine
- [docs/gui.md](docs/gui.md) — GUI, events, and headless rendering
- [docs/proofs.md](docs/proofs.md) — Lambda-only proof assistant
