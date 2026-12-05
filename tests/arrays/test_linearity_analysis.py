"""Focused unit tests for the PR-15 typed-mode linearity analysis.

The end-to-end cases in ``cases.yml`` only assert that a program is accepted or
rejected.  These tests exercise the analysis directly so that the recursive SCC
ownership fixpoint and the closure capture-effect classification are
distinguishable from a coarser intraprocedural check.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import semantics  # noqa: E402
from analysis import compute_captures, share_common_subexpressions  # noqa: E402
from errors import TypeError_  # noqa: E402
from lambda_ast import Lam, walk  # noqa: E402
from loader import load_program  # noqa: E402
from resolve import Resolver  # noqa: E402
import typecheck  # noqa: E402


def _load(tmp_path: Path, source: str):
    path = tmp_path / "case.lambda"
    path.write_text(source, encoding="utf-8")
    program = load_program(str(path), warn_infix=False)
    program = Resolver().resolve_program(program)
    program = share_common_subexpressions(program)
    program = Resolver().resolve_program(program)
    typecheck.infer_program(program)
    compute_captures(program)
    semantics.check_world_linearity(program)
    semantics.infer_borrows(program)
    return program


def _funcs(program):
    return semantics._function_defs(program)


def _recursive_names(program):
    funcs = _funcs(program)
    return {funcs[uid][0]
            for uid in semantics._recursive_function_uids(funcs)}


def test_recursive_scc_detects_self_and_mutual_recursion(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "even → (λn. if (== n 0) then 0 else (odd (- n 1)))\n"
        "odd → (λn. if (== n 0) then 0 else (even (- n 1)))\n"
        "plain → (λn. (+ n 1))\n"
        "(plain (down 3))\n")
    assert _recursive_names(program) == {"down", "even", "odd"}


def test_consumption_fixpoint_over_recursive_groups(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "set1 → (λa. (arrayi-set a 0 1))\n"
        "read1 → (λa. (arrayi-get a 0))\n"
        "go → (λa n. if (== n 0) then a\n"
        "            else (go (arrayi-set a 0 n) (- n 1)))\n"
        "sum → (λa n. if (== n 0) then 0\n"
        "            else (+ (arrayi-get a n) (sum a (- n 1))))\n"
        "(set1 (arrayi 2 0))\n")
    funcs = _funcs(program)
    consumption = semantics._array_consumption_map(program, funcs)
    by_name = {name: uid for uid, (name, _) in funcs.items()}
    assert consumption.get((by_name["set1"], 0), False) is True
    # A read-only helper never takes ownership, recursively or not.
    assert consumption.get((by_name["read1"], 0), False) is False
    assert consumption.get((by_name["sum"], 0), False) is False
    # The recursive in-place helper owns its accumulator parameter.
    assert consumption.get((by_name["go"], 0), False) is True


def test_consumption_fixpoint_through_mutual_recursion(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "consume-even → (λa n.\n"
        "  if (== n 0)\n"
        "  then (arrayi-set a 0 1)\n"
        "  else (consume-odd (arrayi-set a 0 n) (- n 1)))\n"
        "consume-odd → (λa n.\n"
        "  if (== n 0)\n"
        "  then a\n"
        "  else (consume-even (arrayi-set a 0 n) (- n 1)))\n"
        "(consume-even (arrayi 2 0) 2)\n")
    funcs = _funcs(program)
    consumption = semantics._array_consumption_map(program, funcs)
    by_name = {name: uid for uid, (name, _) in funcs.items()}
    assert consumption.get((by_name["consume-even"], 0), False) is True
    assert consumption.get((by_name["consume-odd"], 0), False) is True
    # The fixpoint is order independent: both members are recursive.
    assert _recursive_names(program) == {"consume-even", "consume-odd"}


def _closure_effects(program, name):
    funcs = _funcs(program)
    consumption = semantics._array_consumption_map(program, funcs)
    anonymous = semantics._anonymous_consumption(program, funcs, consumption)
    assert name in {n for n, _ in funcs.values()}
    lam = next(lam for n, lam in funcs.values() if n == name)
    return semantics._capture_effects(
        lam, funcs, consumption, anonymous, {})


def test_closure_capture_effects_read_only(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  read → (λi. (arrayi-get a i))\n"
        "  (read 0))\n"
        "(f (arrayi 2 0))\n")
    read, consume, escape = _closure_effects(program, "read")
    assert len(read) == 1
    assert consume == frozenset()
    assert escape == frozenset()


def test_closure_capture_effects_consume(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  write → (λi. (arrayi-set a i 1))\n"
        "  (write 0))\n"
        "(f (arrayi 2 0))\n")
    read, consume, escape = _closure_effects(program, "write")
    assert len(consume) == 1


def test_linearity_accepts_recursive_read_only(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "sum → (λa i n.\n"
        "  if (>= i n) then 0\n"
        "  else (+ (arrayi-get a i) (sum a (+ i 1) n)))\n"
        "(sum (arrayi 4 2) 0 4)\n")
    assert semantics.check_linearity(program) == 0


def test_linearity_accepts_recursive_inplace_thread(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "go → (λa n.\n"
        "  if (== n 0) then a\n"
        "  else (go (arrayi-set a 0 n) (- n 1)))\n"
        "f → (λn. (arrayi-get (go (arrayi 2 0) n) 0))\n"
        "(f 3)\n")
    semantics.check_linearity(program)


def test_linearity_rejects_recursive_use_after_consume(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "bad → (λa n.\n"
        "  b → (arrayi-set a 0 1)\n"
        "  (bad a (- n 1)))\n"
        "(bad (arrayi 2 0) 3)\n")
    with pytest.raises(TypeError_, match="consumed more than once"):
        semantics.check_linearity(program)


def test_linearity_rejects_read_after_consume(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  b → (arrayi-set a 0 1)\n"
        "  (arrayi-get a 0))\n"
        "(f (arrayi 2 0))\n")
    with pytest.raises(TypeError_, match="consumed by a destructive array update"):
        semantics.check_linearity(program)


def test_linearity_accepts_closure_read_before_consume(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  read → (λi. (arrayi-get a i))\n"
        "  x → (read 0)\n"
        "  b → (arrayi-set a 0 7)\n"
        "  (arrayi-get b 1))\n"
        "(f (arrayi 2 0))\n")
    semantics.check_linearity(program)


def test_linearity_rejects_closure_used_after_consume(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  read → (λi. (arrayi-get a i))\n"
        "  b → (arrayi-set a 0 7)\n"
        "  (read 0))\n"
        "(f (arrayi 2 0))\n")
    with pytest.raises(TypeError_, match="closure captures linear array"):
        semantics.check_linearity(program)


def test_linearity_rejects_closure_that_consumes_capture(tmp_path: Path) -> None:
    program = _load(
        tmp_path,
        "f → (λa.\n"
        "  write → (λi. (arrayi-set a i 1))\n"
        "  (write 0))\n"
        "(f (arrayi 2 0))\n")
    with pytest.raises(TypeError_, match="closure captures linear array"):
        semantics.check_linearity(program)
