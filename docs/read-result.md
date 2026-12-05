# ReadResult and visible boundaries

`lib/read-result.lambda` provides an additive, typed boundary API without
changing the low-level sentinel primitives:

```lambda
include "read-result.lambda"

match (read-byte s i)
  ReadOk value → ...
| ReadEof → ...          # explicit end of input
| ReadErr code → ...     # invalid input / file error
```

Design:

- `ReadResult<X> = ReadOk (value: X) | ReadEof | ReadErr (code: Int)`.
- `read-byte` and `read-codepoint` return `ReadEof` outside the string and
  `ReadErr` for invalid UTF-8; they never expose `-1` as a character.
- `read-file-result` reuses the existing `read-file-io` primitive; a missing or
  unreadable file is `ReadErr`, an empty file is `ReadOk ""`.
- `file-exists?` is a convenience probe over the same regular-file reader; it
  reads the file when present, so use `read-file-result` when the contents are
  needed.
- `read-line-result : String -> Int -> ReadResult<Line>` returns
  `Line(text, next)`; the built-in `read-line` name is terminal input, so the
  library uses `read-line-result`.  It is implemented without a slice primitive
  by copying bytes into an `ArrayB` and converting it back to a String.
- The sentinel primitives (`str-byte-at`, `str-codepoint-at`) remain documented
  as low-level accessors.

`match s[i]` has a separate boundary-aware form documented in
`docs/strings.md`: character literals, a mandatory `EOF` arm, and a `_`
character catch-all.  It lowers to the existing `str-char-at` code and adds no
runtime primitive.

Tests: `tests/strings/read_result.lambda`,
`read_result_non_exhaustive.lambda`, `read_file_missing.lambda`,
`read_file_exists.lambda`, and `read_signed_result.lambda`.
