# Strings, bytes, and Unicode

A Lambda `String` is a length-tagged byte buffer.  String literals produce
UTF-8 bytes, while `read-file` reads a regular file and preserves its bytes
exactly (the string is empty on error; directories and other non-regular files
are rejected by the PR 2.2 fix).  This is intentional: a lexer must be able to
inspect input that is not valid UTF-8 without losing bytes.

## Lossless access

```lambda
s → "A😀é"

(str-byte-length s)     ; 7
(str-byte-at s 0)       ; 65
(str-byte-at s 1)       ; 240
(str-byte-at s 999)     ; -1
```

`str-byte-at` and `str-byte-length` are **non-consuming** and bounds-safe.
`lib/string.lambda` also provides the shorter `(str-at s i)` for the Unicode
scalar at scalar index `i`, and `(str-bytes-at s i)` for byte `i`.
`str-len` remains the older consuming byte-length operation (it takes ownership
of the string; prefer `str-byte-length` for inspection).

## Unicode scalar access

```lambda
(str-codepoint-length s)   ; 3
(str-codepoint-at s 0)     ; 65
(str-codepoint-at s 1)     ; 128512 (😀)
(str-codepoint-at s 2)     ; 233 (é)
(str-char-at s 1)          ; 128512 — the character accessor used by s[1]
(str-utf8-at s 1)          ; 128512 — byte offset -> scalar
(str-valid-utf8 s)         ; true / false
```

Invalid UTF-8 bytes are exposed as `-1`; they count as one position for
`str-codepoint-at`/`str-codepoint-length`.  `str-utf8-at` takes a **byte**
offset; `str-codepoint-at` takes a **scalar index**.

Ruby-style `string[a]` indexing is supported when the `[` is adjacent to a
string-valued name: `s[2]` is `(str-char-at s 2)` and returns the **character**
at character index 2 as its Unicode scalar value (an `Int`), or `-1` when out of
range.  Indexing counts characters, not UTF-8 bytes, so `'→'` and `'λ'` are one
index each; a combining mark is a separate scalar (grapheme clusters are not
segmented).  `str-codepoint-at` is the explicit codepoint operator and returns
the same scalar index; use `str-byte-at`/`str-utf8-at` for byte offsets.  A
space before `[` keeps ordinary application (`f [1, 2]` passes a list), and
`match s[0] 'a' → ... | _ → ...` works directly.

## UTF-16

Two representations are available:

```lambda
; ArrayI of UTF-16 code units
u → (str->utf16le "A😀")
(arrayi-length u)          ; 3
(utf16le->str u)           ; "A😀"

; ArrayB of UTF-16LE bytes (e.g. from a Windows text file)
b → (read-file-bytes path)
s → (utf16le-bytes->str b)
(bytes → (str->utf16le-bytes s))
```

Invalid/unpaired surrogate code units decode to U+FFFD.  For arbitrary binary
files use `read-file-bytes` and keep the `ArrayB`; `str->arrayb` / `arrayb->str`
remain lossless byte conversions.

## Integer conversion

`str->int` is permissive: it saturates on overflow
(`"99999999999999999999999"` becomes `9223372036854775807`), accepts trailing
junk (`"12abc"` becomes 12, `"abc"` becomes 0), and has no failure signal, so
`0` cannot be distinguished from a parse failure (PR 3B).  Validate the input
explicitly if the difference matters.

## FSMs and membership

`str-byte-at` returns an `Int`, so state machines can compare bytes without
allocating one-character strings:

```lambda
include "lib/list.lambda"
include "lib/string.lambda"

digit? → (λ s: String i: Int.
  (ascii-digit? (str-byte-at s i)))

is-ident-start? → (λ s: String i: Int.
  c → (str-byte-at s i)
  (or (ascii-alpha? c) (if (in? c [95]) then true else false)))
```

`member` / `in?` are list membership tests, the concise equivalent of
`x in (a, b, c)` for finite alternatives:

```lambda
(member c [43, 45])        ; + or -
(in? c [43, 45])
```

