"""Public ``check_halting`` driver: runs every halting proof on each
recursive SCC and prints warnings with witnesses."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, DataCtor, Def, If, Lam, Lit, LOCAL_DEF,
    Match, TOP_DEF,
    Node, PRIM, RecordField, RecordLit, SumLit, Var, walk,
)
from typecheck import BOX, TAdt, TCon, TList, TNumVar, TVar, prune, rep_of
from errors import TypeError_

from halting.core import _const_value, _iter_defs, _reachable_defs
from halting.facts import _collect_calls_with_paths
from halting.rank import _collect_foreign_calls, _mutual_structural_proved, _path_rank_bounds, _path_satisfiable, _proved_for, _scc_of_func, _scc_size_change_proved, _self_recursive, _tarjan_function_sccs
from halting.summaries import _SummaryEngine, _affine_of, _precondition_proof, _summary_based_proof
from halting.witness import _recurrent_state_witness


class _TermInfo:
    """Termination verdict for one function."""

    __slots__ = ("kind", "reason", "precondition", "checked", "violations",
                 "witness_loc", "used")

    def __init__(self, kind: str) -> None:
        self.kind = kind          # none / proved / conditional / unproved / suppressed
        self.reason = ""
        self.precondition = None  # e.g. ("n", ">=", 0)
        self.checked = 0
        self.violations: list = []
        self.witness_loc = None
        self.used: Set[int] = set()

def _arg_const_bounds(arg: Node, path: list, param_uids: Set[int]):
    """Constant lower/upper bounds of a call argument from path facts."""
    affine = _affine_of(arg, param_uids)
    if affine is None:
        return None
    uid, offset = affine
    if uid is None:
        return (offset, offset)
    lowers, uppers, _nonempty = _path_rank_bounds(uid, path)
    low = None
    high = None
    for expr, entry_off in lowers:
        const = _const_value(expr)
        if const is None:
            continue
        effective = const + entry_off + 1
        low = effective if low is None else max(low, effective)
    for expr, entry_off in uppers:
        const = _const_value(expr)
        if const is None:
            continue
        effective = const + entry_off - 1
        high = effective if high is None else min(high, effective)
    return (None if low is None else low + offset,
            None if high is None else high + offset)

def _precondition_call_sites(program: Node, funcs: Dict[int, Lam], uid: int,
                             pidx: int, direction: str, threshold: int):
    """Check every entry call of *uid* against a precondition.

    Returns ``(checked_count, violations)`` where a violation is
    ``(call, lower_bound_or_None, upper_bound_or_None)``.  Calls inside *uid*
    itself are excluded: those are covered by the rank argument.  A call whose
    argument cannot be bounded is a violation (the proof cannot be applied).
    """
    entries: List[Tuple[App, list, Optional[Lam]]] = []
    seen: Set[int] = set()

    def add_calls(node: Node, lam: Optional[Lam]) -> None:
        calls: List[Tuple[App, list, int]] = []
        _collect_foreign_calls(node, [], calls)
        for call, path, target in calls:
            if target != uid or id(call) in seen:
                continue
            seen.add(id(call))
            entries.append((call, path, lam))

    if isinstance(program, Block):
        for d in program.defs:
            if not isinstance(d.value, Lam):
                add_calls(d.value, None)
        add_calls(program.body, None)
    lam_ids = {id(lam) for lam in funcs.values()}
    for caller_uid, lam in funcs.items():
        if caller_uid == uid:
            continue
        add_calls(lam.body, lam)
    # Anonymous lambdas that are not named definitions: their call sites have
    # no caller parameter context, so the argument cannot be bounded.
    for node in walk(program):
        if isinstance(node, Lam) and id(node) not in lam_ids:
            add_calls(node.body, None)

    checked = 0
    violations: List[Tuple[App, Optional[int], Optional[int]]] = []
    for call, path, lam in entries:
        if not _path_satisfiable(path):
            continue
        checked += 1
        if len(call.args) <= pidx:
            violations.append((call, None, None))
            continue
        param_uids = ({b.uid for b in lam.param_bindings}
                      if lam is not None else set())
        bounds = _arg_const_bounds(call.args[pidx], path, param_uids)
        if bounds is None:
            violations.append((call, None, None))
            continue
        low, high = bounds
        if direction == "decreasing":
            if low is not None and low >= threshold:
                continue
            violations.append((call, low, high))
        else:
            if high is not None and high <= threshold:
                continue
            violations.append((call, low, high))
    return checked, violations

def _binding_used_as_value(program: Node, uid: int) -> bool:
    """Whether a function binding is used other than as a direct call target.

    A conditional proof is only valid when every call site can be checked; a
    function that escapes as a value (alias, partial application, argument,
    return, constructor field, ...) can be called through a path the analysis
    cannot see, so its precondition cannot be verified at the call.
    """
    total = 0
    direct = 0
    for node in walk(program):
        if isinstance(node, Var) and node.binding is not None \
                and node.binding.uid == uid:
            total += 1
    for node in walk(program):
        if (isinstance(node, App) and isinstance(node.func, Var)
                and node.func.binding is not None
                and node.func.binding.uid == uid):
            direct += 1
    # The definition's own binding var does not occur in the AST; the initial
    # occurrence inside the definition is not counted by ``walk`` either.
    return total > direct

def _precondition_text(param: Binding, direction: str, threshold: int) -> str:
    op = ">=" if direction == "decreasing" else "<="
    return f"{param.name} {op} {threshold}"

def _describe_call_arg(param: Binding, low, high) -> str:
    if low is not None and high is not None and low == high:
        return f"{param.name} = {low}"
    if low is not None and high is not None:
        return f"{param.name} in [{low}, {high}]"
    if low is not None:
        return f"{param.name} >= {low}"
    if high is not None:
        return f"{param.name} <= {high}"
    return f"an unproved {param.name}"

def check_halting(program: Node, source: str = "<input>",
                  enabled: bool = True, explain: bool = False) -> List[str]:
    """Warn about recursive functions whose termination cannot be shown.

    The analysis is warning-only and never claims a proof it cannot justify.
    It proves, per SCC of the direct-call graph and callees first:

    * path-sensitive bounded ranks and structural descent (PR-5/6);
    * size-change graphs with the idempotent-closure criterion (PR-8);
    * rank descent through restricted function summaries (PR-7);
    * termination under a one-sided integer precondition, checked at every
      entry call site (PR-9).

    A function is *proved* when its own recursion is well founded; callees are
    handled by their own SCC first.  A summary-based caller proof is only
    counted when the summarised callees are themselves proved unconditionally,
    so the "one root cause -> one warning" rule holds.  Anything outside the
    fragment is a warning: the program is never rejected.
    """

    if not enabled:
        return []
    messages: List[str] = []
    reachable = _reachable_defs(program)
    funcs: Dict[int, Lam] = {}
    names: Dict[int, str] = {}
    ordered_defs: List[Def] = []
    for node in _iter_defs(program):
        if (isinstance(node, Def) and node.binding is not None
                and node.binding.uid in reachable
                and isinstance(node.value, Lam)):
            uid = node.binding.uid
            funcs[uid] = node.value
            names[uid] = node.name
            ordered_defs.append(node)
    if not funcs:
        return []
    sccs = _tarjan_function_sccs(funcs)
    mutual_members: Set[int] = {uid for scc in sccs if len(scc) > 1
                                for uid in scc}
    engine = _SummaryEngine(funcs, mutual_members)
    statuses: Dict[int, _TermInfo] = {}

    def self_pairs(lam: Lam, uid: int) -> List[Tuple[App, list]]:
        pairs: List[Tuple[App, list]] = []
        _collect_calls_with_paths(lam.body, uid, [], pairs)
        return [(call, path) for call, path in pairs
                if _path_satisfiable(path)]

    for scc in sccs:
        members = list(scc)
        recursive = (len(members) > 1
                     or any(_self_recursive(u, funcs) for u in members))
        if not recursive:
            for uid in members:
                statuses[uid] = _TermInfo("none")
            continue
        if len(members) == 1:
            uid = members[0]
            lam = funcs[uid]
            pairs = self_pairs(lam, uid)
            info = _TermInfo("unproved")
            if not pairs:
                info.kind = "proved"
                info.reason = "no feasible recursive call"
                statuses[uid] = info
                continue
            info.witness_loc = pairs[0][0].loc
            proved, reason = _proved_for(lam, uid)
            if proved:
                info.kind = "proved"
                info.reason = reason or "structural descent"
                statuses[uid] = info
                continue
            if _scc_size_change_proved(uid, funcs):
                info.kind = "proved"
                info.reason = "size-change graph closure"
                statuses[uid] = info
                continue
            try:
                summary = _summary_based_proof(lam, uid, engine, statuses,
                                               {uid})
            except Exception:  # pragma: no cover - warning analysis safety net
                # The halting analysis is warning-only: an internal bug in the
                # optional summary fragment must never fail compilation.  It
                # falls back to "not proved" (a warning), never to a proof.
                summary = None
            if summary is not None:
                summary_reason, used = summary
                info.used = used
                unproved_used = [u for u in used
                                 if statuses.get(u) is None
                                 or statuses[u].kind != "proved"]
                if not unproved_used:
                    info.kind = "proved"
                    info.reason = summary_reason
                    info.used = used
                    statuses[uid] = info
                    continue
                # The caller's own recursion is fine; the root cause is the
                # unproved callee, which is/will be reported.  Do not cascade.
                info.kind = "suppressed"
                info.reason = "unproved callee summary"
                statuses[uid] = info
                continue
            info.reason = reason
            pre = _precondition_proof(lam, pairs)
            if pre is not None:
                param, direction, threshold = pre
                pidx = lam.param_bindings.index(param)
                checked, violations = _precondition_call_sites(
                    program, funcs, uid, pidx, direction, threshold)
                info.checked = checked
                info.violations = violations
                info.precondition = (param, direction, threshold)
                if not violations:
                    if _binding_used_as_value(program, uid):
                        # Indirect call sites exist that the check cannot see.
                        info.precondition = None
                        info.reason = (
                            "termination holds only under the precondition "
                            f"'{_precondition_text(param, direction, threshold)}'"
                            ", but the function is used as a value so its call "
                            "sites cannot be checked")
                        statuses[uid] = info
                        continue
                    info.kind = "conditional"
                    statuses[uid] = info
                    continue
            statuses[uid] = info
            continue
        # Mutual recursion: the whole SCC shares one termination argument.
        leader = funcs[members[0]]
        proved = False
        reason = "mutual recursion has no proved decreasing edge"
        if _mutual_structural_proved(leader, members[0], funcs):
            proved = True
            reason = "mutual structural descent"
        elif _scc_size_change_proved(members[0], funcs):
            proved = True
            reason = "size-change graph closure"
        for uid in members:
            if proved:
                info = _TermInfo("proved")
                info.reason = reason
            else:
                # One root cause, one warning: a member whose *own* direct
                # recursion is proved does not get a second warning.  The
                # unproved member that carries the cycle is reported instead.
                lam = funcs[uid]
                pairs = self_pairs(lam, uid)
                direct, direct_reason = _proved_for(lam, uid) if pairs \
                    else (False, None)
                if direct:
                    info = _TermInfo("proved")
                    info.reason = direct_reason or "structural descent"
                else:
                    info = _TermInfo("unproved")
                    info.reason = reason
            lam = funcs[uid]
            foreign: List[Tuple[App, list, int]] = []
            _collect_foreign_calls(lam.body, [], foreign)
            for call, path, target in foreign:
                if target in mutual_members:
                    info.witness_loc = call.loc
                    break
            statuses[uid] = info

    # Structural equality of preconditioned functions is checked against the
    # call graph; a violation is reported where the unproved recursive loop is
    # defined (one warning per function, no cascade).
    for node in ordered_defs:
        uid = node.binding.uid
        info = statuses.get(uid)
        if info is None or info.kind in ("none", "proved", "suppressed"):
            continue
        name = node.name
        loc = node.loc
        if info.kind == "conditional":
            if explain and info.precondition is not None:
                param, direction, threshold = info.precondition
                text = _precondition_text(param, direction, threshold)
                print(f"halting: '{name}' proved under precondition '{text}' "
                      f"by descent on parameter '{param.name}' "
                      f"({info.checked} call site"
                      f"{'' if info.checked == 1 else 's'} checked)",
                      file=__import__("sys").stderr)
            continue
        if info.kind == "unproved" and info.precondition is not None:
            param, direction, threshold = info.precondition
            text = _precondition_text(param, direction, threshold)
            witness = ""
            if info.violations:
                call, low, high = info.violations[0]
                cloc = call.loc
                where = (f"{cloc.source}:{cloc.line}:{cloc.col}"
                         if cloc is not None else "<unknown>")
                witness = (f"; witness: call at {where} passes "
                           f"{_describe_call_arg(param, low, high)}, outside "
                           f"the proved precondition {text}")
            messages.append(
                f"{loc.source}:{loc.line}:{loc.col}: warning: recursion in "
                f"'{name}' may not halt (the proof needs the precondition "
                f"'{text}', which a call site does not satisfy){witness}; "
                f"guard the call so the precondition holds, or add a base "
                f"case covering the remaining inputs")
            continue
        witness = ""
        if info.witness_loc is not None:
            wl = info.witness_loc
            witness = (f"; witness: recursive call at {wl.source}:{wl.line}:"
                       f"{wl.col} has no proved decreasing rank or exit "
                       f"precondition")
        elif uid in mutual_members:
            witness = ("; witness: mutual call cycle has no proved "
                       "decreasing edge")
        if info.precondition is None:
            try:
                recurrent = _recurrent_state_witness(
                    funcs, uid, _scc_of_func(uid, funcs), names)
            except Exception:  # pragma: no cover - simulator safety valve
                recurrent = None
            if recurrent:
                witness += f"; {recurrent}"
        messages.append(
            f"{loc.source}:{loc.line}:{loc.col}: warning: recursion in "
            f"'{name}' may not halt ({info.reason}){witness}; add a base "
            f"case with a strictly decreasing, bounded rank variable, or "
            f"restructure as a structural fold")

    if explain:
        for node in ordered_defs:
            uid = node.binding.uid
            info = statuses.get(uid)
            if info is None:
                continue
            if info.kind == "proved":
                if not info.reason or info.reason == "no feasible recursive call":
                    continue
                if info.reason == "size-change graph closure":
                    print(f"halting: '{node.name}' proved by "
                          f"size-change graph closure", file=__import__("sys").stderr)
                elif info.reason == "mutual structural descent":
                    print(f"halting: '{node.name}' proved by mutual "
                          f"structural descent", file=__import__("sys").stderr)
                elif info.used:
                    used_names = ", ".join(names.get(u, "?")
                                           for u in sorted(info.used))
                    print(f"halting: '{node.name}' proved by descent on "
                          f"parameter '{info.reason}' using summary of "
                          f"{used_names}", file=__import__("sys").stderr)
                else:
                    print(f"halting: '{node.name}' proved by descent on "
                          f"parameter '{info.reason}'",
                          file=__import__("sys").stderr)
            elif info.kind == "unproved":
                print(f"halting: '{node.name}' not proved: {info.reason}",
                      file=__import__("sys").stderr)

    for msg in messages:
        print(msg, file=__import__("sys").stderr)
    return messages
