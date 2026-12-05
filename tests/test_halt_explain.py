"""PR-9 explain-halting output and witness wording."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(args):
    return subprocess.run([sys.executable, str(ROOT / "lambda.py"), *args],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)


def test_explain_halting_reports_rank(tmp_path: Path) -> None:
    src = tmp_path / "reader.lambda"
    src.write_text(
        "include \"read-result.lambda\"\n"
        "read-signed → (λs: String ptr: Int sign: Int acc: Int.\n"
        "  match s[ptr]\n"
        "    '\\n' → ptr\n"
        "  | EOF → ptr\n"
        "  | _ → (read-signed s (+ ptr 1) sign acc))\n"
        "(read-signed \"L6\" 0 1 0)\n",
        encoding="utf-8")
    proc = run([str(src), "-o", str(tmp_path / "out"), "--explain-halting"])
    assert proc.returncode == 0, proc.stderr
    assert "proved by descent on parameter 'ptr'" in proc.stderr
    assert "may not halt" not in proc.stderr


def test_warning_has_witness(tmp_path: Path) -> None:
    src = tmp_path / "stuck.lambda"
    src.write_text(
        "read → (λs: String ptr: Int.\n"
        "  match s[ptr]\n"
        "    EOF → 0\n"
        "  | _ → (read s ptr))\n"
        "(read \"abc\" 0)\n",
        encoding="utf-8")
    proc = run([str(src), "-o", str(tmp_path / "out")])
    assert proc.returncode == 0, proc.stderr
    assert "may not halt" in proc.stderr
    assert "witness: recursive call at" in proc.stderr
