#!/usr/bin/env python3
"""Strict compile/link checks for the extracted C runtime (T0.1 / T0.2).

The Lambda runtime used to be embedded as C string literals inside
``runtime.py``/``runtime_ext.py``, which made it impossible to compile or
lint with ordinary C tooling.  It now lives in ``csrc/`` as modular C files
bundled by ``runtime.py`` for the content-hashed object cache in
``lambda.py``.  This script is the warning gate for that layout:

1. Every ``csrc/*.c`` file compiles standalone (validating
   ``#include "runtime.h"`` and the ``-I csrc`` include path) with::

       clang -std=c11 -Wall -Wextra -Wunused-function -Wunused-variable \
             -Wmissing-prototypes -Wstrict-prototypes -Wunreachable-code -Werror

   in both CPU mode and ``-DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1`` mode.
2. The concatenated bundle from ``runtime.load_runtime_bundle()`` compiles
   with the same flags in both modes.
3. The bundle contains the runtime header exactly once and no leftover
   ``#include "runtime.h"`` line (the include-stripping contract).
4. The bundle links with a tiny harness into a real executable and runs, in
   both modes (a ``-c`` compile cannot catch duplicate definitions or missing
   symbols; the link can).
5. The experimental GPU backend is compiled out of normal builds: the CPU
   object contains no NVRTC/CUDA/LAMBDA_GPU strings while the GPU-mode object
   does, so a plain executable cannot accidentally activate it.
6. The experimental GPU entry points execute correctly and degrade cleanly:
   a CPU-mode build ignores ``LAMBDA_GPU=1``, a GPU-mode build without
   ``LAMBDA_GPU=1`` never touches CUDA, and a GPU-mode build with
   ``LAMBDA_GPU=1`` produces correct results on real CUDA hardware or falls
   back to the CPU implementation (leaving no live Values behind) when NVRTC,
   a device, or the kernel is unavailable.

Usage::

    python .github/scripts/check_runtime_warnings.py [--clang PATH]
                                                    [--keep] [--json]

Exit status is 0 only when every check passes.  A missing clang is a failure
(CI installs clang); ``tests/test_runtime_warnings.py`` skips instead.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
CSRC_DIR = ROOT / "csrc"

# `-Wunreachable-code` is part of the T0.1 acceptance sweep; clang accepts it
# alongside the documented -Wall/-Wextra/-Wunused-function/-Wunused-variable.
STRICT_CFLAGS: Tuple[str, ...] = (
    "-std=c11",
    "-Wall",
    "-Wextra",
    "-Wunused-function",
    "-Wunused-variable",
    "-Wmissing-prototypes",
    "-Wstrict-prototypes",
    "-Wunreachable-code",
)
GPU_DEFINE = "-DLAMBDA_ENABLE_EXPERIMENTAL_GPU=1"
BUNDLE_NAME = "runtime_bundle.c"
HARNESS_NAME = "runtime_harness.c"
HARNESS_SOURCE = """\
#include "runtime.h"

int main(void) {
    lambda_runtime_init();
    Value *v = lambda_box_int(42);
    if (lambda_get_int(v) != 42) return 2;
    lambda_release(v);
    Value *a = lambda_arrayf_new(4, 1.5);
    if (lambda_arrayf_length(a) != 4) return 3;
    if (lambda_arrayf_get(a, 3) != 1.5) return 4;
    lambda_release(a);
    lambda_flush();
    return 0;
}
"""

# Exercises lambda_gpu_arrayf_pmap()/lambda_gpu_arrayf_pmap1() directly.  The
# kernels are valid CUDA so the GPU build runs them for real on CUDA hardware;
# on machines without NVRTC/a device (or older architectures) the runtime must
# fall back to the CPU path.  Both paths compute the same values (out[i] = i +
# 0.5), so the harness verifies identical results either way and checks that
# the fallback left no live Values.  LAMBDA_THREADS=1 keeps the check focused
# on the GPU entry points (the plain build's parallel pmap path is covered by
# the dedicated parallel suites).
GPU_HARNESS_SOURCE = """\
#include "runtime.h"

static Value *gpu_test_fn(void *env, Value *arg) {
    (void)env;
    double x = (double)arg->i + 0.5;
    lambda_release(arg); /* pmap passes an owned argument */
    return lambda_box_float(x);
}

