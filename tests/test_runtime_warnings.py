"""Strict C-runtime warning, link, and startup checks (T0.1 / T0.2).

The embedded C runtime was extracted from ``runtime.py``/``runtime_ext.py``
into the modular ``csrc/`` sources.  These tests keep that layout healthy:

* every ``csrc/*.c`` compiles standalone (``#include "runtime.h"`` resolves
  through ``-I csrc``) and as the single concatenated bundle produced by
  ``runtime.py``, with clang's strict warning set promoted to errors, in both
  CPU and ``-DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1`` modes;
* the bundle links into a real executable (duplicate definitions are link
  errors, not compile errors) and that executable runs;
* a normal CPU build contains no NVRTC/CUDA strings, so the experimental GPU
  backend cannot be activated without the explicit build flag, and the GPU
  entry points either execute the CUDA kernel (on CUDA hardware) or fall back
  to the CPU implementation with identical results;
* the driver's content-hashed runtime object cache is reused, a compiled
  program starts and prints normally, and the native stack-overflow
  diagnostic still exits 70 with the documented message.

They skip cleanly when clang is not installed (the shared checker lives in
``.github/scripts/check_runtime_warnings.py``; run it directly in CI).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECKER_PATH = ROOT / ".github" / "scripts" / "check_runtime_warnings.py"
LAMBDA = ROOT / "lambda.py"
HELLO = ROOT / "tests" / "core" / "hello.lambda"

pytestmark = pytest.mark.skipif(
    shutil.which("clang") is None,
    reason="clang is required to check the C runtime sources",
)


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_runtime_warnings", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def checker() -> ModuleType:
    return _load_checker()


@pytest.fixture(scope="module")
def clang(checker: ModuleType) -> str:
    exe = checker.find_clang()
    if exe is None:  # pragma: no cover - the module-level skip covers this
        pytest.skip("clang not available")
    return exe


def _run(cmd, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", **kwargs)


# ---------------------------------------------------------------------------
# Layout / bundle contract
# ---------------------------------------------------------------------------

def test_manifest_and_csrc_agree(checker: ModuleType) -> None:
    messages = checker.check_manifest()
    assert messages


def test_bundle_include_contract(checker: ModuleType) -> None:
    messages = checker.check_bundle_text()
    assert messages


# ---------------------------------------------------------------------------
# Strict clang compilation: standalone sources and the bundle, CPU + GPU
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("gpu", [False, True], ids=["cpu", "gpu"])
def test_csrc_sources_compile_standalone(checker, clang, tmp_path, gpu) -> None:
    messages = checker.compile_standalone(clang, tmp_path, gpu)
    assert messages


@pytest.mark.parametrize("gpu", [False, True], ids=["cpu", "gpu"])
def test_runtime_bundle_compiles(checker, clang, tmp_path, gpu) -> None:
    obj = checker.compile_bundle(clang, tmp_path, gpu)
    assert obj.is_file() and obj.stat().st_size > 0


@pytest.mark.parametrize("gpu", [False, True], ids=["cpu", "gpu"])
def test_runtime_bundle_links_and_runs(checker, clang, tmp_path, gpu) -> None:
    messages = checker.link_and_run(clang, tmp_path, gpu)
    assert messages


def test_gpu_backend_compiled_out_without_opt_in(checker, clang, tmp_path) -> None:
    cpu_obj = checker.compile_bundle(clang, tmp_path, gpu=False)
    gpu_obj = checker.compile_bundle(clang, tmp_path, gpu=True)
    messages = checker.check_gpu_codegen_gate(cpu_obj, gpu_obj)
    assert messages


def test_gpu_entry_points_run_or_fall_back_cleanly(checker, clang, tmp_path) -> None:
    """GPU build runs the CUDA kernel where available, else the CPU fallback.

    Both paths must return identical results (the harness checks that) and the
    CPU-only build must ignore ``LAMBDA_GPU=1`` entirely.
    """
    messages = checker.check_gpu_fallback(clang, tmp_path)
    assert messages
    assert any("gpu behaviour" in message for message in messages)


# ---------------------------------------------------------------------------
# Driver smoke: content-hashed runtime object cache, program startup, and the
# native stack-overflow diagnostic.
# ---------------------------------------------------------------------------

def _build(source: Path, exe: Path, env: Optional[Dict[str, str]] = None,
           *flags: str) -> subprocess.CompletedProcess:
    return _run([sys.executable, str(LAMBDA), str(source), "-o", str(exe),
                 *flags], env=env, timeout=300)


def _exe_for(exe: Path) -> Path:
    if sys.platform == "win32" and exe.suffix.lower() != ".exe":
        return exe.with_suffix(".exe")
    return exe


def test_runtime_object_cache_is_reused(tmp_path: Path) -> None:
    cache_base = tmp_path / "cache"
    env = dict(os.environ)
    if os.name == "nt":
        env["LOCALAPPDATA"] = str(cache_base)
    else:
        env["XDG_CACHE_HOME"] = str(cache_base)
    first = _build(HELLO, tmp_path / "hello_one", env, "--no-halt-warnings")
    assert first.returncode == 0, first.stderr
    cache_dir = cache_base / "lambda"
    objects = list(cache_dir.glob("runtime-*.o"))
    assert len(objects) == 1, f"expected one cached runtime object, got {objects}"
    cached = objects[0]
    assert cached.stat().st_size > 0
    stamp = cached.stat().st_mtime_ns
    second = _build(HELLO, tmp_path / "hello_two", env, "--no-halt-warnings")
    assert second.returncode == 0, second.stderr
    assert cached.stat().st_mtime_ns == stamp, "runtime object cache was rebuilt"
    objects_after = list(cache_dir.glob("runtime-*.o"))
    assert len(objects_after) == 1


def test_hello_program_starts_and_runs(tmp_path: Path) -> None:
    proc = _build(HELLO, tmp_path / "hello")
    assert proc.returncode == 0, proc.stderr
    assert "warning" not in proc.stderr.lower(), proc.stderr
    run = _run([str(_exe_for(tmp_path / "hello"))], timeout=60)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "3"


@pytest.mark.skipif(
    sys.platform != "win32" and not sys.platform.startswith("linux"),
    reason="native stack-overflow diagnostic is implemented for Windows/Linux",
)
def test_runaway_recursion_reports_stack_overflow(tmp_path: Path) -> None:
    source = tmp_path / "stack_overflow.lambda"
    source.write_text(
        "down \u2192 (\u03bbn. if (== n 0) then 0 else (+ (down (- n 1)) n))\n"
        "(down 1000000)\n",
        encoding="utf-8",
    )
    proc = _build(source, tmp_path / "stack_overflow", None, "--dynamic")
    assert proc.returncode == 0, proc.stderr
    run = _run([str(_exe_for(tmp_path / "stack_overflow"))], timeout=120)
    assert run.returncode == 70, (
        f"expected stack-overflow exit code 70, got {run.returncode}; "
        f"stderr={run.stderr!r}")
    assert "stack overflow" in run.stderr
    assert "recursion too deep" in run.stderr
    assert "invalid memory access" not in run.stderr
