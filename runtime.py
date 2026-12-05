"""C runtime source-bundle provider and LLVM IR declarations for generated programs.

The C runtime sources live in ``csrc/`` as modular C files so they can be
compiled and checked individually with standard C tooling.  This module loads
and bundles them for single-object compilation and caching in ``lambda.py``,
and defines ``RUNTIME_IR_DECLS`` shared by all generated LLVM IR modules.

The bundle is a single translation unit: ``csrc/runtime.h`` is prepended once
and every ``#include "runtime.h"`` line is stripped from the copied sources.
That keeps ``clang -c`` fast (one object instead of ten) while the modular
files stay directly compilable on their own with ``-I csrc``.  Anything that
talks to the bundle must therefore keep the modular sources and this loader in
sync; ``.github/scripts/check_runtime_warnings.py`` and
``tests/test_runtime_warnings.py`` compile both layouts in CPU and
experimental-GPU modes to enforce that.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Tuple

CSRC_DIR = Path(__file__).resolve().parent / "csrc"

RUNTIME_HEADERS: Tuple[str, ...] = ("runtime.h",)
RUNTIME_SOURCES: Tuple[str, ...] = (
    "rc.c",
    "array.c",
    "arena.c",
    "string.c",
    "pmap.c",
    "io.c",
    "signals.c",
    "gui_win32.c",
    "gui_ppm.c",
    "gpu.c",
)

# Matches ``#include "runtime.h"`` with optional leading whitespace, spacing
# after '#'/include, and a trailing comment.  The extracted source must not
# leave other include forms for the header behind.
_RUNTIME_INCLUDE = re.compile(
    r'^\s*#\s*include\s*"runtime\.h"\s*(?:/\*.*?\*/|//.*)?\s*$')


def runtime_source_paths() -> Tuple[Path, ...]:
    """Return absolute paths to the modular C runtime source files."""
    return tuple(CSRC_DIR / name for name in RUNTIME_SOURCES)


def _strip_runtime_include(text: str) -> str:
    """Drop ``#include "runtime.h"`` lines from one copied runtime source."""
    return "".join(
        line for line in text.splitlines(keepends=True)
        if not _RUNTIME_INCLUDE.match(line)
    )


def load_runtime_bundle() -> str:
    """Concatenate ``csrc/runtime.h`` and ``csrc/*.c`` into a single TU.

    The header is included exactly once at the top; source files are copied
    with their own ``#include "runtime.h"`` lines removed (the bundle is
    written outside ``csrc/``, so a relative include there would not resolve).
    A per-file marker comment is inserted so clang diagnostics from the
    bundle can be mapped back to the modular source.
    """
    parts = []
    for header_name in RUNTIME_HEADERS:
        header = (CSRC_DIR / header_name).read_text(encoding="utf-8")
        parts.append(header.rstrip("\n") + "\n")
    for name in RUNTIME_SOURCES:
        text = (CSRC_DIR / name).read_text(encoding="utf-8")
        body = _strip_runtime_include(text)
        parts.append(f"\n/* ---- bundled runtime source: csrc/{name} ---- */\n")
        parts.append(body)
    bundle = "".join(parts)
    if _RUNTIME_INCLUDE.search(bundle):
        raise RuntimeError(
            "runtime bundle still contains '#include \"runtime.h\"'; "
            "the header must be included exactly once at the top")
    return bundle


# Backward-compatible bundled source string for driver cache and C test harnesses.
RUNTIME_C = load_runtime_bundle()

