"""Focused unit tests for the path-sensitive halting analysis (PR-5..PR-9).

These tests exercise the analysis directly (``semantics.check_halting`` and its
path helpers) so that a *proved* function is distinguishable from a merely
unwarned run: the end-to-end cases in ``cases.yml`` can only assert that a
warning appears.
"""
from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import semantics  # noqa: E402
from analysis import share_common_subexpressions  # noqa: E402
from lambda_ast import Binding, Def, Lam, Lit, PARAM, Var  # noqa: E402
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
    return program, str(path)


def analyze(tmp_path: Path, source: str) -> list[str]:
    program, path = _load(tmp_path, source)
    return semantics.check_halting(program, path)


def _warned(messages: list[str], name: str) -> bool:
    return any(f"'{name}'" in message for message in messages)


# ---------------------------------------------------------------------------
# Rank bounds: stable non-constant lower and upper bounds
# ---------------------------------------------------------------------------
def test_stable_lower_bound_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down → (λpt lo. if (> pt lo) then (down (- pt 1) lo) else 0)\n"
        "(down 10 0)\n")
    assert messages == []


def test_stable_upper_bound_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "up → (λi lim. if (< i lim) then (up (+ i 1) lim) else 0)\n"
        "(up 0 10)\n")
    assert messages == []


def test_inclusive_counter_loop_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "up → (λi lim. if (<= i lim) then (up (+ i 1) lim) else 0)\n"
        "(up 0 10)\n")
    assert messages == []


def test_cse_aliased_step_is_seen_through(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "up → (λi lim. let step = (+ i 1) in\n"
        "  if (< i lim) then (up step lim) else step)\n"
        "(up 0 10)\n")
    assert messages == []


def test_shared_step_expression_is_seen_through(tmp_path: Path) -> None:
    # The two occurrences make the CSE pass share ``(+ i 1)`` behind a local
    # definition; the recursive argument is then a variable, not the addition.
    messages = analyze(
        tmp_path,
        "up → (λi lim. if (< i lim) then (up (+ i 1) lim) else (+ i 1))\n"
        "(up 0 10)\n")
    assert messages == []


def test_equality_countdown_from_negative_still_warns(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "if (== 0 1) then (down -1) else 0\n")
    assert _warned(messages, "down")


def test_wrong_direction_guard_still_warns(tmp_path: Path) -> None:
    # The guard sends the parameter away from the exit after it fails, so the
    # definition has only a conditional proof (p <= 4).  A call with 6 violates
    # that precondition and must warn.
    messages = analyze(
        tmp_path,
        "g → (λp. if (< p 5) then 0 else (g (+ p 1)))\n"
        "if (== 0 1) then (g 6) else 0\n")
    assert _warned(messages, "g")
    assert any("precondition" in message for message in messages)


def test_wrong_direction_guard_is_not_unconditional(tmp_path: Path) -> None:
    # Calling with 0 is outside the wrong-direction loop; the analysis may
    # accept it only as a conditional proof and must say so in explain output.
    import contextlib
    import io

    program, path = _load(
        tmp_path,
        "g → (λp. if (< p 5) then 0 else (g (+ p 1)))\n"
        "if (== 0 1) then (g 0) else 0\n")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        messages = semantics.check_halting(program, path, explain=True)
    assert messages == []
    output = err.getvalue()
    assert "proved under precondition 'p <= 4'" in output
    assert "may not halt" not in output


def test_unstable_recomputed_bound_is_not_a_proof(tmp_path: Path) -> None:
    # ``lim`` depends on ``i``, which the call changes: the bound moves with
    # the parameter, so this loop has no well-founded rank.
    messages = analyze(
        tmp_path,
        "f → (λi. let lim = (+ i 1) in if (< i lim) then (f (+ i 1)) else 0)\n"
        "if (== 0 1) then (f 0) else 0\n")
    assert _warned(messages, "f")


def test_opposite_direction_calls_are_insufficient(tmp_path: Path) -> None:
    # 0 -> -1 -> 0 cycle: each call is individually bounded, but no single
    # rank decreases on both, so the function must warn.
    messages = analyze(
        tmp_path,
        "ping → (λn. if (> n 0) then (ping (- n 1)) else (ping (+ n 1)))\n"
        "if (== 0 1) then (ping 0) else 0\n")
    assert _warned(messages, "ping")


