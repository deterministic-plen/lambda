"""Mission PR-2 regressions: worker stack guard and GUI bounds."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LAMBDA = ROOT / "lambda.py"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX worker signal stacks")
def test_pmap_worker_stack_overflow_is_classified(tmp_path: Path) -> None:
    src = tmp_path / "pmap_stack.lambda"
    src.write_text(
        "down → (λn. if (== n 0) then 0 else (+ (down (- n 1)) n))\n"
        "boom → (λx. (down 1000000))\n"
        "(pmap boom [1, 2, 3, 4])\n",
        encoding="utf-8",
    )
    exe = tmp_path / "pmap_stack"
    build = subprocess.run(
        [sys.executable, str(LAMBDA), str(src), "-o", str(exe), "--dynamic"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180,
    )
    assert build.returncode == 0, build.stderr
    env = dict(os.environ, LAMBDA_THREADS="4")
    run = subprocess.run([str(exe)], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=60, env=env)
    assert run.returncode == 70
    assert "stack overflow" in run.stderr
    assert "invalid memory access" not in run.stderr