# Declarations shared by every generated module.  Keep %Value in sync with
# csrc/runtime.h (the header asserts the same layout at compile time).
RUNTIME_IR_DECLS = r"""
%Value = type { i32, i32, i64, i8* }

declare i8* @malloc(i64)
declare void @free(i8*)
declare i8* @getenv(i8*)
declare i32 @printf(i8*, ...)

declare void @lambda_runtime_init()
declare void @lambda_enable_binary_stdout()
declare i64 @lambda_op_write_bytes(%Value*)
declare i64 @lambda_op_write_f64s(%Value*)
declare i64 @lambda_op_write_i64s(%Value*)
declare void @lambda_stats()
declare void @lambda_flush()
declare i8* @lambda_alloc_env(i64)
declare void @lambda_free_env(i8*)

declare %Value* @lambda_box_int(i64)
declare %Value* @lambda_box_bool(i64)
declare %Value* @lambda_box_float(double)
declare %Value* @lambda_nil()
declare %Value* @lambda_cons(%Value*, %Value*)
declare %Value* @lambda_make_closure(i8*, i8*)

declare void @lambda_retain(%Value*)
declare void @lambda_release(%Value*)
declare void @lambda_release_zero(%Value*)
declare void @lambda_check_function(%Value*)
declare void @lambda_bad_enum()
declare i64 @lambda_get_int(%Value* nocapture) readonly
declare i64 @lambda_get_bool(%Value* nocapture) readonly
declare double @lambda_get_float(%Value* nocapture) readonly
declare i64 @lambda_truthy(%Value*)

declare i64 @lambda_div_i64(i64, i64)
declare i64 @lambda_mod_i64(i64, i64)
declare i64 @lambda_ftoi(double)

declare %Value* @lambda_op_add(%Value*, %Value*)
declare %Value* @lambda_op_sub(%Value*, %Value*)
declare %Value* @lambda_op_mul(%Value*, %Value*)
declare %Value* @lambda_op_div(%Value*, %Value*)
declare %Value* @lambda_op_mod(%Value*, %Value*)
declare %Value* @lambda_op_eq(%Value*, %Value*)
declare %Value* @lambda_op_lt(%Value*, %Value*)
declare %Value* @lambda_op_le(%Value*, %Value*)
declare %Value* @lambda_op_gt(%Value*, %Value*)
declare %Value* @lambda_op_ge(%Value*, %Value*)
declare %Value* @lambda_op_cons(%Value*, %Value*)
declare %Value* @lambda_op_head(%Value*)
declare %AdtArena* @lambda_arena_new(i64)
@lambda_arena_row_limit = external global i64
declare i64 @lambda_arena_mark(%AdtArena*)
declare i64 @lambda_arena_mark_edges(%AdtArena*)
declare void @lambda_arena_reset(%AdtArena*, i64, i64)
declare i64 @lambda_arena_alloc(%AdtArena*, i64)
declare i64 @lambda_arena_alloc1(%AdtArena*, i64, i64)
declare i64 @lambda_arena_alloc2(%AdtArena*, i64, i64, i64)
declare i64 @lambda_arena_alloc3(%AdtArena*, i64, i64, i64, i64)
declare i64 @lambda_arena_alloc4(%AdtArena*, i64, i64, i64, i64, i64)
declare void @lambda_arena_set(%AdtArena*, i64, i64, i64)
declare i64 @lambda_arena_get(%AdtArena*, i64, i64)
declare i64* @lambda_arena_row(%AdtArena*, i64)
declare i64 @lambda_arena_tag(%AdtArena*, i64)
declare i64 @lambda_arena_attach_list(%AdtArena*, %Value*)
declare %Value* @lambda_arena_get_list(%AdtArena*, i64)
declare void @lambda_arena_retain(%AdtArena*, i64)
declare void @lambda_arena_make_immortal(%AdtArena*, i64)
declare i64 @lambda_arena_dec(%AdtArena*, i64)
declare void @lambda_arena_reclaim(%AdtArena*, i64)
declare void @lambda_arena_enqueue_drop(%AdtArena*, i8*, i64)
declare void @lambda_arena_drop(%AdtArena*, i8*, i64)
declare void @lambda_arena_free(%AdtArena*)
declare i64 @lambda_adt_tag(%Value* nocapture) readonly
declare %Value* @lambda_adt_field(%Value*, i64)
declare %Value* @lambda_op_tail(%Value*)
declare %Value* @lambda_op_empty(%Value*)
declare %Value* @lambda_op_not(%Value*)
declare %Value* @lambda_op_and(%Value*, %Value*)
declare %Value* @lambda_op_or(%Value*, %Value*)
declare %Value* @lambda_op_int_to_str(%Value*)
declare %Value* @lambda_op_str_to_int(%Value*)
declare %Value* @lambda_op_str_to_list(%Value*)
declare %Value* @lambda_op_str_len(%Value*)
declare %Value* @lambda_op_str_append(%Value*, %Value*)
declare %Value* @lambda_op_read_file(%Value*)
declare %Value* @lambda_op_str_to_arrayb(%Value*)
declare i64 @lambda_str_byte_length(%Value* nocapture) readonly
declare i64 @lambda_str_byte_at(%Value* nocapture, i64) readonly
declare i64 @lambda_str_utf8_at(%Value* nocapture, i64) readonly
declare i64 @lambda_str_codepoint_at(%Value* nocapture, i64) readonly
declare i64 @lambda_str_codepoint_length(%Value* nocapture) readonly
declare i64 @lambda_str_valid_utf8(%Value* nocapture) readonly
declare %Value* @lambda_str_to_utf16le(%Value*)
declare %Value* @lambda_utf16le_to_str(%Value*)
declare %Value* @lambda_str_to_utf16le_bytes(%Value*)
declare %Value* @lambda_utf16le_bytes_to_str(%Value*)
declare %Value* @lambda_op_str_to_utf16le_bytes(%Value*)
declare %Value* @lambda_op_utf16le_bytes_to_str(%Value*)
declare %Value* @lambda_op_read_file_bytes(%Value*)
declare %Value* @lambda_op_str_byte_at(%Value*, %Value*)
declare %Value* @lambda_op_str_utf8_at(%Value*, %Value*)
declare %Value* @lambda_op_str_codepoint_at(%Value*, %Value*)
declare %Value* @lambda_op_str_byte_length(%Value*)
declare %Value* @lambda_op_str_codepoint_length(%Value*)
declare %Value* @lambda_op_str_valid_utf8(%Value*)
declare %Value* @lambda_op_str_to_utf16le(%Value*)
declare %Value* @lambda_op_utf16le_to_str(%Value*)
declare %Value* @lambda_op_arrayb_to_str(%Value*)
declare i64 @lambda_op_argc()
declare %Value* @lambda_op_argc_prim()
declare %Value* @lambda_op_argv(%Value*)
declare void @lambda_set_args(i64, i8**)
declare %Value* @lambda_op_print(%Value*)
declare %Value* @lambda_op_println(%Value*)
declare %Value* @lambda_fix(%Value*)

declare %Value* @lambda_arrayf_new(i64, double)
declare noalias %Value* @lambda_arrayf_new_uninit(i64)
declare %Value* @lambda_arrayi_new_uninit(i64)
declare void @lambda_array_bounds_fail()
declare double @lambda_arrayf_get_unchecked(%Value* nocapture, i64) readonly
declare double @lambda_arrayf_get(%Value* nocapture, i64) readonly
declare void @lambda_arrayf_set(%Value*, i64, double)
declare i64 @lambda_arrayf_length(%Value* nocapture) readonly
declare %Value* @lambda_arrayf_clone(%Value*)
declare %Value* @lambda_arrayf_of(%Value*)
declare %Value* @lambda_arrayi_of(%Value*)
declare %Value* @lambda_arrayb_of(%Value*)
declare %Value* @lambda_arrayi_new(i64, i64)
declare i64 @lambda_arrayi_get(%Value* nocapture, i64) readonly
declare void @lambda_arrayi_set(%Value*, i64, i64)
declare i64 @lambda_arrayi_length(%Value* nocapture) readonly
declare %Value* @lambda_arrayi_clone(%Value*)
declare %Value* @lambda_arrayb_new(i64, i64)
declare i64 @lambda_arrayb_get(%Value* nocapture, i64) readonly
declare void @lambda_arrayb_set(%Value*, i64, i64)
declare i64 @lambda_arrayi_sum(%Value* nocapture) readonly
declare double @lambda_arrayf_sum(%Value* nocapture) readonly
declare i64 @lambda_arrayb_length(%Value* nocapture) readonly
declare %Value* @lambda_arrayb_clone(%Value*)
declare %Value* @lambda_arrayg_of(%Value*)
declare %Value* @lambda_arrayg_new(i64, %Value*)
declare %Value* @lambda_arrayg_get(%Value*, i64)
declare %Value* @lambda_arrayg_set(%Value*, i64, %Value*)
declare i64 @lambda_arrayg_length(%Value* nocapture) readonly
declare %Value* @lambda_arrayg_clone(%Value*)
declare %Value* @lambda_arrayi_pmap(%Value*, i64)
declare %Value* @lambda_arrayf_pmap(%Value*, i64)
declare %Value* @lambda_arrayf_map(%Value*, i64)
declare %Value* @lambda_arrayf_pmap_into(%Value*, %Value*, i64)
declare %Value* @lambda_arrayf_require_len(%Value*, i64)
declare %Value* @lambda_arrayf_pmap_raw_loop(i8*, void (i8*, double*, i64, i64)*, i64)
declare %Value* @lambda_gpu_arrayf_pmap(%Value*, i64, i8*)
declare %Value* @lambda_gpu_arrayf_pmap1(%Value*, i64, i8*, %Value*)
declare %Value* @lambda_op_arrayi_pmap(%Value*, %Value*)
declare %Value* @lambda_op_arrayf_pmap(%Value*, %Value*)
declare i64 @lambda_op_write_file(%Value*, %Value*)
declare %Value* @lambda_arrayi_pmap_chunk(%Value*, i64, i64)
declare %Value* @lambda_op_arrayi_pmap_chunk(%Value*, %Value*, %Value*)

declare %Value* @lambda_op_arrayf_new(%Value*, %Value*)
declare %Value* @lambda_op_arrayf_of(%Value*)
declare %Value* @lambda_op_arrayi_of(%Value*)
declare %Value* @lambda_op_arrayb_of(%Value*)
declare %Value* @lambda_op_arrayf_get(%Value*, %Value*)
declare %Value* @lambda_op_arrayf_set(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_arrayf_length(%Value*)
declare %Value* @lambda_op_arrayf_clone(%Value*)
declare %Value* @lambda_op_arrayi_new(%Value*, %Value*)
declare %Value* @lambda_op_arrayi_get(%Value*, %Value*)
declare %Value* @lambda_op_arrayi_set(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_arrayi_length(%Value*)
declare %Value* @lambda_op_arrayi_clone(%Value*)
declare %Value* @lambda_op_arrayg_new(%Value*, %Value*)
declare %Value* @lambda_op_arrayg_get(%Value*, %Value*)
declare %Value* @lambda_op_arrayg_set(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_arrayg_length(%Value*)
declare %Value* @lambda_op_arrayg_clone(%Value*)
declare %Value* @lambda_op_arrayf_sum(%Value*)
declare %Value* @lambda_op_arrayi_sum(%Value*)
declare %Value* @lambda_op_arrayf_get_unchecked(%Value*, %Value*)
declare %Value* @lambda_op_arrayf_pmap_into(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_world_new(%Value*)
declare %Value* @lambda_op_world_get(%Value*, %Value*)
declare %Value* @lambda_op_world_set(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_world_length(%Value*)
declare %Value* @lambda_op_world_clone(%Value*)
declare %Value* @lambda_op_arrayb_new(%Value*, %Value*)
declare %Value* @lambda_op_arrayb_get(%Value*, %Value*)
declare %Value* @lambda_op_arrayb_set(%Value*, %Value*, %Value*)
declare %Value* @lambda_op_arrayb_length(%Value*)
declare %Value* @lambda_op_arrayb_clone(%Value*)

declare %Value* @lambda_op_int_to_float(%Value*)
declare %Value* @lambda_op_float_to_int(%Value*)
declare %Value* @lambda_op_str_to_float(%Value*)
declare %Value* @lambda_op_float_to_str(%Value*)
declare %Value* @lambda_op_sqrt(%Value*)
declare %Value* @lambda_op_sin(%Value*)
declare %Value* @lambda_op_cos(%Value*)
declare %Value* @lambda_op_tan(%Value*)
declare %Value* @lambda_op_asin(%Value*)
declare %Value* @lambda_op_acos(%Value*)
declare %Value* @lambda_op_atan(%Value*)
declare %Value* @lambda_op_atan2(%Value*, %Value*)
declare %Value* @lambda_op_exp(%Value*)
declare %Value* @lambda_op_ln(%Value*)
declare %Value* @lambda_op_log10(%Value*)
declare %Value* @lambda_op_log2(%Value*)
declare %Value* @lambda_op_floor(%Value*)
declare %Value* @lambda_op_ceil(%Value*)
declare %Value* @lambda_op_round(%Value*)
declare %Value* @lambda_op_trunc(%Value*)
declare %Value* @lambda_op_pow(%Value*, %Value*)
declare %Value* @lambda_op_abs(%Value*)
declare %Value* @lambda_op_sum(%Value*)
declare %Value* @lambda_op_product(%Value*)
declare %Value* @lambda_op_bit_and(%Value*, %Value*)
declare %Value* @lambda_op_bit_or(%Value*, %Value*)
declare %Value* @lambda_op_bit_xor(%Value*, %Value*)
declare %Value* @lambda_op_bit_not(%Value*)
declare %Value* @lambda_op_shl(%Value*, %Value*)
declare %Value* @lambda_op_shr(%Value*, %Value*)
declare %Value* @lambda_op_popcount(%Value*)
declare %Value* @lambda_op_range(%Value*, %Value*)
declare %Value* @lambda_op_map(%Value*, %Value*)
declare %Value* @lambda_op_pmap(%Value*, %Value*)
declare %Value* @lambda_op_immortalize(%Value*)
declare %Value* @lambda_op_read_line(%Value*)
declare %Value* @lambda_op_read_int(%Value*)
declare %Value* @lambda_op_read_float(%Value*)

declare i64 @lambda_sum_i64(%Value*)
declare double @lambda_sum_f64(%Value*)
declare i64 @lambda_product_i64(%Value*)
declare double @lambda_product_f64(%Value*)
declare %Value* @lambda_range(i64, i64)

declare double @llvm.sqrt.f64(double)
declare double @llvm.fabs.f64(double)
declare double @llvm.floor.f64(double)
declare double @llvm.ceil.f64(double)
declare double @llvm.round.f64(double)
declare double @llvm.trunc.f64(double)
declare double @llvm.pow.f64(double, double)
declare i64 @llvm.ctpop.i64(i64)

declare double @sin(double)
declare double @cos(double)
declare double @tan(double)
declare double @asin(double)
declare double @acos(double)
declare double @atan(double)
declare double @atan2(double, double)
declare double @exp(double)
declare double @log(double)
declare double @log10(double)
declare double @log2(double)
declare double @floor(double)
declare double @ceil(double)
declare double @round(double)
declare double @trunc(double)
declare double @fmod(double, double)

declare void @lambda_print_ln(%Value*)
declare void @lambda_print_i64(i64)
declare void @lambda_print_bool(i64)
declare void @lambda_print_float(double)

declare %Value* @lambda_string_new(i8*)
"""