def test_wrong_branch_guard_still_warns(tmp_path: Path) -> None:
    # Guard `p < 5` exits, then `p == 5` exits, but the fallthrough increments
    # p; the precondition is p <= 5 and the call below passes 6.
    messages = analyze(
        tmp_path,
        "g → (λp. if (< p 5) then 0 else if (== p 5) then 0 else (g (+ p 1)))\n"
        "if (== 0 1) then (g 6) else 0\n")
    assert _warned(messages, "g")


# ---------------------------------------------------------------------------
# Match arms as path conditions
# ---------------------------------------------------------------------------
def test_match_literal_arm_is_an_equality_bound() -> None:
    binding = Binding("n", PARAM)
    subject = Var("n")
    subject.binding = binding
    fact = semantics._MatchArmFact(subject, Lit(3))
    lower, upper, nonempty = semantics._path_bounds(binding.uid, [(fact, True)])
    assert lower is not None and upper is not None
    assert lower.value == 3 and upper.value == 3
    assert nonempty is False


def test_match_catch_all_is_not_a_bound() -> None:
    binding = Binding("n", PARAM)
    subject = Var("n")
    subject.binding = binding
    fact = semantics._MatchArmFact(subject, Lit(0))
    lower, upper, _nonempty = semantics._path_bounds(binding.uid, [(fact, False)])
    assert lower is None and upper is None


def test_match_literal_arm_can_prove_recursion(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "just-one → (λn. match n 1 → (just-one (- n 1)) | _ → 0)\n"
        "(just-one 1)\n")
    assert messages == []


def test_match_default_is_not_a_lower_bound(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down → (λn. match n 0 → 0 | _ → (down (- n 1)))\n"
        "if (== 0 1) then (down -1) else 0\n")
    assert _warned(messages, "down")


def test_match_bound_subterm_is_structural_recursion(tmp_path: Path) -> None:
    # Pattern-bound ADT fields are proper subterms, so direct structural
    # recursion is accepted (the first size-change case).
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (value: Int, left: Tree, right: Tree)\n"
        "rsum → (λt: Tree. match t with Leaf: 0, "
        "Node v l r: (+ v (+ (rsum l) (rsum r))))\n"
        "(rsum (Node 1 Leaf Leaf))\n")
    assert messages == []


def test_infeasible_match_arm_call_is_dropped(tmp_path: Path) -> None:
    # The recursive call runs with `o` matching both Some and None; the path
    # is contradictory, so it is not a real call site.
    messages = analyze(
        tmp_path,
        "type Opt (Some (x: Int) | None)\n"
        "f → (λo: Opt n.\n"
        "  match o Some x → (match o None → (f o (+ n 1)) | Some y → 0)\n"
        "  | None → 0)\n"
        "(f (Some 1) 0)\n")
    assert messages == []


def test_collect_calls_records_match_arm_facts(tmp_path: Path) -> None:
    program, _path = _load(
        tmp_path,
        "type Opt (Some (x: Int) | None)\n"
        "f → (λo: Opt n. match o Some x → (f o (- n 1)) | None → 0)\n"
        "if (== 0 1) then (f (Some 1) 5) else 0\n")
    lam = None
    uid = None
    for node in semantics._iter_defs(program):
        if isinstance(node, Def) and node.name == "f" and isinstance(node.value, Lam):
            lam = node.value
            uid = node.binding.uid
            break
    assert lam is not None and uid is not None
    pairs: list = []
    semantics._collect_calls_with_paths(lam.body, uid, [], pairs)
    assert pairs, "expected the recursive call to be collected"
    assert any(isinstance(fact, semantics._MatchArmFact)
               for _call, path in pairs for fact, _truth in path)


def test_mutual_structural_scc_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)\n"
        "f → (λt: Tree. match t Leaf → 0 | Node v l r → (g l))\n"
        "g → (λt: Tree. match t Leaf → 0 | Node v l r → (f r))\n"
        "(f (Node 1 Leaf Leaf))\n")
    assert messages == []


def test_mutual_cycle_without_descent_warns(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "f → (λn: Int. (g n))\n"
        "g → (λn: Int. (f n))\n"
        "if (== 0 1) then (f 0) else 0\n")
    assert _warned(messages, "f")
    assert _warned(messages, "g")


def test_string_index_boundary_gives_length_upper_bound(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "read → (λs: String ptr: Int.\n"
        "  match s[ptr]\n"
        "    '\\n' → 0\n"
        "  | EOF → 0\n"
        "  | _ → (read s (+ ptr 1)))\n"
        "(read \"abc\" 0)\n")
    assert messages == []


