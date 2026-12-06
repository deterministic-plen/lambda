"""Tests for the reference-count IR verifier (``tools/rc_verifier.py``).

PR-16 requires an IR-level verifier for Lambda's dup/drop IR.  The compiler has
two forms: the default inline fast path (rc-field GEP/load/icmp/add|sub/select/
store, with a zero-test branch to a ``lambda_release_zero`` free block), and the
explicit ``lambda_retain``/``lambda_release`` calls produced by
``LAMBDA_EXPLICIT_RC=1``.  Both must be accepted for real compiler output, while
handcrafted IR with a definite reference-count bug must be rejected.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERIFIER = ROOT / "tools" / "rc_verifier.py"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _build_ir(tmp_path: Path, source: Path, name: str, *,
              explicit_rc: bool) -> Path:
    """Compile ``source`` and return the kept ``.ll`` path."""
    if shutil.which("clang") is None:
        pytest.skip("clang is not available")
    env = dict(os.environ)
    if explicit_rc:
        env["LAMBDA_EXPLICIT_RC"] = "1"
    else:
        env.pop("LAMBDA_EXPLICIT_RC", None)
    exe = tmp_path / name
    proc = subprocess.run(
        [sys.executable, str(ROOT / "lambda.py"), str(source),
         "-o", str(exe), "--keep-ir", "--no-halt-warnings"],
        cwd=ROOT, capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    ll = exe.with_suffix(".ll")
    assert ll.exists(), f"{name}: --keep-ir did not write {ll}"
    return ll


def _build_explicit_rc(tmp_path: Path, source: Path, name: str) -> Path:
    return _build_ir(tmp_path, source, name, explicit_rc=True)


def _build_default_rc(tmp_path: Path, source: Path, name: str) -> Path:
    return _build_ir(tmp_path, source, name, explicit_rc=False)


def _run_verifier(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VERIFIER), *args],
        cwd=ROOT, capture_output=True, text=True)


def _write_ir(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


IR_HEADER = """\
%Value = type { i32, i32, i64, i8* }

declare %Value* @lambda_box_int(i64)
declare %Value* @lambda_make_closure(i8*, i8*)
declare void @lambda_retain(%Value*)
declare void @lambda_release(%Value*)
declare void @lambda_check_function(%Value*)
"""

DOUBLE_RELEASE_IR = IR_HEADER + """
define i32 @main() {
entry:
  %v = call %Value* @lambda_box_int(i64 7)
  call void @lambda_release(%Value* %v)
  call void @lambda_release(%Value* %v)
  ret i32 0
}
"""

BALANCED_IR = IR_HEADER + """
define i32 @main() {
entry:
  %v = call %Value* @lambda_box_int(i64 7)
  call void @lambda_retain(%Value* %v)
  call void @lambda_release(%Value* %v)
  call void @lambda_release(%Value* %v)
  ret i32 0
}
"""

BRANCH_DOUBLE_RELEASE_IR = IR_HEADER + """
define i32 @main() {
entry:
  %v = call %Value* @lambda_box_int(i64 7)
  br i1 true, label %then, label %else
then:
  call void @lambda_release(%Value* %v)
  br label %merge
else:
  br label %merge
merge:
  call void @lambda_release(%Value* %v)
  ret i32 0
}
"""

# Handcrafted default-mode (inline-RC) IR with the compiler's release fast-path
# pattern emitted twice for the same freshly boxed value: the second one is a
# provable double drop.
INLINE_DOUBLE_RELEASE_IR = """\
%Value = type { i32, i32, i64, i8* }

declare %Value* @lambda_box_int(i64)
declare void @lambda_release_zero(%Value*)

define i32 @main() {
entry:
  %v = call %Value* @lambda_box_int(i64 7)
  %a0 = getelementptr %Value, %Value* %v, i32 0, i32 1
  %a1 = load i32, i32* %a0
  %a2 = icmp sgt i32 %a1, 0
  %a3 = sub i32 %a1, 1
  %a4 = select i1 %a2, i32 %a3, i32 %a1
  store i32 %a4, i32* %a0
  %a5 = icmp eq i32 %a4, 0
  %a6 = and i1 %a2, %a5
  br i1 %a6, label %rc_free0, label %rc_done1
rc_free0:
  call void @lambda_release_zero(%Value* %v)
  br label %rc_done1
rc_done1:
  %b0 = getelementptr %Value, %Value* %v, i32 0, i32 1
  %b1 = load i32, i32* %b0
  %b2 = icmp sgt i32 %b1, 0
  %b3 = sub i32 %b1, 1
  %b4 = select i1 %b2, i32 %b3, i32 %b1
  store i32 %b4, i32* %b0
  %b5 = icmp eq i32 %b4, 0
  %b6 = and i1 %b2, %b5
  br i1 %b6, label %rc_free2, label %rc_done3
rc_free2:
  call void @lambda_release_zero(%Value* %v)
  br label %rc_done3
rc_done3:
  ret i32 0
}
"""

NULL_CLOSURE_IR = IR_HEADER + """
define i32 @main() {
entry:
  call void @lambda_check_function(%Value* null)
  ret i32 0
}
"""

NULL_HO_CLOSURE_IR = IR_HEADER + """
declare %Value* @lambda_op_pmap(%Value*, %Value*)