`member` uses structural equality, so it also works for strings and enums.

Lists are homogeneous.  A list that mixes an `Int` and the `Bool` result of
`str-valid-utf8` does not type-check (it used to silently select the boxed
fallback); keep the boolean out of integer lists, or use a sum/product type when
values of different types really belong together.

## Safe cursor scanning (no sentinel checks)

Raw indexing returns `-1` for end of string, which is easy to forget in a
scanner loop and can turn into an infinite fallback branch.  For new scanning
code prefer the cursor API in `lib/string.lambda`:

```lambda
include "string.lambda"

count-chars → (λc: StringCursor n: Int.
  match (cursor-next c)
    StringEnd → n
  | StringChar code rest → (count-chars rest (+ n 1)))

(count-chars (cursor-start "abc") 0)   ; 3
```

`StringCursor`/`StringStep` make EOF a constructor, not an `Int` sentinel, so
the match must handle it and out-of-range indexing cannot be silently looped
over.  `cursor-next` advances by one Unicode scalar, matching `s[i]` character
semantics.  Each step decodes at the current byte offset, so it is O(1) per
step/O(n) per string, unlike repeated `s[i]`/`str-codepoint-length` calls.

For raw-byte lexers that must preserve invalid UTF-8, use the same shape with
`ByteCursor`/`ByteStep` and `byte-cursor-start`/`byte-cursor-next`; those use
`str-byte-length`/`str-byte-at` and are also O(1) per step.

Repeated `s[i]` or `str-codepoint-length` calls are O(position) and
O(string-length) respectively.  A scanner that checks
`str-codepoint-length` on every character is accidentally quadratic; a
4.2k-line ASCII file went from about 568 ms to 11 ms when switching to the
byte APIs in a local benchmark.


## Indexing complexity and the lazy codepoint index

`str-byte-at` remains O(1).  Character indexing (`s[i]`,
`str-codepoint-at`) now builds a codepoint-offset index lazily on the first
character access.  Building scans the string once (O(n)); every later
`s[i]`/`str-codepoint-length` is O(1).  An FSM loop that performs a length
check or indexed read at each step is therefore linear overall instead of
O(n²).

Heap strings carry the index in an extended `StringValue` allocation and free
it when the string is released.  Immortal string literals, which are emitted as
static `%Value` globals, use a small process-lifetime side cache.  This keeps
ordinary `Value` memory unchanged for non-strings; a heap string pays one
pointer slot, and the index itself is only allocated when character indexing is
used.

The design is deliberately lazier than a width-class representation: converting
a string is not needed, and `str-byte-at`/`str-utf8-at` retain their existing
O(1) behavior.  The first character access on a very large string still pays
its one-time O(n) scan.

**Ratified design decision (T1.5):** the lazy codepoint index is the permanent
design.  It provides O(1) amortized random access and O(1) repeated
`str-codepoint-length`, preserves O(1) byte access and the UTF-8 wire format,
and avoids a second string representation.  Width-class (UCS-1/2/4) storage is
not planned.  The cost model is: first character access O(n), subsequent
indexed reads/length O(1), byte reads O(1).


## Boundary-aware character matching

A match whose subject is a direct character index must handle end-of-input
explicitly:

```lambda
match s[i]
  '+' → ...
  '-' → ...
  EOF → ...        # only possible at/after the end of the string
  _ → ...          # other characters
```

Rules:

- The subject must be a direct `name[index]` expression.
- An `EOF` arm is required; omitting it is a syntax error.
- A `_` arm is required for characters not listed.
- Character arms are ordinary character literals (Int codepoint values).
- `EOF` is checked before the character arms; it corresponds to the existing
  out-of-range `-1` result.
- No new primitive is involved: the parser lowers the form to an ordinary
  `if` chain over the existing `str-char-at` result.  Low-level code can still
  use `str-char-at`/`str-codepoint-at` and the sentinel directly.

This is the ergonomic boundary form intended for lexers and for bootstrapping
the compiler; it makes the `EOF` arm impossible to omit when matching a
character index.
