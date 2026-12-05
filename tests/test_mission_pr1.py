"""Mission PR-1 regressions: named HOF arguments and SIGSEGV classification."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAMBDA = ROOT / "lambda.py"


def _compile(tmp_path: Path, name: str, source: str, *flags: str) -> Path:
    src = tmp_path / f"{name}.lambda"
    src.write_text(source, encoding="utf-8")
    exe = tmp_path / name
    proc = subprocess.run(
        [sys.executable, str(LAMBDA), str(src), "-o", str(exe), *flags],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    if sys.platform == "win32":
        exe = exe.with_suffix(".exe")
    return exe


def _run(exe: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(exe)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)


R1 = """\
twice → (λf x. (f (f x)))
inc → (λx. (+ x 1))
(twice inc 40)
"""


@pytest.mark.parametrize("flags", [(), ("--dynamic",), ("--allow-dynamic",)])
def test_named_function_argument_in_all_backends(tmp_path: Path, flags) -> None:
    exe = _compile(tmp_path, "r1", R1, *flags)
    run = _run(exe)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "42"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal diagnostics")
def test_invalid_memory_is_not_reported_as_stack_overflow(tmp_path: Path) -> None:
    exe = _compile(
        tmp_path, "invalid_memory",
        "(arrayf-get-unchecked (arrayf 1 0.0) 100000000)\n",
    )
    run = _run(exe)
    assert run.returncode == 71
    assert "invalid memory access" in run.stderr
    assert "stack overflow" not in run.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal diagnostics")
def test_deep_recursion_is_reported_as_stack_overflow(tmp_path: Path) -> None:
    # The boxed backend keeps this recursive call out of the typed-mode
    # tail-recursion/accumulator optimizations, so it reaches the native guard.
    exe = _compile(
        tmp_path, "stack_overflow",
        "down → (λn. if (== n 0) then 0 else (+ (down (- n 1)) n))\n"
        "(down 1000000)\n",
        "--dynamic",
    )
    run = _run(exe)
    assert run.returncode == 70
    assert "stack overflow" in run.stderr
    assert "invalid memory access" not in run.stderr