define i32 @main() {
entry:
  %list = call %Value* @lambda_op_pmap(%Value* null, %Value* null)
  ret i32 0
}
"""

NULL_INTERNAL_CLOSURE_IR = IR_HEADER + """
define internal void @use_closure(%Value* %f) {
entry:
  call void @lambda_check_function(%Value* %f)
  ret void
}

define i32 @main() {
entry:
  call void @use_closure(%Value* null)
  ret i32 0
}
"""


def _unguarded_indirect_call_ir() -> str:
    return IR_HEADER + """
define i32 @main() {
entry:
  %cl = call %Value* @lambda_make_closure(i8* null, i8* null)
  %code_p = getelementptr %Value, %Value* %cl, i32 0, i32 3
  %code = load i8*, i8** %code_p
  %env_p = getelementptr %Value, %Value* %cl, i32 0, i32 2
  %env_i = load i64, i64* %env_p
  %env = inttoptr i64 %env_i to i8*
  %fnp = bitcast i8* %code to %Value* (i8*, %Value*)*
  %res = call %Value* %fnp(i8* %env, %Value* %cl)
  ret i32 0
}
"""


# ---------------------------------------------------------------------------
# generated IR is accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative_source",
    [
        "tests/core/hello.lambda",
        "tests/core/hof.lambda",
        "tests/closures/fix.lambda",
        "tests/lists/lists.lambda",
    ],
)
def test_explicit_rc_ir_is_verified(tmp_path: Path,
                                    relative_source: str) -> None:
    source = ROOT / relative_source
    name = source.stem + "_" + source.parent.name
    ll = _build_explicit_rc(tmp_path, source, name)
    proc = _run_verifier(str(ll))
    assert proc.returncode == 0, (
        f"verifier rejected compiler output for {relative_source}:\n"
        f"{proc.stdout}\n{proc.stderr}")
    assert "RESULT: VERIFIED" in proc.stdout, proc.stdout


def test_hof_explicit_rc_ir_has_rc_calls(tmp_path: Path) -> None:
    """Guard the positive test: the IR must actually exercise retain/release."""
    ll = _build_explicit_rc(tmp_path, ROOT / "tests" / "core" / "hof.lambda",
                            "hof")
    text = ll.read_text(encoding="utf-8")
    assert "call void @lambda_retain(%Value*" in text
    assert "call void @lambda_release(%Value*" in text


@pytest.mark.parametrize(
    "relative_source",
    [
        "tests/core/hello.lambda",
        "tests/core/hof.lambda",
        "tests/closures/fix.lambda",
        "tests/lists/lists.lambda",
        "tests/lists/listchurn.lambda",
        "tests/data/adt_tree.lambda",
    ],
)
def test_default_inline_rc_ir_is_verified(tmp_path: Path,
                                         relative_source: str) -> None:
    source = ROOT / relative_source
    name = "default_" + source.stem + "_" + source.parent.name
    ll = _build_default_rc(tmp_path, source, name)
    proc = _run_verifier(str(ll))
    assert proc.returncode == 0, (
        f"verifier rejected default (inline-RC) compiler output for "
        f"{relative_source}:\n{proc.stdout}\n{proc.stderr}")
    assert "RESULT: VERIFIED" in proc.stdout, proc.stdout


def test_hof_default_rc_ir_uses_inline_patterns(tmp_path: Path) -> None:
    """Guard the default-mode positive test: hof must contain inline RC."""
    ll = _build_default_rc(tmp_path, ROOT / "tests" / "core" / "hof.lambda",
                           "hof_default")
    text = ll.read_text(encoding="utf-8")
    assert "call void @lambda_retain(%Value*" not in text
    assert "lambda_release_zero" in text
    proc = _run_verifier(str(ll), "--json")
    assert proc.returncode == 0, proc.stdout
    stats = json.loads(proc.stdout)["stats"]
    assert stats["inline_retains"] >= 1, stats
    assert stats["inline_releases"] >= 1, stats
    assert stats["retains"] == 0 and stats["releases"] == 0, stats


# ---------------------------------------------------------------------------
# handcrafted negative fixtures
# ---------------------------------------------------------------------------


def test_double_release_is_detected(tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "double_release.ll", DOUBLE_RELEASE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "VIOLATION" in proc.stdout
    assert "double-drop" in proc.stdout
    assert "RESULT: VIOLATION" in proc.stdout


def test_inline_double_release_is_detected(tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "inline_double_release.ll",
                     INLINE_DOUBLE_RELEASE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "double-drop" in proc.stdout
    assert "RESULT: VIOLATION" in proc.stdout


def test_balanced_release_is_verified(tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "balanced.ll", BALANCED_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 0, proc.stdout
    assert "RESULT: VERIFIED" in proc.stdout


def test_release_dead_on_one_branch_is_detected(tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "branch_double.ll", BRANCH_DOUBLE_RELEASE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "double-drop" in proc.stdout


def test_explicit_null_closure_is_detected(tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "null_closure.ll", NULL_CLOSURE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "null-closure" in proc.stdout


def test_null_function_argument_to_higher_order_primitive_is_detected(
        tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "null_ho.ll", NULL_HO_CLOSURE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "null-closure" in proc.stdout
    assert "lambda_op_pmap" in proc.stdout


def test_null_function_argument_to_internal_parameter_is_detected(
        tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "null_internal.ll", NULL_INTERNAL_CLOSURE_IR)
    proc = _run_verifier(str(path))
    assert proc.returncode == 1, proc.stdout
    assert "null-closure" in proc.stdout
    assert "use_closure" in proc.stdout


# ---------------------------------------------------------------------------
# unverifiable constructs are reported but do not fail
# ---------------------------------------------------------------------------


def test_unguarded_indirect_call_is_unverified_not_failed(
        tmp_path: Path) -> None:
    path = _write_ir(tmp_path, "no_guard.ll", _unguarded_indirect_call_ir())
    proc = _run_verifier(str(path))
    assert proc.returncode == 0, proc.stdout
    assert "unverified" in proc.stdout
    assert "RESULT: CLEAN-WITH-UNVERIFIED" in proc.stdout
    # --strict promotes unverified constructs to a failure.
    strict = _run_verifier(str(path), "--strict")
    assert strict.returncode == 3, strict.stdout


def test_unrecognised_function_body_is_unverified(tmp_path: Path) -> None:
    ir = IR_HEADER + """
