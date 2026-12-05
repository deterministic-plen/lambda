"""T0.3 modularization regressions: package layout, facade shims and IR output.

The LLVM backend (``compiler.py``) is now a facade over the ``codegen`` package
(``driver``/``expr``/``prim``/``adt``/``array``/``closure``/``rc``/``pruner``/
``verify`` mixins), and the optional analyses in ``semantics.py`` are split into
the ``halting`` and ``ownership`` packages.  These tests pin the public and
private names that other tests/tools import from the two facades, and pin the
LLVM IR emitted for representative programs so the split cannot silently change
code generation.

The IR fingerprints are taken over *normalized* module text: identifiers that
embed binding uids or allocation counters (``@gval_123``, ``%r17``,
``chain_arm34``) are canonicalized because those counters legitimately advance
between compilations in one process.  Constant operands and every other byte of
the module are compared verbatim (see ``_normalize_ir``).
"""

from __future__ import annotations

import hashlib
import importlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import analysis  # noqa: E402
import codegen  # noqa: E402
import compiler  # noqa: E402
import halting  # noqa: E402
import loader  # noqa: E402
import ownership  # noqa: E402
import resolve  # noqa: E402
import semantics  # noqa: E402
import typecheck  # noqa: E402
from lambda_ast import Lam, walk  # noqa: E402

# Environment variables the backend reads while emitting IR.  Golden hashes
# must not depend on the caller's shell.
_IR_ENV_VARS = (
    "LAMBDA_ATOMIC_RC",
    "LAMBDA_EXPLICIT_RC",
    "LAMBDA_NO_ARENA_RC",
    "LAMBDA_NO_ARENA_SCOPE",
    "LAMBDA_NO_INLINE_ARENA",
    "LAMBDA_RAWLOOP",
    "LAMBDA_DEBUG_SCOPE",
)


@pytest.fixture(autouse=True)
def _clean_backend_env(monkeypatch):
    for name in _IR_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    yield


# ---------------------------------------------------------------------------
# Compilation helper (front end identical to ``lambda.py build`` minus clang)
# ---------------------------------------------------------------------------
def _compile_ir(relative_path: str, *, dynamic: bool = False) -> str:
    """Run loader -> resolver -> typecheck -> analyses -> backend, returning IR.

    Mirrors ``lambda.build`` up to (but excluding) the external clang/link step,
    so the test suite exercises the real lowering pipeline without requiring a
    compiler toolchain.
    """

    path = ROOT / relative_path
    program = loader.load_program(str(path))
    program = resolve.Resolver().resolve_program(program)
    program = analysis.share_common_subexpressions(program)
    program = resolve.Resolver().resolve_program(program)
    typecheck.infer_program(program)
    if dynamic:
        # The boxed ABI is uniform: borrowed parameters would be retained twice
        # or released by the wrong frame.  Same normalization as lambda.build.
        for node in walk(program):
            if isinstance(node, Lam):
                node.param_borrows = [False] * len(node.params)
                for binding in node.param_bindings:
                    binding.borrowed = False
    analysis.compute_captures(program)
    purity = analysis.compute_lambda_purity(program)
    analysis.validate_parallel_lambdas(program, purity)
    semantics.check_halting(program, str(path), enabled=False)
    if not dynamic:
        semantics.check_world_linearity(program)
        semantics.infer_borrows(program)
        semantics.check_linearity(program)
    backend = compiler.Compiler(dynamic=dynamic, lambda_purity=purity)
    return backend.compile_program(program)


_NAME_RE = re.compile(r"([%@])([A-Za-z$._][A-Za-z0-9$._]*)")
_LABEL_RE = re.compile(r"^([A-Za-z$._][A-Za-z0-9$._]*):\s*$")


def _normalize_ir(text: str) -> str:
    """Canonicalize uid/counter-numbered LLVM identifiers, preserving literals."""

    def strip_digits(name: str) -> str:
        return re.sub(r"\d+", "N", name)

    lines = []
    for line in text.splitlines():
        match = _LABEL_RE.match(line)
        if match:
            line = strip_digits(match.group(1)) + ":"
        line = _NAME_RE.sub(
            lambda m: m.group(1) + strip_digits(m.group(2)), line)
        lines.append(line)
    return "\n".join(lines)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(_normalize_ir(text).encode("utf-8")).hexdigest()


