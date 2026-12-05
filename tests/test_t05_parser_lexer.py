"""P0 T0.5 regressions: flat large literals, deep chains, lexer diagnostics."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def compile_source(tmp_path: Path, name: str, source: str):
    src = tmp_path / f"{name}.lambda"
    src.write_text(source, encoding="utf-8")
    exe = tmp_path / name
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(src), "-o", str(exe),
         "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, timeout=180)
    return proc, exe


def test_ten_thousand_element_list_literal(tmp_path: Path) -> None:
    values = ",".join(str(i) for i in range(10000))
    proc, exe = compile_source(
        tmp_path, "big_list",
        "xs → [" + values + "]\n(array-length (array-of xs))\n")
    assert proc.returncode == 0, proc.stderr[-2000:]
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "10000"


def test_two_thousand_deep_definition_chain(tmp_path: Path) -> None:
    body = "0"
    for i in range(2000):
        body = f"(f (x{i} → 0 {body}))"
    proc, exe = compile_source(
        tmp_path, "deep_chain", "f → (λx. x)\n" + body + "\n")
    assert proc.returncode == 0, proc.stderr[-2000:]
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0
    assert run.stdout.strip() == "0"


def test_unsupported_numeric_literals_are_diagnosed(tmp_path: Path) -> None:
    cases = {
        "hex": ("(0xFF)\n", "hexadecimal integer literals are not supported"),
        "bin": ("(0b101)\n", "binary integer literals are not supported"),
        "sep": ("(1_000)\n", "digit separators in integer literals"),
    }
    for name, (source, message) in cases.items():
        proc, _ = compile_source(tmp_path, "bad_" + name, source)
        assert proc.returncode != 0
        assert message in proc.stderr, proc.stderr
