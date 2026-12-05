"""IR-pruning regressions.

The runtime header is shared by every program.  It used to be emitted in full
(240 declarations + 67 primitive globals) even for a twelve-instruction hello
world, which made `--dump-ir`/`--keep-ir` files about 350 lines long.  These
tests keep the module-level dead-code elimination honest.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _compile_ir(tmp_path: Path, source: Path, name: str) -> str:
    if shutil.which("clang") is None:
        pytest.skip("clang is not available")
    exe = tmp_path / name
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(source),
         "-o", str(exe), "--keep-ir", "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    ll = Path(os.path.splitext(str(exe))[0] + ".ll")
    assert ll.exists()
    return ll.read_text(encoding="utf-8")


def test_hello_ir_has_no_fixed_runtime_header(tmp_path: Path) -> None:
    text = _compile_ir(tmp_path, ROOT / "tests" / "core" / "hello.lambda",
                       "hello")
    lines = text.splitlines()
    declares = [line for line in lines if line.startswith("declare ")]
    assert len(lines) < 80
    assert len(declares) < 20
    assert "%AdtArena" not in text
    assert "@lambda_prim_add = external global" not in text
    assert "declare i8* @malloc" not in text


def test_known_higher_order_call_is_specialized(tmp_path: Path) -> None:
    text = _compile_ir(tmp_path, ROOT / "tests" / "core" / "hof.lambda", "hof")
    assert "define internal void @env_dtor_" not in text
    assert "define internal %Value* @wrap_" not in text


def test_non_tail_if_uses_phi_not_alloca_merge(tmp_path: Path) -> None:
    src = tmp_path / "if_phi.lambda"
    src.write_text("f → (λx: Int. (+ 1 (if (> x 0) then x else 0)))\n(f 5)\n",
                   encoding="utf-8")
    text = _compile_ir(tmp_path, src, "if_phi")
    assert " = phi i64 " in text
    # The only remaining alloca should be the parameter spill, not a merge slot.
    assert text.count(" = alloca ") <= 1


def test_pruner_roots_llvm_used_and_type_dependencies() -> None:
    from compiler import _prune_unused_declarations

    module = """\
%Inner = type { i64 }
%Outer = type { %Inner }
@keep = internal global i64 1
@llvm.used = appending global [1 x i8*] [i8* bitcast (i32 ()* @anchored to i8*)], section "llvm.metadata"
define internal i32 @anchored() {
entry:
  ret i32 7
}
define i32 @main() {
entry:
  %x = alloca %Outer
  ret i32 0
}
"""
    out = _prune_unused_declarations(module)
    assert "%Inner" in out and "%Outer" in out
    assert "anchored" in out