def test_string_reader_without_advance_warns(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "read → (λs: String ptr: Int.\n"
        "  match s[ptr]\n"
        "    EOF → 0\n"
        "  | _ → (read s ptr))\n"
        "(read \"abc\" 0)\n")
    assert _warned(messages, "read")


def test_mutual_multi_argument_structural_scc_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)\n"
        "left → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (right l u))\n"
        "right → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (left r u))\n"
        "(left (Node 1 Leaf Leaf) Leaf)\n")
    assert messages == []


# ---------------------------------------------------------------------------
# PR-8: size-change graphs (structural, mutual and permuting recursion)
# ---------------------------------------------------------------------------
def test_permuting_structural_recursion_is_proved(tmp_path: Path) -> None:
    # f/g swap both arguments around a strict ADT subterm; a single rank
    # variable does not decrease on every call, but the composed two-call
    # size-change graph has a strict self-edge, so the SCC terminates.
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)\n"
        "f → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (g u l))\n"
        "g → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (f r u))\n"
        "(f (Node 1 (Node 2 Leaf Leaf) Leaf) Leaf)\n")
    assert messages == []


def test_permuting_cycle_without_descent_warns(tmp_path: Path) -> None:
    # f swaps its arguments forever: no size strictly decreases, so this must
    # never be claimed as a proof even though every argument is a parameter.
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)\n"
        "f → (λt: Tree u: Tree. match t Leaf → 0 | Node v l r → (f u t))\n"
        "(f (Node 1 Leaf Leaf) Leaf)\n")
    assert _warned(messages, "f")


def test_mutual_list_recursion_is_proved(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "data List<X> = Nil | Cons (head: X, tail: List<X>)\n"
        "evenn → (λxs: List<Int>. match xs Nil → 0 | Cons h t → (oddn t))\n"
        "oddn → (λxs: List<Int>. match xs Nil → 0 | Cons h t → (evenn t))\n"
        "if (== 0 1) then (evenn (Cons 1 Nil)) else 0\n")
    assert messages == []


def test_match_recursion_uses_pattern_binders(tmp_path: Path) -> None:
    # Explicit match-arm binder recursion (not `tail`) is a proper subterm.
    messages = analyze(
        tmp_path,
        "data List<X> = Nil | Cons (head: X, tail: List<X>)\n"
        "len → (λxs: List<Int>. match xs Nil → 0 | Cons h t → (+ 1 (len t)))\n"
        "(len (Cons 1 Nil))\n")
    assert messages == []


# ---------------------------------------------------------------------------
# PR-7: restricted function summaries (cursor advance)
# ---------------------------------------------------------------------------
_SUMMARY_READER = (
    "type Ret(newptr:Int, cval:Int)\n"
    "read_signed_no → (λ s ptr sign cval.\n"
    "  if (>= ptr (str-byte-length s)) then (Ret ptr cval)\n"
    "  else if (== (str-byte-at s ptr) 10) then (Ret (+ ptr 1) cval)\n"
    "       else (read_signed_no s (+ ptr 1) sign cval))\n")


def _load_program(tmp_path: Path, source: str):
    path = tmp_path / "case.lambda"
    path.write_text(source, encoding="utf-8")
    program = load_program(str(path), warn_infix=False)
    program = Resolver().resolve_program(program)
    program = share_common_subexpressions(program)
    program = Resolver().resolve_program(program)
    typecheck.infer_program(program)
    return program, str(path)


def test_cursor_reader_summary_has_both_rows(tmp_path: Path) -> None:
    program, _path = _load_program(
        tmp_path,
        _SUMMARY_READER
        + "if (== 0 1) then 0 "
          "else (Ret-newptr (read_signed_no \"ab\" 0 0 0))\n")
    summaries = semantics.compute_halting_summaries(program)
    rows = summaries["read_signed_no"]
    boundary = [r for r in rows
                if r["field"] == "newptr" and r["relation"] == "="
                and r["param"] == "ptr" and r["offset"] == 0]
    assert boundary and boundary[0]["guard"] == [{
        "param": "ptr", "direction": ">=",
        "limit": {"len": "s"}, "offset": 0}]
    advance = [r for r in rows
               if r["field"] == "newptr" and r["relation"] == ">="
               and r["param"] == "ptr" and r["offset"] == 1]
    assert advance and advance[0]["guard"] == [{
        "param": "ptr", "direction": "<=",
        "limit": {"len": "s"}, "offset": -1}]


