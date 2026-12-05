"""Build current-vs-old runtime objects and link them with identical IR."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(r"C:\Users\mumuj\Documents\lambda")
WORK = REPO / ".tmpcheck"
OLD_RUNTIME_PY = Path(
    r"C:\Users\mumuj\Documents\deepseek-harness\default-workspace\lambda\runtime.py")
CLANG = "clang"


def extract_old_runtime() -> str:
    ns = {}
    exec(compile(OLD_RUNTIME_PY.read_text(encoding="utf-8"),
                 str(OLD_RUNTIME_PY), "exec"), ns)
    return ns["RUNTIME_C"]


def current_runtime() -> str:
    sys.path.insert(0, str(REPO))
    import runtime  # noqa: E402
    return runtime.RUNTIME_C


def compile_runtime(src_text: str, name: str) -> Path:
    src = WORK / f"{name}.c"
    src.write_text(src_text, encoding="utf-8", newline="\n")
    obj = WORK / f"{name}.o"
    cmd = [CLANG, "-O3", "-Wno-override-module", "-c", str(src), "-o", str(obj)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return obj


def link(ir: Path, obj: Path, exe: Path) -> None:
    cmd = [CLANG, "-O3", "-Wno-override-module", str(ir), str(obj), "-o", str(exe),
           "-luser32", "-lgdi32"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def main() -> int:
    ir = WORK / "nth_ir.ll"
    assert ir.is_file(), ir
    old_obj = compile_runtime(extract_old_runtime(), "runtime_old")
    new_obj = compile_runtime(current_runtime(), "runtime_new")
    link(ir, old_obj, WORK / "nth_old_rt.exe")
    link(ir, new_obj, WORK / "nth_new_rt.exe")
    print("built", WORK / "nth_old_rt.exe", WORK / "nth_new_rt.exe")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
