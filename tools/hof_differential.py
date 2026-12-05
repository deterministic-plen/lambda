"""PR-14 differential: run curated higher-order programs typed and boxed.

Advisory while the boxed backend still has unrelated primitive gaps; any
mismatch is a real defunctionalization bug.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]

CASES = [
    "tests/core/hof.lambda",
    "tests/core/higher_order_named.lambda",
    "tests/core/higher_order_return.lambda",
    "tests/core/higher_order_annotation.lambda",
    "tests/core/local_fn_value.lambda",
    "tests/core/local_rec_value.lambda",
    "tests/core/partial.lambda",
    "tests/core/compose.lambda",
    "tests/core/capture_chain.lambda",
    "tests/core/map_dynamic.lambda",
    "tests/core/higher_order_array.lambda",
    "tests/core/higher_order_unknown_flow.lambda",
    "tests/data/higher_order_unknown_flow.lambda",
    "tests/closures/fix.lambda",
    "tests/closures/fix_first_class.lambda",
    "tests/closures/fix_inline.lambda",
    "tests/closures/churn.lambda",
    "tests/closures/closure_churn.lambda",
    "tests/arrays/arrayf_pmap.lambda",
    "tests/arrays/arrayi_pmap.lambda",
    "tests/data/function_field.lambda",
    "tests/lists/map.lambda",
]


def build_run(src: pathlib.Path, out: pathlib.Path, flags) -> tuple[int, str, str]:
    build = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(out), *flags],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )
    if build.returncode != 0:
        return 1, "", build.stderr
    run = subprocess.run([str(out)], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=180)
    return run.returncode, run.stdout, run.stderr


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory(prefix="lambda-hof-diff-") as tmp:
        tmp_path = pathlib.Path(tmp)
        for rel in CASES:
            src = ROOT / rel
            name = src.stem
            typed = build_run(src, tmp_path / (name + "_typed"), ())
            boxed = build_run(src, tmp_path / (name + "_dynamic"), ("--dynamic",))
            if typed[0] != 0 or boxed[0] != 0:
                print(f"SKIP {rel}: typed={typed[0]} dynamic={boxed[0]}")
                if typed[0] == 0:
                    failures += 1
                continue
            if typed[1] != boxed[1]:
                print(f"FAIL {rel}: output differs\n typed={typed[1]!r}\n boxed={boxed[1]!r}")
                failures += 1
            else:
                print(f"ok {rel}")
    print(f"hof differential: {len(CASES) - failures}/{len(CASES)} ok")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