def test_caller_is_proved_from_callee_summary(tmp_path: Path) -> None:
    # compute_password's recursive argument is `result_newptr`, a record field
    # of a call result: only the callee summary shows it advances by one.
    messages = analyze(
        tmp_path,
        _SUMMARY_READER
        + "compute_password → (λ s ptr rsum count.\n"
          "  if (>= ptr (str-byte-length s)) then count\n"
          "  else result → (read_signed_no s ptr 0 0)\n"
          "       (compute_password s result_newptr rsum (+ count 1)))\n"
          "if (== 0 1) then (compute_password \"ab\" 0 0 0) else 0\n")
    assert messages == []


def test_caller_explain_reports_summary_source(tmp_path: Path) -> None:
    program, path = _load_program(
        tmp_path,
        _SUMMARY_READER
        + "compute_password → (λ s ptr count.\n"
          "  if (>= ptr (str-byte-length s)) then count\n"
          "  else result → (read_signed_no s ptr 0 0)\n"
          "       (compute_password s result_newptr (+ count 1)))\n"
          "(compute_password \"ab\" 0 0)\n")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        messages = semantics.check_halting(program, path, explain=True)
    output = err.getvalue()
    assert messages == []
    assert "proved by descent on parameter 'ptr" in output
    assert "summary of read_signed_no" in output
    assert "may not halt" not in output


def test_unproved_callee_summary_does_not_cascade(tmp_path: Path) -> None:
    # The reader always advances its cursor but has no exit when the cursor is
    # past the end, so its termination is unproved.  A summary-based caller
    # proof must not be claimed (the caller is not reported: the root cause is
    # the reader warning).
    messages = analyze(
        tmp_path,
        "type Ret(newptr:Int, cval:Int)\n"
        "read → (λs: String ptr: Int.\n"
        "  if (< ptr (str-byte-length s)) then (Ret (+ ptr 1) 0)\n"
        "  else (read s (+ ptr 1)))\n"
        "compute → (λs: String ptr: Int.\n"
        "  if (>= ptr (str-byte-length s)) then 0\n"
        "  else result → (read s ptr)\n"
        "       (compute s result_newptr))\n"
        "if (== 0 1) then (compute \"ab\" 0) else 0\n")
    assert _warned(messages, "read")
    assert not _warned(messages, "compute")


# ---------------------------------------------------------------------------
# PR-9: preconditions, witnesses and the three outcomes
# ---------------------------------------------------------------------------
def _read_explain(program, path):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        messages = semantics.check_halting(program, path, explain=True)
    return messages, err.getvalue()


def test_equality_countdown_is_proved_under_precondition(tmp_path: Path) -> None:
    program, path = _load_program(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "(down 5)\n")
    messages, output = _read_explain(program, path)
    assert messages == []
    assert "proved under precondition 'n >= 0'" in output
    assert "by descent on parameter 'n'" in output
    assert "may not halt" not in output
    assert "proved by descent on parameter 'n'" not in output


def test_violating_call_site_names_witness(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "if (== 0 1) then (down -1) else 0\n")
    assert _warned(messages, "down")
    joined = "\n".join(messages)
    assert "may not halt" in joined
    assert "precondition 'n >= 0'" in joined
    assert "passes n = -1" in joined


def test_precondition_checked_at_other_function_call_sites(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "call → (λn. if (> n 0) then (down (- n 1)) else (down 0))\n"
        "(call 5)\n")
    assert messages == []


def test_recurrent_state_witness_names_input(tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "ping → (λn. if (> n 0) then (ping (- n 1)) else (ping (+ n 1)))\n"
        "if (== 0 1) then (ping 0) else 0\n")
    assert _warned(messages, "ping")
    joined = "\n".join(messages)
    assert "recurrent state (0) -> (1) -> (0)" in joined
    assert "may not halt" in joined


def test_explain_distinguishes_three_outcomes(tmp_path: Path) -> None:
    program, path = _load_program(
        tmp_path,
        "ok → (λn. if (< n 10) then (ok (+ n 1)) else 0)\n"
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "ping → (λn. if (> n 0) then (ping (- n 1)) else (ping (+ n 1)))\n"
        "a → (ok 0)\n"
        "b → (down 3)\n"
        "if (== 0 1) then (ping 0) else 0\n")
    _messages, output = _read_explain(program, path)
    assert "halting: 'ok' proved by descent on parameter 'n'" in output
    assert "halting: 'down' proved under precondition 'n >= 0'" in output
    assert "halting: 'ping' not proved" in output


