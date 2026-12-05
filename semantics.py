"""Optional program analyses for termination and borrow inference.

These analyses are deliberately conservative and *warnings-first*:

* :func:`check_halting` proves the common structural/numeric recursion pattern
  with a bounded, strictly decreasing rank variable (PR-5/6), size-change
  graphs for structural, mutual and permuting recursion (PR-8), restricted
  callee summaries for the cursor-reader pattern (PR-7), and one-sided integer
  preconditions checked at every visible call site (PR-9).  When it cannot
  prove termination it prints a warning that the program *may* not halt, with
  the recursive call site and, when a bounded concrete replay can confirm it, a
  recurrent input state.  It never turns a program into an error and never
  claims a proof from an unchecked assumption about the initial arguments.
* :func:`infer_borrows` turns a parameter that is inspected but never escapes
  into a borrow.  Explicit ``&`` annotations always win; ``: linear`` forces a
  parameter to stay consuming.

Both passes run after name resolution (and borrow inference after type
inference) so bindings and representation types are available.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

# Backward-compatible facade: the implementation lives in halting/
# and ownership/; every legacy name is re-exported unchanged.
from halting.core import (
    _iter_defs, _reachable_defs, _app_parts, _const_int, _var_uid, _strip_alias, _canonical_uid, _const_value, _is_int_type,
)
from halting.facts import (
    _INT_MIN, _INT_MAX, _MIRROR_OP, _NEGATE_OP, _MatchArmFact, _pattern_key, _if_fact, _collect_calls_with_paths, _comparison, _collect_calls,
)
from halting.rank import (
    _root_vars, _stable_limit, _step_delta, _tail_of, _path_bounds, _strict_comparison_bounds, _string_at_parts, _length_expr, _path_rank_bounds, _path_satisfiable, _expr_key, _const_beta, _common_stable_bound, _decreasing_proof, _increasing_proof, _pattern_child, _collect_foreign_calls, _function_edges, _mutual_structural_proved, _SC_EQ, _SC_STRICT, _measure_kind, _param_measure, _root_position, _call_graph_edges, _compose_sc_graphs, _graph_key, _size_change_terminates, _scc_of_func, _self_recursive, _scc_calls, _scc_size_change_proved, _proved_param, _structural_tuple_proved, _proved_for, _tarjan_function_sccs,
)
from halting.summaries import (
    _LEN_PRIMS, _SUMMARY_MAX_RULES, _SUMMARY_MAX_OUTCOMES, _SUMMARY_MAX_DEPTH, _SummaryLimit, _limit_key, _GuardFact, _negate_guard, _facts_feasible, _facts_imply, _facts_refute, _guard_limit_max, _guard_wrap_safe, _affine_of, _limit_of, _guards_from_condition, _guard_facts_for_op, _guard_facts_from_match, _Aff, _Ge, _Atom, _Rec, _TOP, _SummaryRule, _meet_val, _field_val, _val_satisfies, _SummaryEngine, _prim_value, _constructor_fields, _relations_of, _instantiate_rule, _DiffFact, _value_atom, _diff_bounds_for, _summary_def_facts, _path_entails_guard, _entry_len_key, _entries_imply_lower, _entries_imply_upper, _summary_based_proof, _summary_rank_proof, _stable_bound_proof, _precondition_proof, _precondition_candidates, _comparison_node, _param_var_node, _decreasing_precondition_holds, _increasing_precondition_holds, _param_binding_by_uid, compute_halting_summaries,
)
from halting.witness import (
    _SimUnsupported, _SIM_PRIMS, _sim_int, _sim_value, _apply_sim_prim, _sim_step, _recurrent_state_witness, _state_text, _format_state_witness,
)
from halting.driver import (
    _TermInfo, _arg_const_bounds, _precondition_call_sites, _binding_used_as_value, _precondition_text, _describe_call_arg, check_halting,
)
from ownership.arena_rc import (
    ARRAY_CONSUMING_PRIMS, _ARRAY_READ_PRIMS, _is_array_type, _uid_of, _function_defs, _callee_consumes, _scan_param_consumption, _array_consumption_map, _anonymous_consumption, _recursive_function_uids, _capture_effects,
)
from ownership.borrow import (
    READONLY_PRIMS, STORING_PRIMS, _param_uid_uses, infer_borrows,
)
from ownership.linearity import (
    _LinearState, check_linearity,
)
from ownership.world import (
    _is_world, check_world_linearity,
)

__all__ = [
    "_iter_defs",
    "_reachable_defs",
    "_app_parts",
    "_const_int",
    "_var_uid",
    "_strip_alias",
    "_canonical_uid",
    "_const_value",
    "_is_int_type",
    "_INT_MIN",
    "_INT_MAX",
    "_MIRROR_OP",
    "_NEGATE_OP",
    "_MatchArmFact",
    "_pattern_key",
    "_if_fact",
    "_collect_calls_with_paths",
    "_comparison",
    "_collect_calls",
    "_root_vars",
    "_stable_limit",
    "_step_delta",
    "_tail_of",
    "_path_bounds",
    "_strict_comparison_bounds",
    "_string_at_parts",
    "_length_expr",
    "_path_rank_bounds",
    "_path_satisfiable",
    "_expr_key",
    "_const_beta",
    "_common_stable_bound",
    "_decreasing_proof",
    "_increasing_proof",
    "_pattern_child",
    "_collect_foreign_calls",
    "_function_edges",
    "_mutual_structural_proved",
    "_SC_EQ",
    "_SC_STRICT",
    "_measure_kind",
    "_param_measure",
    "_root_position",
    "_call_graph_edges",
    "_compose_sc_graphs",
    "_graph_key",
    "_size_change_terminates",
    "_scc_of_func",
    "_self_recursive",
    "_scc_calls",
    "_scc_size_change_proved",
    "_proved_param",
    "_structural_tuple_proved",
    "_proved_for",
    "_tarjan_function_sccs",
    "_LEN_PRIMS",
    "_SUMMARY_MAX_RULES",
    "_SUMMARY_MAX_OUTCOMES",
    "_SUMMARY_MAX_DEPTH",
    "_SummaryLimit",
    "_limit_key",
    "_GuardFact",
    "_negate_guard",
    "_facts_feasible",
    "_facts_imply",
    "_facts_refute",
    "_guard_limit_max",
    "_guard_wrap_safe",
    "_affine_of",
    "_limit_of",
    "_guards_from_condition",
    "_guard_facts_for_op",
    "_guard_facts_from_match",
    "_Aff",
    "_Ge",
    "_Atom",
    "_Rec",
    "_TOP",
    "_SummaryRule",
    "_meet_val",
    "_field_val",
    "_val_satisfies",
    "_SummaryEngine",
    "_prim_value",
    "_constructor_fields",
    "_relations_of",
    "_instantiate_rule",
    "_DiffFact",
    "_value_atom",
    "_diff_bounds_for",
    "_summary_def_facts",
    "_path_entails_guard",
    "_entry_len_key",
    "_entries_imply_lower",
    "_entries_imply_upper",
    "_summary_based_proof",
    "_summary_rank_proof",
    "_stable_bound_proof",
    "_precondition_proof",
    "_precondition_candidates",
    "_comparison_node",
    "_param_var_node",
    "_decreasing_precondition_holds",
    "_increasing_precondition_holds",
    "_param_binding_by_uid",
    "compute_halting_summaries",
    "_SimUnsupported",
    "_SIM_PRIMS",
    "_sim_int",
    "_sim_value",
    "_apply_sim_prim",
    "_sim_step",
    "_recurrent_state_witness",
    "_state_text",
    "_format_state_witness",
    "_TermInfo",
    "_arg_const_bounds",
    "_precondition_call_sites",
    "_binding_used_as_value",
    "_precondition_text",
    "_describe_call_arg",
    "check_halting",
    "ARRAY_CONSUMING_PRIMS",
    "_ARRAY_READ_PRIMS",
    "_is_array_type",
    "_uid_of",
    "_function_defs",
    "_callee_consumes",
    "_scan_param_consumption",
    "_array_consumption_map",
    "_anonymous_consumption",
    "_recursive_function_uids",
    "_capture_effects",
    "READONLY_PRIMS",
    "STORING_PRIMS",
    "_param_uid_uses",
    "infer_borrows",
    "_LinearState",
    "check_linearity",
    "_is_world",
    "check_world_linearity",
]
