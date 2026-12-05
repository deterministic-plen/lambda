"""Report the cost of the string index path for an FSM-style scan.

This is a benchmark, not a correctness test: CI treats it as advisory.  The
input is 4,200 ASCII lines; the scanner performs a length check and an indexed
read at every step.  With the lazy codepoint index this is linear; without it
the same program is O(n^2).
"""
from __future__ import annotations

import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="lambda-str-bench-") as tmp:
        tmp_path = pathlib.Path(tmp)
        data = tmp_path / "input.txt"
        data.write_text("\n".join("L6" for _ in range(4200)) + "\n",
                        encoding="ascii")
        source = tmp_path / "scan.lambda"
        source.write_text(
            "s → (arrayb->str (read-file-bytes \"" + str(data).replace("\\", "/") + "\"))\n"
            "type Ret(newptr:Int, cval:Int)\n"
            "read_no → (λ s ptr sign cval.\n"
            "  if (>= ptr (str-codepoint-length s)) then Ret ptr (* sign cval)\n"
            "  else if (== (s[ptr]) '\\n') then Ret (+ ptr 1) (* sign cval)\n"
            "  else if (== (s[ptr]) 'L') then read_no s (+ ptr 1) (-1) 0\n"
            "  else read_no s (+ ptr 1) sign (+ (- (s[ptr]) 48) (* 10 cval)))\n"
            "scan → (λ s ptr acc.\n"
            "  if (>= ptr (str-codepoint-length s)) then acc\n"
            "  else r → (read_no s ptr 0 0)\n"
            "       (scan s r_newptr (+ acc r_cval)))\n"
            "(scan s 0 0)\n",
            encoding="utf-8",
        )
        exe = tmp_path / "scan"
        build = subprocess.run(
            [sys.executable, str(ROOT / "lambda.py"), str(source), "-o", str(exe)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180,
        )
        if build.returncode != 0:
            print(build.stderr, file=sys.stderr)
            return 1
        times = []
        for _ in range(3):
            start = time.perf_counter()
            run = subprocess.run([str(exe)], capture_output=True, text=True,
                                 timeout=60)
            times.append(time.perf_counter() - start)
            if run.returncode != 0:
                print(run.stderr, file=sys.stderr)
                return 1
        print(f"string-index FSM scan: median={statistics.median(times):.3f}s "
              f"runs={[round(t, 3) for t in times]} output={run.stdout.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