def test_conditional_proof_requires_visible_call_sites(tmp_path: Path) -> None:
    # `down` only terminates under n >= 0.  Here it escapes as a value and is
    # called through `alias`, so the call-site check cannot verify the
    # precondition: claiming only a conditional proof is not enough, and the
    # analysis must warn rather than silently accept the program.
    messages = analyze(
        tmp_path,
        "down → (λn. if (== n 0) then 0 else (down (- n 1)))\n"
        "alias → down\n"
        "(alias -1)\n")
    assert _warned(messages, "down")
    assert "used as a value" in "\n".join(messages)


# ---------------------------------------------------------------------------
# Soundness guards: wrap-safe summary offsets and guard-deletion mutants
# ---------------------------------------------------------------------------
def test_summary_offset_requires_representable_bound() -> None:
    # `ret = p + 1` is only machine-correct when the guard keeps p strictly
    # below a representable ceiling; without such a bound the row is rejected.
    len_fact = semantics._GuardFact(
        1, "<=", ("len", 2, "str-byte-length"), -1)
    bounded = semantics._SummaryRule("newptr", 1, "ge", 1, (len_fact,))
    assert semantics._guard_wrap_safe(bounded)
    unbounded = semantics._SummaryRule("newptr", 1, "ge", 1, ())
    assert not semantics._guard_wrap_safe(unbounded)
    const_fact = semantics._GuardFact(1, "<=", ("const", 10), -1)
    assert semantics._guard_wrap_safe(
        semantics._SummaryRule("newptr", 1, "eq", 1, (const_fact,)))


def test_guard_deletion_mutant_warns(tmp_path: Path) -> None:
    # Deleting the reader's exit guard leaves an unconditional cursor advance
    # with no bound: the mutant must warn, exactly like the shipped corpus.
    messages = analyze(
        tmp_path,
        "read → (λs: String ptr: Int. (read s (+ ptr 1)))\n"
        "if (== 0 1) then (read \"a\" 0) else 0\n")
    assert _warned(messages, "read")


def test_structural_guard_deletion_mutant_warns(tmp_path: Path) -> None:
    # Replacing the descending pattern subterm with the whole matched value
    # (an exit guard deleted) must never be proved.
    messages = analyze(
        tmp_path,
        "data Tree = Leaf | Node (v: Int, left: Tree, right: Tree)\n"
        "rsum → (λt: Tree. match t Leaf → 0 | Node v l r → (rsum t))\n"
        "(rsum (Node 1 Leaf Leaf))\n")
    assert _warned(messages, "rsum")


# ---------------------------------------------------------------------------
# Batch 1: P2-DEFER-1 (non-unit stable bounds), P2-DEFER-2 (multi-step
# summaries), and P2-DEFER-3 (relational preconditions)
# ---------------------------------------------------------------------------
def test_non_unit_descending_stable_bound_with_safe_floor_is_proved(
        tmp_path: Path) -> None:
    # Step -2 toward a non-constant bound known >= 0 cannot underflow INT_MIN.
    messages = analyze(
        tmp_path,
        "down2 → (λpt lo. if (and (> pt lo) (>= lo 0)) "
        "then (down2 (- pt 2) lo) else 0)\n"
        "(down2 10 0)\n")
    assert messages == []


def test_non_unit_descending_unbounded_floor_warns(tmp_path: Path) -> None:
    # Without a lower bound on `lo`, lo = INT_MIN and pt = INT_MIN + 1 would
    # underflow on `pt - 2` and loop forever; must not be proved.
    messages = analyze(
        tmp_path,
        "down2 → (λpt lo. if (> pt lo) then (down2 (- pt 2) lo) else 0)\n"
        "if (== 0 1) then (down2 10 0) else 0\n")
    assert _warned(messages, "down2")


def test_inclusive_descending_stable_bound_with_safe_floor_is_proved(
        tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "down_eq → (λpt lo. if (and (>= pt lo) (>= lo 0)) "
        "then (down_eq (- pt 1) lo) else 0)\n"
        "(down_eq 10 0)\n")
    assert messages == []