define i32 @main() {
entry:
  indirectbr i8* null, [label %entry]
}
"""
    path = _write_ir(tmp_path, "indirectbr.ll", ir)
    proc = _run_verifier(str(path))
    assert proc.returncode == 0, proc.stdout
    assert "unsupported-function" in proc.stdout


def test_unrecognised_inline_pattern_is_unverified_not_failed(
        tmp_path: Path) -> None:
    """An inline fast-path shape the verifier does not know must not fail."""
    ir = """\
%Value = type { i32, i32, i64, i8* }
declare %Value* @lambda_box_int(i64)

define i32 @main() {
entry:
  %v = call %Value* @lambda_box_int(i64 7)
  %a = getelementptr %Value, %Value* %v, i32 0, i32 1
  %b = load i32, i32* %a
  %c = icmp sgt i32 %b, 0
  %d = mul i32 %b, 1
  %e = select i1 %c, i32 %d, i32 %b
  store i32 %e, i32* %a
  ret i32 0
}
"""
    path = _write_ir(tmp_path, "odd_inline.ll", ir)
    proc = _run_verifier(str(path))
    assert proc.returncode == 0, proc.stdout
    assert "inline-rc-unrecognised" in proc.stdout
    assert "RESULT: CLEAN-WITH-UNVERIFIED" in proc.stdout
    strict = _run_verifier(str(path), "--strict")
    assert strict.returncode == 3, strict.stdout


# ---------------------------------------------------------------------------
# CLI shape
# ---------------------------------------------------------------------------


def test_json_report(tmp_path: Path) -> None:
    bad = _write_ir(tmp_path, "bad.ll", DOUBLE_RELEASE_IR)
    proc = _run_verifier(str(bad), "--json")
    assert proc.returncode == 1, proc.stdout
    data = json.loads(proc.stdout)
    assert data["status"] == "violation"
    assert data["ok"] is False
    assert data["violations"]
    assert data["violations"][0]["kind"] == "double-drop"
    good = _write_ir(tmp_path, "good.ll", BALANCED_IR)
    proc = _run_verifier(str(good), "--json")
    assert proc.returncode == 0, proc.stdout
    assert json.loads(proc.stdout)["status"] == "verified"


def test_missing_file_reports_usage_error(tmp_path: Path) -> None:
    proc = _run_verifier(str(tmp_path / "does_not_exist.ll"))
    assert proc.returncode == 2
    assert "error" in proc.stderr.lower()


def test_non_ir_file_fails_cleanly(tmp_path: Path) -> None:
    path = tmp_path / "not_ir.ll"
    path.write_text("hello, this is not LLVM IR\n", encoding="utf-8")
    proc = _run_verifier(str(path))
    assert proc.returncode == 2
    assert proc.stderr


# ---------------------------------------------------------------------------
# Arena RC checks
# ---------------------------------------------------------------------------

ARENA_IR_HEADER = """\
%Value = type { i32, i32, i64, i8* }
%AdtArena = type { i64, i64, i64, i64*, i64, i64, i64*, i64*, i64, i64, i64, i64, i64, i64, i64, i64, i64, i64, i64, i64**, i64, i64, i64**, i32 }