# Backend output pinned before the split; raw IR is deterministic for a given
# compile order, and the normalized fingerprint is also order-independent.
_GOLDEN = {
    "tests/core/hello.lambda": {
        "dynamic": False,
        "fingerprint": "eda89702c3be85c2c4be7c61b54a3799ec6d4d790643dc51376d07ce52025544",
        "required": ("define i32 @main(", "call void @lambda_print_i64"),
    },
    "tests/core/hof.lambda": {
        "dynamic": False,
        "fingerprint": "c184024adf2d91af37e87a2d286dc6bd467a45c66c4646addee9b919e6b448d9",
        "required": (
            "define i32 @main(",
            "@lambda_box_int",
            "@lambda_get_int",
            "@lambda_print_i64",
        ),
    },
    "tests/programs/bigint_ops.lambda": {
        "dynamic": False,
        "fingerprint": "8805975545ac637a152a2b8afb43d6b82dd343fe292f09b01784cbdf983b2737",
        "required": (
            "define i32 @main(",
            "@lambda_div_i64",
            "@lambda_mod_i64",
            "@lambda_op_str_append",
        ),
    },
    "examples/plotter.lambda": {
        "dynamic": False,
        "fingerprint": "f408a57acbccb04968512e41ca0cfd61c7792f56aca3118bcf2be284637e2625",
        "required": (
            "define i32 @main(",
            "@lambda_gui_show",
            "@lambda_arrayb_set",
            "@lambda_adt_tag",
        ),
    },
    "tests/core/hello_dynamic.lambda": {
        "dynamic": True,
        "fingerprint": "4dbfc2679904a602dc9a07fd7ecc7f21f935c6966c689fcd38869f1013ad2f25",
        "required": ("define i32 @main(", "@lambda_box_int", "@lambda_print_ln"),
    },
    "tests/data/adt_tree.lambda": {
        "dynamic": False,
        "fingerprint": "0cee13481e4d2f1793038007f3990616c0a2ca6e9e7a72f5f28e4a3f4f7fcdd0",
        "required": ("define i32 @main(", "@lambda_arena_alloc", "@lambda_print_i64"),
    },
    "tests/parallel/pmap_basic.lambda": {
        "dynamic": False,
        "fingerprint": "b2088165b83af3c32beed0ff70d17f3e8ec78f7db658f221e3c239bf87f93bfc",
        "required": ("define i32 @main(", "@lambda_op_pmap", "@lambda_make_closure"),
    },
}


# ---------------------------------------------------------------------------
# compiler.py facade
# ---------------------------------------------------------------------------
_COMPILER_REEXPORTS = (
    "Compiler",
    "IRBuilder",
    "Val",
    "Storage",
    "ArenaCleanup",
    "FunctionInfo",
    "FnContext",
    "is_bool_type",
    "is_array_type",
    "float_const",
    "emit_retain_ir",
    "emit_release_ir",
    "PRIM_GLOBALS",
    "OP_FN",
    "CMP_OP",
    "_scalar_array_kind",
    "_DECL_RE",
    "_EXTERNAL_GLOBAL_RE",
    "_SYMBOL_RE",
    "_prune_unused_declarations",
    "_prune_unused_definitions",
)

_COMPILER_METHOD_MODULES = {
    "compile_program": "codegen.driver",
    "emit_inst": "codegen.driver",
    "_gen_main": "codegen.driver",
    "compile_if": "codegen.expr",
    "emit_direct_call": "codegen.expr",
    "emit_typed_primitive": "codegen.prim",
    "emit_boxed_primitive": "codegen.prim",
    "compile_data_ctor": "codegen.adt",
    "compile_match": "codegen.adt",
    "raw_loop_wrapper": "codegen.array",
    "compile_pmap_parallel": "codegen.array",
    "emit_make_closure": "codegen.closure",
    "can_inline_higher_order": "codegen.closure",
    "release": "codegen.rc",
    "_prepare_arena_reclamation": "codegen.rc",
    "verify_defunctionalization": "codegen.verify",
}


def test_compiler_facade_reexports_legacy_names():
    assert compiler.Compiler is codegen.Compiler
    missing = [name for name in _COMPILER_REEXPORTS if not hasattr(compiler, name)]
    assert not missing, f"compiler facade lost names: {missing}"
    assert callable(compiler._prune_unused_declarations)
    assert callable(compiler._prune_unused_definitions)
    assert isinstance(compiler.PRIM_GLOBALS, dict)
    assert isinstance(compiler.OP_FN, dict)


def test_compiler_methods_live_in_responsibility_modules():
    for method, module in _COMPILER_METHOD_MODULES.items():
        assert getattr(compiler.Compiler, method).__module__ == module, method


def test_codegen_package_modules_importable():
    for name in ("common", "pruner", "driver", "expr", "prim", "adt",
                 "array", "closure", "rc", "verify"):
        module = importlib.import_module(f"codegen.{name}")
        assert module.__name__ == f"codegen.{name}"
    mixins = {
        "driver": "DriverMixin",
        "expr": "ExprMixin",
        "prim": "PrimMixin",
        "adt": "AdtMixin",
        "array": "ArrayMixin",
        "closure": "ClosureMixin",
        "rc": "RcMixin",
        "verify": "VerifyMixin",
    }
    for module, mixin in mixins.items():
        cls = getattr(codegen, mixin)
        assert isinstance(cls, type)
        # ``Compiler`` composes every responsibility mixin.
        assert issubclass(codegen.Compiler, cls)
        assert cls.__module__ == f"codegen.{module}"