def test_non_unit_ascending_stable_bound_checks_wrap_safety(
        tmp_path: Path) -> None:
    # Safe: i <= len(s) - 2 with step +2 cannot overflow INT_MAX.
    safe = analyze(
        tmp_path,
        "up2 → (λs: String i: Int. "
        "if (<= i (- (str-byte-length s) 2)) then (up2 s (+ i 2)) else 0)\n"
        "(up2 \"abcd\" 0)\n")
    assert safe == []
    # Unsafe: i < lim with step +2 and unbounded lim can wrap if lim = INT_MAX.
    unsafe = analyze(
        tmp_path,
        "up2 → (λi lim. if (< i lim) then (up2 (+ i 2) lim) else 0)\n"
        "if (== 0 1) then (up2 0 10) else 0\n")
    assert _warned(unsafe, "up2")


def test_multi_step_summary_wrap_safety() -> None:
    # ret = p + 2 requires p <= len - 2; p <= len - 1 is not wrap-safe for +2.
    safe_fact = semantics._GuardFact(1, "<=", ("len", 2, "str-byte-length"), -2)
    unsafe_fact = semantics._GuardFact(1, "<=", ("len", 2, "str-byte-length"), -1)
    assert semantics._guard_wrap_safe(
        semantics._SummaryRule("newptr", 1, "ge", 2, (safe_fact,)))
    assert not semantics._guard_wrap_safe(
        semantics._SummaryRule("newptr", 1, "ge", 2, (unsafe_fact,)))


def test_multi_step_summary_proves_caller(tmp_path: Path) -> None:
    reader2 = (
        "type Ret(newptr:Int, cval:Int)\n"
        "skip2 → (λs: String ptr: Int.\n"
        "  if (> ptr (- (str-byte-length s) 2)) then (Ret ptr 0)\n"
        "  else if (== (str-byte-at s ptr) 10) then (Ret (+ ptr 2) 0)\n"
        "       else (skip2 s (+ ptr 2)))\n"
        "scan → (λs: String ptr: Int.\n"
        "  if (> ptr (- (str-byte-length s) 2)) then 0\n"
        "  else r → (skip2 s ptr)\n"
        "       (scan s r_newptr))\n"
        "(scan \"abcd\" 0)\n"
    )
    program, path = _load_program(tmp_path, reader2)
    summaries = semantics.compute_halting_summaries(program)
    rows = summaries.get("skip2", [])
    assert any(r["field"] == "newptr" and r["offset"] == 2 for r in rows)
    messages, output = _read_explain(program, path)
    assert messages == []
    assert "summary of skip2" in output


def test_relational_precondition_proved_and_checked_at_call_sites(
        tmp_path: Path) -> None:
    program, path = _load_program(
        tmp_path,
        "walk → (λi lim. if (== i lim) then 0 else (walk (+ i 1) lim))\n"
        "(walk 0 5)\n")
    messages, output = _read_explain(program, path)
    assert messages == []
    assert "proved under precondition 'i <= lim'" in output


def test_relational_precondition_guarded_caller_is_proved(
        tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "walk → (λi lim. if (== i lim) then 0 else (walk (+ i 1) lim))\n"
        "run → (λa b. if (<= a b) then (walk a b) else 0)\n"
        "(run 1 4)\n")
    assert messages == []


def test_relational_precondition_violation_reports_witness(
        tmp_path: Path) -> None:
    messages = analyze(
        tmp_path,
        "walk → (λi lim. if (== i lim) then 0 else (walk (+ i 1) lim))\n"
        "if (== 0 1) then (walk 5 3) else 0\n")
    assert _warned(messages, "walk")
    joined = "\n".join(messages)
    assert "precondition 'i <= lim'" in joined
    assert "passes i = 5, lim = 3" in joined


def test_relational_descending_precondition_proved_and_violated(
        tmp_path: Path) -> None:
    ok_prog, ok_path = _load_program(
        tmp_path,
        "down_to → (λn lo. if (== n lo) then 0 else (down_to (- n 1) lo))\n"
        "(down_to 10 3)\n")
    messages, output = _read_explain(ok_prog, ok_path)
    assert messages == []
    assert "proved under precondition 'n >= lo'" in output

    bad_msgs = analyze(
        tmp_path,
        "down_to → (λn lo. if (== n lo) then 0 else (down_to (- n 1) lo))\n"
        "if (== 0 1) then (down_to 2 5) else 0\n")
    assert _warned(bad_msgs, "down_to")
    assert "precondition 'n >= lo'" in "\n".join(bad_msgs)
