"""Reference-counting and arena reclamation: boxed ownership (retain/
release/box/unbox), PR-17 owned-arena analysis and cleanup emission."""

from __future__ import annotations

import math
import os
import re
from typing import Dict, List, Optional, Set, Tuple

from lambda_ast import (
    App, Binding, Block, Borrow, Def, EnumLit, If, Lam, ListLit, Lit, Match,
    Node, PARAM, PRIM,
    DataCtor, RecordField, RecordLit, SumLit, TOP_DEF, Var, walk,
)
from analysis import IMPURE_PRIMITIVES, PRIM_ARITY, top_level_order
from errors import CompileError
from parser import OP_CANON
from runtime import RUNTIME_IR_DECLS
from typecheck import (
    BOX, F64, I64, TAdt, TArrayG, TCon, TEnum, TFun, TList, TRecord, TSum, TVar,
    prune, rep_of,
)

from .common import ArenaCleanup, IRBuilder, Val, emit_release_ir, emit_retain_ir, is_bool_type

_MISSING = object()


class RcMixin:
    """Reference counting, boxing and PR-17 arena reclamation."""

    def _type_mentions_arena_data(
            self, t, _seen: Optional[Set[str]] = None) -> bool:
        if t is None:
            return True
        t = prune(t)
        if isinstance(t, TVar):
            return True
        if isinstance(t, TFun):
            return True
        if isinstance(t, TList):
            return self._type_mentions_arena_data(t.elem, _seen)
        if isinstance(t, TArrayG):
            return self._type_mentions_arena_data(t.elem, _seen)
        if isinstance(t, TSum):
            for _vname, _tag, fields in t.variants:
                for _fname, ftype in fields:
                    if self._type_mentions_arena_data(ftype, _seen):
                        return True
            return False
        if isinstance(t, TRecord):
            return any(
                self._type_mentions_arena_data(ftype, _seen)
                for _fname, ftype in t.fields
            )
        if isinstance(t, TAdt):
            if t.layout == "arena":
                return True
            seen = set() if _seen is None else _seen
            if t.name in seen:
                return False
            seen.add(t.name)
            for arg in t.args:
                if self._type_mentions_arena_data(arg, seen):
                    return True
            for vname, _tag, _raw_fields in t.variants:
                info = t.variant(vname)
                if info is None:
                    continue
                _vtag, fields = info
                for _fname, ftype in fields:
                    if self._type_mentions_arena_data(ftype, seen):
                        return True
            return False
        return False

    def _direct_children(self, node: Node) -> List[Node]:
        out: List[Node] = []
        slots = set()
        for cls in type(node).__mro__:
            slots.update(getattr(cls, "__slots__", ()))
        for slot in slots:
            if slot in ("loc", "binding", "type", "scheme", "def_node", "lam"):
                continue
            value = getattr(node, slot, None)
            if isinstance(value, Node):
                out.append(value)
            elif isinstance(value, (list, tuple)):
                out.extend(v for v in value if isinstance(v, Node))
        return out

    def _tail_expressions(self, node: Node) -> List[Node]:
        if isinstance(node, Lam):
            return []
        if isinstance(node, Block):
            return self._tail_expressions(node.body)
        if isinstance(node, If):
            return (self._tail_expressions(node.then)
                    + self._tail_expressions(node.else_))
        if isinstance(node, Match):
            out: List[Node] = []
            for _pat, arm in node.arms:
                out.extend(self._tail_expressions(arm))
            return out
        if isinstance(node, Borrow):
            return self._tail_expressions(node.value)
        return [node]

    def _arena_scope_candidate(self, lam: Lam) -> bool:
        def dbg(msg):
            if os.environ.get("LAMBDA_DEBUG_SCOPE"):
                print("scope:", msg)
        if self.dynamic or os.environ.get("LAMBDA_NO_ARENA_SCOPE") == "1":
            dbg("disabled")
            return False
        body = lam.body
        candidates = []
        seen_blocks = set()

        def collect_blocks(node: Node) -> None:
            if isinstance(node, Lam):
                return
            if isinstance(node, Block):
                if id(node) in seen_blocks:
                    return
                seen_blocks.add(id(node))
                for d in node.defs:
                    if (d.binding is not None and d.value.type is not None
                            and isinstance(prune(d.value.type), TAdt)
                            and prune(d.value.type).layout == "arena"):
                        candidates.append(d.binding.uid)
                    collect_blocks(d.value)
                collect_blocks(node.body)
                return
            for child in self._direct_children(node):
                collect_blocks(child)

        collect_blocks(body)
        if not candidates:
            dbg("no candidate defs")
            return False
        dbg(f"candidates {candidates}")
        candidate_uids = set(candidates)
        parent: Dict[int, Node] = {}
        nested_lam: Dict[int, bool] = {}
        stack = [(body, None, False)]
        while stack:
            cur, par, inside = stack.pop()
            if isinstance(cur, Lam):
                inside = True
            parent[id(cur)] = par
            nested_lam[id(cur)] = inside
            for child in self._direct_children(cur):
                stack.append((child, cur, inside))
        tail_ids = {id(t) for t in self._tail_expressions(body)}
        for n in walk(body):
            if not (isinstance(n, Var) and n.binding is not None
                    and n.binding.uid in candidate_uids):
                continue
            if nested_lam.get(id(n)):
                dbg("captured in lambda")
                return False
            par = parent.get(id(n))
            if not isinstance(par, App) or n not in par.args:
                dbg("unsafe use")
                return False
            b = par.func.binding if isinstance(par.func, Var) else None
            if b is None or not b.is_function or b.def_node is None:
                dbg("callee not direct function")
                return False
            callee = b.def_node.value
            if not isinstance(callee, Lam):
                dbg("callee not lambda")
                return False
            if not self.lambda_purity.get(id(callee), False):
                dbg("callee not pure")
                return False
            pos = par.args.index(n)
            if pos >= len(getattr(callee, "params", ())):
                dbg("callee arity/borrow")
                return False
            # Data parameters are often scalar I64 values, for which borrow
            # inference leaves param_borrows false.  Purity plus a non-data
            # return type is the property the reset needs: the callee cannot
            # retain or return the argument through a visible result.
            if self._type_mentions_arena_data(callee.body.type):
                dbg("callee returns data/function")
                return False
            if id(par) in tail_ids:
                dbg("used in tail call")
                return False
        # No arena data may be passed to a tail call: the reset happens before
        # that call and would free it while the callee can still observe it.
        for tail in self._tail_expressions(body):
            if isinstance(tail, App):
                for arg in tail.args:
                    if (arg.type is not None
                            and self._type_mentions_arena_data(arg.type)):
                        dbg("tail argument contains arena data")
                        return False
        read_only = {
            "add", "sub", "mul", "div", "mod", "neg", "eq", "lt", "le", "gt",
            "ge", "not", "and", "or", "arrayi-get", "arrayf-get", "arrayb-get",
            "arrayi-get-ro", "arrayf-get-ro", "arrayb-get-ro", "arrayi-length",
            "arrayf-length", "arrayb-length", "head", "tail", "empty?", "int->str",
            "str->int", "str->list", "str-len", "str-byte-at", "str-codepoint-at",
            "str-byte-length", "str-codepoint-length", "float->int", "int->float",
        }
        for app in (n for n in walk(body) if isinstance(n, App)):
            if not any(a.type is not None and self._type_mentions_arena_data(a.type)
                       for a in app.args):
                continue
            ab = app.func.binding if isinstance(app.func, Var) else None
            if ab is None:
                dbg("data passed through unknown call")
                return False
            if ab.kind == PRIM:
                if ab.name not in read_only:
                    dbg(f"data passed to primitive {ab.name}")
                    return False
            elif not (ab.is_function and ab.def_node is not None and ab.def_node.value
                      is not None and isinstance(ab.def_node.value, Lam)
                      and self.lambda_purity.get(id(ab.def_node.value), False)):
                dbg(f"data passed to non-pure call {ab.name}")
                return False
            elif self._type_mentions_arena_data(ab.def_node.value.body.type):
                dbg(f"data passed to data-returning call {ab.name}")
                return False
        dbg("candidate OK")
        return True

    def _canon_adt(self, t) -> Optional[TAdt]:
        """Return the schema ``TAdt`` behind a (possibly instantiated) type."""
        t = prune(t)
        if not isinstance(t, TAdt):
            return None
        return t._schema if t._schema is not None else t

    def _arena_rc_type(self, t) -> Optional[TAdt]:
        """The schema when *t* is an arena data type safe to reference count.

        A type qualifies when every variant field is a scalar (Int/Bool/Float)
        or another qualifying arena data type.  Types holding lists, functions,
        strings, generic arguments or boxed values keep the old leak-only
        behaviour: no generated destructor can free their rows safely because
        the other field kinds are not reference counted here.
        """
        rec = self._canon_adt(t)
        if rec is None or rec.layout != "arena":
            return None
        if not self._arena_rc_safe(rec):
            return None
        return rec

    def _compute_arena_rc_safe(self) -> None:
        """Greatest-fixpoint safety over all arena schemas."""
        arena_recs = {
            rec.name: rec
            for rec in self.adt_schemas.values()
            if rec.layout == "arena"
        }
        safe = {name: True for name in arena_recs}
        changed = True
        while changed:
            changed = False
            for name, rec in arena_recs.items():
                if not safe[name]:
                    continue
                ok = True
                for _variant, _tag, fields in rec.variants:
                    for _fname, ftype in fields:
                        ft = prune(ftype)
                        if (type(ft) is TCon
                                and ft.name in ("Int", "Bool", "Float")):
                            continue
                        child = self._canon_adt(ft)
                        if (child is None or child.layout != "arena"
                                or not safe.get(child.name, False)):
                            ok = False
                            break
                    if not ok:
                        break
                if not ok:
                    safe[name] = False
                    changed = True
        self.arena_rc_safe = safe

    def _arena_rc_safe(self, rec: TAdt) -> bool:
        rec = rec._schema if rec._schema is not None else rec
        if rec.name in self.arena_rc_safe:
            return self.arena_rc_safe[rec.name]
        self._compute_arena_rc_safe()
        return self.arena_rc_safe.get(rec.name, False)

    def _direct_lam(self, node: Node) -> Optional[Lam]:
        if isinstance(node, Var) and node.binding is not None:
            b = node.binding
            if b.is_function and b.lam is not None:
                return b.lam
        return None

    def _ctor_app_rec(self, node: Node) -> Optional[TAdt]:
        """If *node* calls a data-constructor function, its arena result type."""
        if not isinstance(node, App):
            return None
        head, args = self.flatten_app(node)
        if not (isinstance(head, Var) and head.binding is not None):
            return None
        template = self.ctor_calls.get(head.binding.uid)
        if template is None or len(args) != len(template.args):
            return None
        return self._arena_rc_type(template.type)

    def _nullary_ctor_rec(self, node: Node) -> Optional[TAdt]:
        """If *node* is a nullary constructor value (`Leaf`), its arena type."""
        if not (isinstance(node, Var) and node.binding is not None):
            return None
        b = node.binding
        if b.kind != TOP_DEF or b.def_node is None:
            return None
        value = b.def_node.value
        if isinstance(value, DataCtor) and not value.args:
            return self._arena_rc_type(value.type)
        return None

    @staticmethod
    def _lam_arity(lam: Lam) -> int:
        return len(getattr(lam, "param_bindings", None) or getattr(lam, "params", ()))

    def _is_owned_arena_expr(self, node: Optional[Node]) -> Optional[TAdt]:
        """Does *node* definitely evaluate to a freshly owned data graph?

        Only constructors and calls to functions with an owned-return summary
        (plus if/block/match compositions of them) qualify.  A variable or a
        field extraction is a borrow of someone else's reference and never
        qualifies.  The caller drops these values at scope exit.
        """
        if node is None:
            return None
        rec = self._arena_rc_type(node.type) if node.type is not None else None
        if rec is None:
            return None
        cached = self._owned_expr_memo.get(id(node), _MISSING)
        if cached is not _MISSING:
            return cached
        result: Optional[TAdt] = None
        if isinstance(node, DataCtor):
            if node.data_name == rec.name:
                result = rec
        elif isinstance(node, Var):
            # A nullary constructor is an immortal singleton; taking/dropping
            # a reference to it is a no-op, so it can be treated as owned.
            if self._nullary_ctor_rec(node) is not None:
                result = rec
        elif isinstance(node, If):
            then_rec = self._is_owned_arena_expr(node.then)
            else_rec = self._is_owned_arena_expr(node.else_)
            if (then_rec is not None and else_rec is not None
                    and then_rec.name == rec.name and else_rec.name == rec.name):
                result = rec
        elif isinstance(node, Block):
            result = self._is_owned_arena_expr(node.body)
        elif isinstance(node, Match):
            arm_recs = [self._is_owned_arena_expr(arm) for _pat, arm in node.arms]
            if arm_recs and all(r is not None and r.name == rec.name
                                for r in arm_recs):
                result = rec
        elif isinstance(node, App):
            # Literal constructor calls are compiled as DataCtor expressions
            # by compile_app, so they own their fields like any other ctor.
            if self._ctor_app_rec(node) is not None:
                result = rec
                self._owned_expr_memo[id(node)] = result
                return result
            head, args = self.flatten_app(node)
            lam = self._direct_lam(head)
            if (lam is not None and len(args) == self._lam_arity(lam)
                    and self.owned_return_fns.get(id(lam), False)):
                callee_rec = self._arena_rc_type(lam.body.type)
                if callee_rec is not None and callee_rec.name == rec.name:
                    result = rec
        self._owned_expr_memo[id(node)] = result
        return result

    def _tail_owned_expr(self, node: Node) -> bool:
        """Does tail expression *node* definitely produce a fresh owned graph?"""
        if isinstance(node, Block):
            return self._tail_owned_expr(node.body)
        if isinstance(node, If):
            return (self._tail_owned_expr(node.then)
                    and self._tail_owned_expr(node.else_))
        if isinstance(node, DataCtor):
            return self._arena_rc_type(node.type) is not None
        if isinstance(node, Var):
            return self._nullary_ctor_rec(node) is not None
        if isinstance(node, Match):
            return bool(node.arms) and all(
                self._tail_owned_expr(arm) for _pat, arm in node.arms
            )
        if isinstance(node, App):
            if self._ctor_app_rec(node) is not None:
                return True
            head, args = self.flatten_app(node)
            lam = self._direct_lam(head)
            if lam is None or len(args) != self._lam_arity(lam):
                return False
            if not self.owned_return_fns.get(id(lam), False):
                return False
            # The callee summary only claims ownership when the callee's own
            # result type is the same rc-safe arena type.
            return self._arena_rc_type(lam.body.type) is not None
        return False

    def _compute_owned_return_fns(self, program: Node) -> None:
        """Greatest-fixpoint summary: every returning path yields a fresh graph.

        Starting from "all functions returning an rc-safe arena type are
        owned" and falsifying those with a borrowed return path gives the
        strongest sound summary: recursion through a tail call (for example an
        accumulator loop that wraps its accumulator in a fresh constructor)
        stays owned, while returning a parameter, a field, or the result of a
        non-owning function is rejected.
        """
        lams = [n for n in walk(program) if isinstance(n, Lam)]
        self.owned_return_fns = {id(lam): False for lam in lams}
        candidates = [lam for lam in lams
                      if self._arena_rc_type(lam.body.type) is not None]
        for lam in candidates:
            self.owned_return_fns[id(lam)] = True
        changed = True
        while changed:
            changed = False
            for lam in candidates:
                if not self.owned_return_fns[id(lam)]:
                    continue
                if not self._tail_owned_expr(lam.body):
                    self.owned_return_fns[id(lam)] = False
                    changed = True

    def _flat_call_root(self, node: Node, parent: Dict[int, Node]) -> Node:
        """The outermost application of the flat call whose argument is *node*."""
        par = parent.get(id(node))
        if not (isinstance(par, App) and any(node is a for a in par.args)):
            return node
        cur: Node = par
        nxt = parent.get(id(cur))
        while isinstance(nxt, App) and nxt.func is cur:
            cur = nxt
            nxt = parent.get(id(cur))
        return cur

    def _arena_owned_binding_safe(self, lam: Lam, uid: int) -> bool:
        """Can the local binding *uid* be dropped at the end of its scope?

        The value is owned (its definition is a fresh graph), so every use is
        a borrow of that reference.  Borrows are only safe while the owner is
        alive: passing the value to a provably pure function that cannot return
        arena data, or storing it into a constructor field (which retains it),
        is fine; returning it, matching it, capturing it in a lambda, passing
        it to unknown/impure/array-mutating calls or into a tail call (locals
        are released before the tail call) is not.
        """
        body = lam.body
        parent: Dict[int, Node] = {}
        inside_lam: Dict[int, bool] = {}
        stack: List[Tuple[Node, Optional[Node], bool]] = [(body, None, False)]
        while stack:
            cur, par, inside = stack.pop()
            if isinstance(cur, Lam):
                inside = True
            parent[id(cur)] = par
            inside_lam[id(cur)] = inside
            for child in self._direct_children(cur):
                stack.append((child, cur, inside))
        tail_ids = {id(t) for t in self._tail_expressions(body)}
        for n in walk(body):
            if not (isinstance(n, Var) and n.binding is not None
                    and n.binding.uid == uid):
                continue
            if inside_lam.get(id(n), True):
                return False
            par = parent.get(id(n))
            if isinstance(par, DataCtor) and any(n is a for a in par.args):
                # Constructors own their fields; compile_data_ctor retains a
                # borrowed field so the new graph holds its own reference.
                continue
            if isinstance(par, App) and any(n is a for a in par.args):
                root = self._flat_call_root(n, parent)
                if (isinstance(root, App) and id(root) not in tail_ids
                        and self._ctor_app_rec(root) is not None):
                    # A constructor call is compiled as a DataCtor expression;
                    # the store retains a borrowed field (see above).
                    continue
            if not (isinstance(par, App) and any(n is a for a in par.args)):
                return False
            root = self._flat_call_root(n, parent)
            if not isinstance(root, App) or id(root) in tail_ids:
                return False
            head, args = self.flatten_app(root)
            if not any(n is a for a in args):
                return False
            callee = self._direct_lam(head)
            if callee is None or len(args) != self._lam_arity(callee):
                return False
            if not self.lambda_purity.get(id(callee), False):
                return False
            # A pure function that returns arena data or a function can hand
            # the borrow to its caller; only scalar/enum results are safe.
            if self._type_mentions_arena_data(callee.body.type):
                return False
        return True

    def _compute_owned_arena_bindings(self, lam: Lam) -> Dict[int, TAdt]:
        """Local bindings of *lam* that are freshly owned and safely droppable."""
        candidates: Dict[int, TAdt] = {}

        def visit(node: Node) -> None:
            if isinstance(node, Lam):
                return
            if isinstance(node, Block):
                for d in node.defs:
                    if d.binding is None or d.is_function:
                        continue
                    rec = self._arena_rc_type(d.value.type)
                    if rec is not None and self._is_owned_arena_expr(d.value) is not None:
                        candidates[d.binding.uid] = rec
                    visit(d.value)
                visit(node.body)
                return
            for child in self._direct_children(node):
                visit(child)

        visit(lam.body)
        owned: Dict[int, TAdt] = {}
        for uid, rec in candidates.items():
            if self._arena_owned_binding_safe(lam, uid):
                owned[uid] = rec
        return owned

    def _prepare_arena_reclamation(self, program: Node) -> None:
        self.arena_rc_safe = {}
        self._arena_rc_inprogress = set()
        self._owned_expr_memo = {}
        self._compute_arena_rc_safe()
        self._compute_owned_return_fns(program)

    def _emit_cleanup_entry(self, entry) -> None:
        if isinstance(entry, ArenaCleanup):
            areg = self.new_reg()
            self.emit_inst(
                f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[entry.rec.name]}")
            fn = self._ensure_arena_free_fn(entry.rec)
            step = self.new_reg()
            self.emit_inst(
                f"{step} = bitcast void (%AdtArena*, i64)* {fn} to i8*")
            self.emit_inst(
                f"call void @lambda_arena_drop(%AdtArena* {areg}, i8* {step}, i64 {entry.reg})")
            return
        name, immortal = entry
        if not immortal:
            emit_release_ir(self.builder, name, self.atomic_rc)

    def _ensure_arena_free_fn(self, rec: TAdt) -> str:
        """Emit (once) the recursive destructor for an rc-safe arena type.

        ``free_T(arena, id)`` drops one reference; when that was the last one it
        reads the row, queues each arena-data field for teardown (so the C stack
        does not grow with the data depth) and reclaims the row.
        """
        rec = rec._schema if rec._schema is not None else rec
        cached = self.arena_free_fns.get(rec.name)
        if cached is not None:
            return cached
        fn = "@lambda_adt_free_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        # Register before generating the body so recursive (and mutually
        # recursive) types reference the same function name.
        self.arena_free_fns[rec.name] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(%AdtArena* %arena, i64 %id) inlinehint {{")
        b.label("entry")
        dec = b.new_reg("rc")
        b.emit(f"{dec} = call i64 @lambda_arena_dec(%AdtArena* %arena, i64 %id)")
        last = b.new_reg("last")
        b.emit(f"{last} = icmp ne i64 {dec}, 0")
        free_bb = b.new_label("arena_free_node")
        done_bb = b.new_label("arena_free_done")
        b.emit(f"br i1 {last}, label %{free_bb}, label %{done_bb}")
        b.label(free_bb)
        tag = b.new_reg("tag")
        b.emit(f"{tag} = call i64 @lambda_arena_tag(%AdtArena* %arena, i64 %id)")
        default_bb = b.new_label("arena_free_bad")
        reclaim_bb = b.new_label("arena_free_reclaim")
        cases: List[Tuple[int, str]] = []
        arms: List[Tuple[str, List[Tuple[int, str, str]]]] = []
        for _variant, variant_tag, fields in rec.variants:
            arena_fields: List[Tuple[int, str, str]] = []
            for j, (_fname, ftype) in enumerate(fields):
                child = self._canon_adt(ftype)
                if child is not None and child.layout == "arena":
                    arena_fields.append(
                        (j, self._ensure_arena_free_fn(child),
                         self.adt_arenas[child.name]))
            if arena_fields:
                arm_bb = b.new_label("arena_free_arm")
                cases.append((variant_tag, arm_bb))
                arms.append((arm_bb, arena_fields))
            else:
                cases.append((variant_tag, reclaim_bb))
        case_text = " ".join(
            f"i64 {tagv}, label %{bb}" for tagv, bb in cases)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {case_text} ]")
        for arm_bb, arena_fields in arms:
            b.label(arm_bb)
            for j, child_fn, child_arena_g in arena_fields:
                child = b.new_reg("child")
                b.emit(f"{child} = call i64 @lambda_arena_get(%AdtArena* %arena, i64 %id, i64 {j})")
                step = b.new_reg("step")
                b.emit(f"{step} = bitcast void (%AdtArena*, i64)* {child_fn} to i8*")
                # A field of another data type lives in that type's arena; the
                # worklist must be given the child's arena, not the parent's.
                child_arena = b.new_reg("carena")
                b.emit(f"{child_arena} = load %AdtArena*, %AdtArena** {child_arena_g}")
                b.emit(f"call void @lambda_arena_enqueue_drop(%AdtArena* {child_arena}, i8* {step}, i64 {child})")
            b.emit(f"br label %{reclaim_bb}")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.label(reclaim_bb)
        b.emit(f"call void @lambda_arena_reclaim(%AdtArena* %arena, i64 %id)")
        b.emit("ret void")
        b.label(done_bb)
        b.emit("ret void")
        b.raw("}")
        self.functions.append(b.render())
        return fn

    def _arena_words_load(self, data_name: str, dest: str) -> None:
        if self.atomic_rc:
            self.emit_inst(
                f"{dest} = load atomic i64*, i64** {self.adt_words[data_name]} seq_cst, align 8")
        else:
            self.emit_inst(f"{dest} = load i64*, i64** {self.adt_words[data_name]}")

    def _arena_words_store(self, data_name: str, value: str) -> None:
        if self.atomic_rc:
            self.emit_inst(
                f"store atomic i64* {value}, i64** {self.adt_words[data_name]} seq_cst, align 8")
        else:
            self.emit_inst(f"store i64* {value}, i64** {self.adt_words[data_name]}")

    def _emit_arena_scope_marks(self) -> Optional[dict]:
        marks = {}
        for name in sorted(self.adt_arenas):
            areg = self.new_reg()
            self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {self.adt_arenas[name]}")
            rows = self.new_reg()
            self.emit_inst(f"{rows} = call i64 @lambda_arena_mark(%AdtArena* {areg})")
            edges = self.new_reg()
            self.emit_inst(f"{edges} = call i64 @lambda_arena_mark_edges(%AdtArena* {areg})")
            marks[name] = (areg, rows, edges)
        return marks

    def _emit_arena_scope_reset(self) -> None:
        marks = getattr(self, "current_arena_scope_marks", None)
        if not marks:
            return
        for _name, (areg, rows, edges) in marks.items():
            self.emit_inst(
                f"call void @lambda_arena_reset(%AdtArena* {areg}, i64 {rows}, i64 {edges})")

    def coerce(self, val: Val, target: str, type_hint) -> Val:
        if val.rep == target:
            return val
        if target == BOX:
            return self.box(val, type_hint)
        if target == F64:
            return self.unbox_float(val)
        if target == I64:
            if val.rep == F64:
                raise CompileError(
                    "cannot implicitly convert Float to Int; use float->int",
                    getattr(type_hint, "loc", None))
            return self.unbox(val, type_hint)
        if target.startswith("REC:"):
            if val.rep == BOX:
                return self._unbox_record(val, target)
            raise CompileError(
                "cannot implicitly convert to a product type",
                getattr(type_hint, "loc", None))
        raise CompileError(f"cannot coerce {val.rep} to {target}")

    def _rec_size(self, rep: str, type_hint) -> int:
        t = getattr(type_hint, "type", None)
        if isinstance(t, TSum):
            return (1 + t.max_words) * 8
        rec = self.record_schemas.get(rep[4:])
        if isinstance(rec, TSum):
            return (1 + rec.max_words) * 8
        if isinstance(rec, TRecord):
            return len(rec.fields) * 8
        # Data-backed arena/boxed values already use I64/BOX, not REC.
        return 8

    def box(self, val: Val, type_hint) -> Val:
        if val.rep.startswith("REC:"):
            # Copy the inline struct into an ArrayB value so it can live in a
            # list or generic array.  All fields are scalar words, so bytes are
            # a complete value copy and the normal ArrayB RC/free path applies.
            ty = self.rep_type(val.rep)
            slot = self.builder.new_alloca(ty)
            self.emit_inst(f"store {ty} {val.name}, {ty}* {slot}")
            raw = self.new_reg()
            self.emit_inst(f"{raw} = bitcast {ty}* {slot} to i8*")
            size = self._rec_size(val.rep, type_hint)
            res = self.new_reg()
            self.emit_inst(
                f"{res} = call %Value* @lambda_box_record_bytes(i8* {raw}, "
                f"i64 {size})")
            return Val(BOX, res, owned=True)
        if val.rep == BOX:
            return val
        if val.rep == F64:
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_box_float(double {val.name})")
            return Val(BOX, res, owned=True)
        fn = "@lambda_box_bool" if (not self.dynamic and is_bool_type(type_hint)) else "@lambda_box_int"
        res = self.new_reg()
        self.emit_inst(f"{res} = call %Value* {fn}(i64 {val.name})")
        return Val(BOX, res, owned=True)

    def _unbox_record(self, val: Val, target: str) -> Val:
        ty = self.rep_type(target)
        raw = self.new_reg()
        self.emit_inst(f"{raw} = call i8* @lambda_record_bytes(%Value* {val.name})")
        ptr = self.new_reg()
        self.emit_inst(f"{ptr} = bitcast i8* {raw} to {ty}*")
        res = self.new_reg()
        self.emit_inst(f"{res} = load {ty}, {ty}* {ptr}")
        if val.owned:
            # The boxed bytes were only needed for the load; the value is now
            # an inline copy.  Release the box so array/list elements do not
            # leak when they are matched or projected.
            self.release(val)
        return Val(target, res)

    def unbox(self, val: Val, type_hint) -> Val:
        if val.rep == I64:
            return val
        if val.rep.startswith("REC:"):
            raise CompileError(
                "product values have no implicit scalar conversion",
                getattr(type_hint, "loc", None))
        if val.rep == F64:
            raise CompileError(
                "cannot implicitly convert Float to Int; use float->int",
                getattr(type_hint, "loc", None))
        fn = "@lambda_get_bool" if (not self.dynamic and is_bool_type(type_hint)) else "@lambda_get_int"
        res = self.new_reg()
        self.emit_inst(f"{res} = call i64 {fn}(%Value* {val.name})")
        self.release(val)
        return Val(I64, res)

    def unbox_float(self, val: Val) -> Val:
        if val.rep == F64:
            return val
        if val.rep != BOX:
            raise CompileError("cannot implicitly convert Int to Float; use int->float")
        res = self.new_reg()
        self.emit_inst(f"{res} = call double @lambda_get_float(%Value* {val.name})")
        self.release(val)
        return Val(F64, res)

    def retain(self, val: Val) -> Val:
        if val.rep == BOX and not val.immortal:
            emit_retain_ir(self.builder, val.name, self.atomic_rc)
            val.owned = True
        return val

    def ensure_owned(self, val: Val) -> Val:
        if val.rep == BOX and val.borrowed:
            raise CompileError(
                "a borrowed inspection cannot be consumed, stored, or returned")
        if val.rep == BOX and not val.owned and not val.immortal:
            return self.retain(val)
        return val

    def release(self, val: Optional[Val]) -> None:
        if val is None:
            return
        if val.rep == BOX and val.owned and not val.immortal:
            emit_release_ir(self.builder, val.name, self.atomic_rc)
            val.owned = False
