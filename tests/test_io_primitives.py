"""Regression tests for CLI argv/argc and write-file/read-file round-trips."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAMBDA = ROOT / "lambda.py"


def _compile_and_run(tmp_path: Path, name: str, source: str,
                     args: list[str] | None = None) -> subprocess.CompletedProcess:
    src = tmp_path / f"{name}.lambda"
    src.write_text(source, encoding="utf-8")
    exe = tmp_path / name
    build = subprocess.run(
        [sys.executable, str(LAMBDA), str(src), "-o", str(exe), "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert build.returncode == 0, build.stderr
    return subprocess.run(
        [str(exe), *(args or [])],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )


def test_argc_and_argv(tmp_path: Path) -> None:
    proc = _compile_and_run(
        tmp_path,
        "argv_check",
        '[(int->str (argc)), (argv 1), (argv 2), '
        '(if (== (str-byte-length (argv 5)) 0) then "empty" else "nonempty"), '
        '(if (> (str-byte-length (argv 0)) 0) then "ok" else "bad")]\n',
        args=["alpha", "beta"],
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '["3", "alpha", "beta", "empty", "ok"]'


def test_write_file_and_read_file_roundtrip(tmp_path: Path) -> None:
    proc = _compile_and_run(
        tmp_path,
        "write_file_check",
        'b -> (arrayb-set (arrayb 3 65) 1 66)\n'
        'n -> (write-file "lambda_write_test.tmp" b)\n'
        '[(int->str n), (int->str (str-byte-length (read-file "lambda_write_test.tmp"))), (read-file "lambda_write_test.tmp")]\n',
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '["3", "3", "ABA"]'