def test_pruner_from_facade_still_removes_dead_declarations():
    module = (
        "declare void @lambda_unused()\n"
        "declare void @lambda_used()\n"
        "\n"
        "define i32 @main() {\n"
        "entry:\n"
        "  call void @lambda_used()\n"
        "  ret i32 0\n"
        "}\n"
    )
    pruned = compiler._prune_unused_declarations(module)
    assert "@lambda_used" in pruned
    assert "@lambda_unused" not in pruned


# ---------------------------------------------------------------------------
# semantics.py facade and the halting / ownership packages
# ---------------------------------------------------------------------------
_SEMANTICS_REEXPORTS = (
    "check_halting",
    "compute_halting_summaries",
    "infer_borrows",
    "check_linearity",
    "check_world_linearity",
    # private helpers used directly by tests/tools
    "_iter_defs",
    "_reachable_defs",
    "_MatchArmFact",
    "_path_bounds",
    "_path_satisfiable",
    "_collect_calls_with_paths",
    "_GuardFact",
    "_SummaryRule",
    "_guard_wrap_safe",
    "_function_defs",
    "_recursive_function_uids",
    "_array_consumption_map",
    "_anonymous_consumption",
    "_capture_effects",
    "_sim_step",
)

_SEMANTICS_ORIGINS = {
    "check_halting": "halting.driver",
    "compute_halting_summaries": "halting.summaries",
    "_path_bounds": "halting.rank",
    "_MatchArmFact": "halting.facts",
    "_iter_defs": "halting.core",
    "_recurrent_state_witness": "halting.witness",
    "infer_borrows": "ownership.borrow",
    "check_linearity": "ownership.linearity",
    "check_world_linearity": "ownership.world",
    "_array_consumption_map": "ownership.arena_rc",
}


def test_semantics_facade_reexports_legacy_names():
    missing = [name for name in _SEMANTICS_REEXPORTS if not hasattr(semantics, name)]
    assert not missing, f"semantics facade lost names: {missing}"
    assert halting.check_halting is semantics.check_halting
    assert halting.compute_halting_summaries is semantics.compute_halting_summaries
    assert ownership.check_linearity is semantics.check_linearity
    assert ownership.infer_borrows is semantics.infer_borrows
    assert ownership.check_world_linearity is semantics.check_world_linearity


def test_semantics_analyses_live_in_expected_packages():
    for name, module in _SEMANTICS_ORIGINS.items():
        assert getattr(semantics, name).__module__ == module, name
    for name in ("core", "facts", "rank", "summaries", "witness", "driver"):
        assert importlib.import_module(f"halting.{name}").__name__ == f"halting.{name}"
    for name in ("arena_rc", "borrow", "linearity", "world"):
        assert importlib.import_module(f"ownership.{name}").__name__ == f"ownership.{name}"


def test_halting_facade_runs_end_to_end():
    import io
    from contextlib import redirect_stderr

    path = ROOT / "tests/semantics/halt_warn.lambda"
    program = loader.load_program(str(path))
    program = resolve.Resolver().resolve_program(program)
    with redirect_stderr(io.StringIO()):
        messages = semantics.check_halting(program, str(path), explain=True)
    assert isinstance(messages, list)
    assert messages, "path-sensitive halting analysis returned no verdicts"
    assert any("halt" in message for message in messages)


def test_borrow_inference_facade_runs_end_to_end():
    path = ROOT / "tests/semantics/borrow_inferred.lambda"
    program = loader.load_program(str(path))
    program = resolve.Resolver().resolve_program(program)
    typecheck.infer_program(program)
    semantics.check_world_linearity(program)
    semantics.infer_borrows(program)
    borrowed = [
        binding.name
        for node in walk(program)
        if isinstance(node, Lam)
        for binding in node.param_bindings
        if binding.borrowed
    ]
    assert borrowed, "borrow inference marked no parameters on a borrow test"


# ---------------------------------------------------------------------------
# IR smoke tests and golden fingerprints
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("program", sorted(_GOLDEN))
def test_ir_is_unchanged_by_modularization(program):
    case = _GOLDEN[program]
    ir = _compile_ir(program, dynamic=case["dynamic"])
    assert ir.strip(), f"{program}: empty module"
    for needle in case["required"]:
        assert needle in ir, f"{program}: missing {needle!r} in emitted IR"
    assert _fingerprint(ir) == case["fingerprint"], (
        f"{program}: LLVM IR changed; normalized fingerprint "
        f"{_fingerprint(ir)} != {case['fingerprint']}")


def test_ir_smoke_main_entry_shape():
    ir = _compile_ir("tests/core/hello.lambda")
    assert ir.count("define i32 @main(") == 1
    assert "call void @lambda_runtime_init()" in ir
    assert "ret i32 0" in ir
    # Module-level pruning keeps the hello-world module small.
    assert len(ir.splitlines()) < 60