static const char *pmap_kernel =
    "extern \\"C\\" __global__ void pmap(double* out, long long n) {"
    " long long i = (long long)blockIdx.x * blockDim.x + threadIdx.x;"
    " if (i < n) out[i] = (double)i + 0.5; }";

static const char *pmap1_kernel =
    "extern \\"C\\" __global__ void pmap(double* out, const double* in0,"
    " long long n) { long long i = (long long)blockIdx.x * blockDim.x +"
    " threadIdx.x; if (i < n) out[i] = in0[i] + 0.5; }";

int main(void) {
    const int64_t n = 2000000; /* above the GPU dispatch threshold */
    lambda_runtime_init();
    Value *f = lambda_make_closure((void *)gpu_test_fn, NULL);
    Value *out = lambda_gpu_arrayf_pmap(f, n, pmap_kernel);
    if (!out || out->tag != TAG_ARRAYF || out->i != n) return 2;
    if (lambda_arrayf_get(out, 0) != 0.5) return 3;
    if (lambda_arrayf_get(out, 7) != 7.5) return 4;
    lambda_release(out);
    Value *in0 = lambda_arrayf_new(n, 0.0);
    for (int64_t i = 0; i < n; i++) lambda_arrayf_set(in0, i, (double)i);
    Value *f2 = lambda_make_closure((void *)gpu_test_fn, NULL);
    Value *out2 = lambda_gpu_arrayf_pmap1(f2, n, pmap1_kernel, in0);
    lambda_release(in0);
    if (!out2 || out2->tag != TAG_ARRAYF || out2->i != n) return 5;
    if (lambda_arrayf_get(out2, 7) != 7.5) return 6;
    lambda_release(out2);
    if (live_values != 0) {
        fprintf(stderr, "gpu fallback leaked: live=%lld\\n",
                (long long)live_values);
        return 7;
    }
    lambda_flush();
    printf("gpu path ok\\n");
    return 0;
}
"""


class CheckFailure(RuntimeError):
    """A strict compile/link/manifest check failed."""


def _run(cmd: Sequence[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd), cwd=str(cwd) if cwd else None, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )


def _describe_failure(prefix: str, proc: subprocess.CompletedProcess) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    if not detail:
        detail = f"exit code {proc.returncode}"
    return f"{prefix}\n{detail}"


def find_clang(explicit: Optional[str] = None) -> Optional[str]:
    """Return the clang executable path, or None when unavailable."""
    if explicit:
        path = shutil.which(explicit) or (explicit if Path(explicit).is_file() else None)
        return path
    return shutil.which("clang")


def load_runtime_module():
    """Import the repository's runtime.py manifest by path."""
    path = ROOT / "runtime.py"
    spec = importlib.util.spec_from_file_location("lambda_runtime_manifest", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise CheckFailure(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def platform_flags() -> List[str]:
    if os.name == "nt":
        return ["-luser32", "-lgdi32"]
    flags = ["-lm", "-pthread"]
    if sys.platform.startswith("linux"):
        flags.append("-ldl")
    return flags


def compile_flags(gpu: bool) -> List[str]:
    flags = list(STRICT_CFLAGS) + ["-Werror"]
    if gpu:
        flags.append(GPU_DEFINE)
    return flags


# ---------------------------------------------------------------------------
# Checks.  Each function raises CheckFailure on the first problem and returns
# a short human-readable success description.
# ---------------------------------------------------------------------------

def _param_count(text: str) -> int:
    """Number of top-level parameters in a C/LLVM parameter list."""
    text = text.strip()
    if not text or text == "void":
        return 0
    count, depth, has_content = 1, 0, False
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            count += 1
        if not ch.isspace():
            has_content = True
    return count if has_content else 0


def _ir_declarations(ir_decls: str) -> Dict[str, int]:
    """Map every ``declare ... @lambda_*`` name to its parameter count."""
    decls: Dict[str, int] = {}
    pattern = re.compile(r"^declare\s+[^@\n]*@(lambda_\w+)\s*\((.*)\)\s*$",
                         re.MULTILINE)
    for match in pattern.finditer(ir_decls):
        decls[match.group(1)] = _param_count(match.group(2))
    return decls


def _header_prototypes(header_text: str) -> Dict[str, int]:
    """Map every ``lambda_*`` prototype in runtime.h to its parameter count."""
    text = re.sub(r"/\*.*?\*/", "", header_text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    protos: Dict[str, int] = {}
    pattern = re.compile(r"\b(lambda_\w+)\s*\(")
    for match in pattern.finditer(text):
        name = match.group(1)
        i = match.end()
        depth = 1
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
        body = text[match.end():i - 1]
        rest = text[i:].lstrip()
        if not rest.startswith(";"):
            continue  # function definition body, not a prototype
        protos[name] = _param_count(body)
    return protos


def check_ir_abi() -> List[str]:
    """IR declarations must match the C prototypes they bind to.

    A wrong parameter count is not caught on every platform (clang versions
    disagree about how strictly a call must match its declaration), so check
    the two sources of truth directly.
    """
    runtime = load_runtime_module()
    ir = _ir_declarations(runtime.RUNTIME_IR_DECLS)
    header = _header_prototypes(
        (Path(runtime.CSRC_DIR) / "runtime.h").read_text(encoding="utf-8"))
    if not ir:
        raise CheckFailure("could not parse any @lambda_* IR declarations")
    problems = []
    for name in sorted(set(ir) & set(header)):
        if ir[name] != header[name]:
            problems.append(
                f"{name}: IR declares {ir[name]} parameter(s), "
                f"runtime.h has {header[name]}")
    if problems:
        raise CheckFailure(
            "RUNTIME_IR_DECLS disagrees with csrc/runtime.h:\n  "
            + "\n  ".join(problems))
    declared = len(set(ir) & set(header))
    return [f"ir abi: {declared} shared declarations match csrc/runtime.h"]


def check_manifest() -> List[str]:
    """The Python manifest and csrc/ must describe exactly the same files."""
    runtime = load_runtime_module()
    messages: List[str] = []

    csrc = Path(runtime.CSRC_DIR)
    if not csrc.is_dir():
        raise CheckFailure(f"runtime.py CSRC_DIR does not exist: {csrc}")
    present_c = {p.name for p in csrc.glob("*.c")}
    present_h = {p.name for p in csrc.glob("*.h")}
    sources = set(runtime.RUNTIME_SOURCES)
    headers = set(runtime.RUNTIME_HEADERS)
    if present_c != sources:
        raise CheckFailure(
            f"csrc/*.c and runtime.RUNTIME_SOURCES differ: "
            f"missing from manifest={sorted(present_c - sources)}, "
            f"missing on disk={sorted(sources - present_c)}")
    if present_h != headers:
        raise CheckFailure(
            f"csrc/*.h and runtime.RUNTIME_HEADERS differ: "
            f"missing from manifest={sorted(present_h - headers)}, "
            f"missing on disk={sorted(headers - present_h)}")
    paths = runtime.runtime_source_paths()
    if len(paths) != len(runtime.RUNTIME_SOURCES) or not all(p.is_file() for p in paths):
        raise CheckFailure("runtime_source_paths() did not resolve every source file")
    messages.append(
        f"manifest: {len(runtime.RUNTIME_SOURCES)} C sources + "
        f"{len(runtime.RUNTIME_HEADERS)} header(s) match csrc/")
    return messages


def check_bundle_text() -> List[str]:
    """The bundle must include the header once and strip per-file includes."""
    runtime = load_runtime_module()
    bundle = runtime.load_runtime_bundle()
    if runtime.RUNTIME_C != bundle:
        raise CheckFailure(
            "runtime.RUNTIME_C and runtime.load_runtime_bundle() disagree; "
            "the cached bundle is stale")
    if '#include "runtime.h"' in bundle:
        raise CheckFailure(
            "bundle still contains '#include \"runtime.h\"'; the header must "
            "be prepended exactly once")
    guard_count = bundle.count("LAMBDA_RUNTIME_H")
    if guard_count != 3:  # #ifndef, #define, trailing comment
        raise CheckFailure(
            f"bundle contains {guard_count} LAMBDA_RUNTIME_H references, "
            f"expected 3 (header included exactly once)")
    if bundle.count("struct Value {") != 1:
        raise CheckFailure("bundle must define struct Value exactly once")
    marker_count = bundle.count("bundled runtime source: csrc/")
    if marker_count != len(runtime.RUNTIME_SOURCES):
        raise CheckFailure(
            f"bundle has {marker_count} per-source markers, expected "
            f"{len(runtime.RUNTIME_SOURCES)}")
    value_decl = "%Value = type { i32, i32, i64, i8* }"
    if value_decl not in runtime.RUNTIME_IR_DECLS:
        raise CheckFailure(
            "RUNTIME_IR_DECLS no longer declares the %Value layout mirrored "
            "by csrc/runtime.h")
    return [f"bundle: 1 header, {marker_count} sources, include lines stripped"]


def write_bundle(workdir: Path) -> Path:
    runtime = load_runtime_module()
    path = workdir / BUNDLE_NAME
    path.write_text(runtime.load_runtime_bundle(), encoding="utf-8", newline="\n")
    return path


def compile_standalone(clang: str, workdir: Path, gpu: bool) -> str:
    """Compile every csrc source on its own with -I csrc (both GPU modes)."""
    mode = "gpu" if gpu else "cpu"
    outdir = workdir / f"standalone_{mode}"
    outdir.mkdir(parents=True, exist_ok=True)
    runtime = load_runtime_module()
    for path in runtime.runtime_source_paths():
        obj = outdir / (path.stem + ".o")
        cmd = [clang, *compile_flags(gpu), "-I", str(CSRC_DIR),
               "-c", str(path), "-o", str(obj)]
        proc = _run(cmd)
        if proc.returncode != 0:
            raise CheckFailure(_describe_failure(
                f"standalone compile failed: {path.name} ({mode})", proc))
    return f"standalone: {len(runtime.RUNTIME_SOURCES)} sources compiled ({mode})"


def compile_bundle(clang: str, workdir: Path, gpu: bool) -> Path:
    """Compile the concatenated bundle; return the object path."""
    mode = "gpu" if gpu else "cpu"
    source = write_bundle(workdir)
    obj = workdir / f"bundle_{mode}.o"
    cmd = [clang, *compile_flags(gpu), "-c", str(source), "-o", str(obj)]
    proc = _run(cmd)
    if proc.returncode != 0:
        raise CheckFailure(_describe_failure(f"bundle compile failed ({mode})", proc))
    return obj


def link_and_run(clang: str, workdir: Path, gpu: bool) -> str:
    """Link the bundle with a harness into an executable and run it."""
    mode = "gpu" if gpu else "cpu"
    source = write_bundle(workdir)
    harness = workdir / HARNESS_NAME
    harness.write_text(HARNESS_SOURCE, encoding="utf-8", newline="\n")
    exe = workdir / f"runtime_harness_{mode}"
    if os.name == "nt":
        exe = exe.with_suffix(".exe")
    cmd = [clang, *compile_flags(gpu), "-O1", "-I", str(CSRC_DIR),
           str(harness), str(source), "-o", str(exe), *platform_flags()]
    proc = _run(cmd)
    if proc.returncode != 0:
        raise CheckFailure(_describe_failure(
            f"bundle+harness link failed ({mode})", proc))
    run = _run([str(exe)])
    if run.returncode != 0:
        raise CheckFailure(_describe_failure(
            f"bundle+harness executable failed ({mode}, exit {run.returncode})",
            run))
    return f"link/run: CPU harness exit 0 ({mode})"


def check_gpu_codegen_gate(cpu_obj: Path, gpu_obj: Path) -> str:
    """A normal build may not carry any GPU loader strings."""
    cpu = cpu_obj.read_bytes()
    gpu = gpu_obj.read_bytes()
    forbidden = (b"nvrtc", b"nvcuda", b"LAMBDA_GPU")
    leaked = [needle.decode() for needle in forbidden if needle in cpu]
    if leaked:
        raise CheckFailure(
            "CPU-only runtime object references experimental GPU code "
            f"({', '.join(leaked)}); the backend must be compiled out without "
            f"{GPU_DEFINE}")
    missing = [needle.decode() for needle in (b"nvrtc", b"LAMBDA_GPU") if needle not in gpu]
    if missing:
        raise CheckFailure(
            "GPU-mode runtime object does not contain the expected backend "
            f"strings {missing}; the opt-in build flag was not honoured")
    return "gpu gate: CPU object has no NVRTC/CUDA strings, GPU object does"


def check_gpu_fallback(clang: str, workdir: Path) -> List[str]:
    """GPU entry points run the kernel or fall back cleanly to the CPU path."""
    harness = workdir / "gpu_fallback_harness.c"
    harness.write_text(GPU_HARNESS_SOURCE, encoding="utf-8", newline="\n")
    source = write_bundle(workdir)
    base_env = dict(os.environ)
    # Single-threaded so the check targets the GPU entry points themselves.
    base_env["LAMBDA_THREADS"] = "1"
    results = []
    for gpu in (False, True):
        mode = "gpu" if gpu else "cpu"
        exe = workdir / f"gpu_fallback_{mode}"
        if os.name == "nt":
            exe = exe.with_suffix(".exe")
        cmd = [clang, *compile_flags(gpu), "-O1", "-I", str(CSRC_DIR),
               str(harness), str(source), "-o", str(exe), *platform_flags()]
        proc = _run(cmd)
        if proc.returncode != 0:
            raise CheckFailure(_describe_failure(
                f"gpu fallback harness build failed ({mode})", proc))
        # Default environment: the entry points must work and stay quiet.
        run = subprocess.run(
            [str(exe)], capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=base_env)
        if run.returncode != 0:
            raise CheckFailure(_describe_failure(
                f"gpu fallback harness failed ({mode}, exit {run.returncode})",
                run))
        if "gpu path ok" not in run.stdout:
            raise CheckFailure(
                f"gpu fallback harness printed {run.stdout!r} ({mode})")
        if run.stderr.strip():
            raise CheckFailure(
                f"gpu fallback harness printed unexpected stderr ({mode}): "
                f"{run.stderr.strip()!r}")
        # With the runtime opt-in set, a CPU build must ignore it entirely and
        # a GPU build must either compute on the GPU or fall back cleanly.
        run = subprocess.run(
            [str(exe)], capture_output=True, text=True, encoding="utf-8",
            errors="replace", env={**base_env, "LAMBDA_GPU": "1",
                                   "LAMBDA_GPU_DEBUG": "1"})
        if run.returncode != 0:
            raise CheckFailure(_describe_failure(
                f"gpu harness failed with LAMBDA_GPU=1 ({mode}, "
                f"exit {run.returncode})", run))
        if "gpu path ok" not in run.stdout:
            raise CheckFailure(
                f"gpu harness printed {run.stdout!r} with LAMBDA_GPU=1 ({mode})")
        if not gpu:
            if run.stderr.strip():
                raise CheckFailure(
                    "CPU-only runtime printed a GPU diagnostic with "
                    f"LAMBDA_GPU=1: {run.stderr.strip()!r}; the backend must "
                    f"be compiled out without {GPU_DEFINE}")
            results.append("gpu behaviour: CPU build ignores LAMBDA_GPU=1")
        else:
            if "experimental GPU unavailable" in run.stderr:
                results.append(
                    "gpu behaviour: GPU build fell back to CPU cleanly on this "
                    "machine (no usable NVRTC/device/kernel)")
            else:
                results.append(
                    "gpu behaviour: GPU build executed the CUDA kernel path")
    return results


def run_all(clang: Optional[str] = None, keep: bool = False) -> List[str]:
    """Run every check, returning success messages; raises on first failure."""
    exe = find_clang(clang)
    if exe is None:
        raise CheckFailure(
            "clang was not found on PATH; install clang (CI installs it) or "
            "pass --clang")
    messages = check_manifest()
    messages += check_ir_abi()
    messages += check_bundle_text()
    workdir = Path(tempfile.mkdtemp(prefix="lambda-runtime-check-"))
    try:
        for gpu in (False, True):
            messages.append(compile_standalone(exe, workdir, gpu))
        cpu_obj = compile_bundle(exe, workdir, gpu=False)
        gpu_obj = compile_bundle(exe, workdir, gpu=True)
        messages.append(f"bundle: compiled CPU and GPU objects with {' '.join(STRICT_CFLAGS)} -Werror")
        messages.append(link_and_run(exe, workdir, gpu=False))
        messages.append(link_and_run(exe, workdir, gpu=True))
        messages.append(check_gpu_codegen_gate(cpu_obj, gpu_obj))
        messages.extend(check_gpu_fallback(exe, workdir))
    finally:
        if keep:
            print(f"kept check workspace: {workdir}", file=sys.stderr)
        else:
            shutil.rmtree(workdir, ignore_errors=True)
    return messages


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--clang", default=None, help="clang executable to use")
    parser.add_argument("--keep", action="store_true",
                        help="keep the temporary check workspace")
    parser.add_argument("--json", action="store_true",
                        help="print machine-readable results")
    args = parser.parse_args(argv)
    try:
        messages = run_all(clang=args.clang, keep=args.keep)
    except CheckFailure as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ok": True, "checks": messages}, indent=2))
    else:
        for message in messages:
            print(f"ok: {message}")
        print("runtime warnings check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