@g_arena = internal global %AdtArena* null

declare i64 @lambda_arena_alloc(%AdtArena*, i64)
declare void @lambda_arena_retain(%AdtArena*, i64)
declare i64 @lambda_arena_dec(%AdtArena*, i64)
declare void @lambda_arena_reclaim(%AdtArena*, i64)
declare void @lambda_arena_make_immortal(%AdtArena*, i64)
declare void @lambda_arena_drop(%AdtArena*, i8*, i64)
declare void @free_step(%AdtArena*, i64)
"""


def test_arena_balanced_retain_and_drop_verifies(tmp_path: Path) -> None:
    ir = ARENA_IR_HEADER + """
define i64 @ok(%AdtArena* %a) {
entry:
  %id = call i64 @lambda_arena_alloc(%AdtArena* %a, i64 1)
  call void @lambda_arena_retain(%AdtArena* %a, i64 %id)
  %step = bitcast void (%AdtArena*, i64)* @free_step to i8*
  call void @lambda_arena_drop(%AdtArena* %a, i8* %step, i64 %id)
  call void @lambda_arena_drop(%AdtArena* %a, i8* %step, i64 %id)
  ret i64 0
}
"""
    path = _write_ir(tmp_path, "arena_ok.ll", ir)
    proc = _run_verifier(str(path), "--strict")
    assert proc.returncode == 0, proc.stdout


def test_arena_double_drop_is_rejected(tmp_path: Path) -> None:
    ir = ARENA_IR_HEADER + """
define i64 @bad_drop(%AdtArena* %a) {
entry:
  %id = call i64 @lambda_arena_alloc(%AdtArena* %a, i64 1)
  %step = bitcast void (%AdtArena*, i64)* @free_step to i8*
  call void @lambda_arena_drop(%AdtArena* %a, i8* %step, i64 %id)
  call void @lambda_arena_drop(%AdtArena* %a, i8* %step, i64 %id)
  ret i64 0
}
"""
    path = _write_ir(tmp_path, "arena_double_drop.ll", ir)
    proc = _run_verifier(str(path), "--json")
    assert proc.returncode == 1, proc.stdout
    data = json.loads(proc.stdout)
    assert any(v["kind"] == "double-drop" for v in data["violations"])


def test_arena_double_reclaim_is_rejected(tmp_path: Path) -> None:
    ir = ARENA_IR_HEADER + """
define void @bad_reclaim(%AdtArena* %a, i64 %id) {
entry:
  call void @lambda_arena_reclaim(%AdtArena* %a, i64 %id)
  call void @lambda_arena_reclaim(%AdtArena* %a, i64 %id)
  ret void
}
"""
    path = _write_ir(tmp_path, "arena_double_reclaim.ll", ir)
    proc = _run_verifier(str(path), "--json")
    assert proc.returncode == 1, proc.stdout
    data = json.loads(proc.stdout)
    assert any(v["kind"] == "double-drop" for v in data["violations"])


def test_arena_null_operand_and_return_after_drop_rejected(
        tmp_path: Path) -> None:
    ir = ARENA_IR_HEADER + """
define i64 @bad_ops(%AdtArena* %a) {
entry:
  %id = call i64 @lambda_arena_alloc(%AdtArena* %a, i64 1)
  call void @lambda_arena_drop(%AdtArena* %a, i8* null, i64 %id)
  ret i64 %id
}
"""
    path = _write_ir(tmp_path, "arena_bad_ops.ll", ir)
    proc = _run_verifier(str(path), "--json")
    assert proc.returncode == 1, proc.stdout
    data = json.loads(proc.stdout)
    kinds = {v["kind"] for v in data["violations"]}
    assert "operand-shape" in kinds
    assert "return-after-drop" in kinds
