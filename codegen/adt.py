"""Algebraic-data-type lowering: ``data``/``enum``/record/sum constructors,
arena and boxed match forms, and ADT printers."""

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
    BOX, F64, I64, TAdt, TArrayG, TCon, TEnum, TFun, TList, TRecord, TSum, prune,
    rep_of,
)

from .common import IRBuilder, Storage, Val


class AdtMixin:
    """ADT/enum/record/sum constructors, matches and printers."""

    def _emit_inline_arena_alloc(self, areg: str, data_name: str,
                                 tag: int, raws: List[str]) -> str:
        """Inline the common-case arena allocation fast path.

        The bump is inlined only when the arena has room in its current
        capacity, no row cap is configured, and the free list is empty.  Cap
        enforcement, growth and free-list reuse stay in the runtime slow path.
        The fresh row's reference count starts at one, matching the runtime
        allocator; every generated destructor expects that invariant.
        """
        cap_slot = self.new_reg()
        self.emit_inst(f"{cap_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 0")
        cap = self.new_reg()
        self.emit_inst(f"{cap} = load i64, i64* {cap_slot}")
        count_slot = self.new_reg()
        self.emit_inst(f"{count_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 1")
        count = self.new_reg()
        self.emit_inst(f"{count} = load i64, i64* {count_slot}")
        limit = self.new_reg()
        self.emit_inst(f"{limit} = load i64, i64* @lambda_arena_row_limit")
        free_slot = self.new_reg()
        self.emit_inst(f"{free_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 8")
        free_head = self.new_reg()
        self.emit_inst(f"{free_head} = load i64, i64* {free_slot}")
        has_room = self.new_reg()
        self.emit_inst(f"{has_room} = icmp slt i64 {count}, {cap}")
        no_cap = self.new_reg()
        self.emit_inst(f"{no_cap} = icmp eq i64 {limit}, 0")
        under_limit = self.new_reg()
        self.emit_inst(f"{under_limit} = icmp slt i64 {count}, {limit}")
        cap_ok = self.new_reg()
        self.emit_inst(f"{cap_ok} = or i1 {no_cap}, {under_limit}")
        room = self.new_reg()
        self.emit_inst(f"{room} = and i1 {has_room}, {cap_ok}")
        free_empty = self.new_reg()
        self.emit_inst(f"{free_empty} = icmp slt i64 {free_head}, 0")
        fast_ok = self.new_reg()
        self.emit_inst(f"{fast_ok} = and i1 {room}, {free_empty}")
        fast_bb = self.new_label("arena_fast")
        slow_bb = self.new_label("arena_slow")
        merge_bb = self.new_label("arena_alloc")
        self.emit_inst(f"br i1 {fast_ok}, label %{fast_bb}, label %{slow_bb}")
        self.builder.label(fast_bb)
        fast_id = count
        next_count = self.new_reg()
        self.emit_inst(f"{next_count} = add i64 {fast_id}, 1")
        self.emit_inst(f"store i64 {next_count}, i64* {count_slot}")
        rcs_slot = self.new_reg()
        self.emit_inst(f"{rcs_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 7")
        rcs = self.new_reg()
        self.emit_inst(f"{rcs} = load i64*, i64** {rcs_slot}")
        rc_slot = self.new_reg()
        self.emit_inst(f"{rc_slot} = getelementptr i64, i64* {rcs}, i64 {fast_id}")
        self.emit_inst(f"store i64 1, i64* {rc_slot}")
        fast_wslot = self.new_reg()
        self.emit_inst(f"{fast_wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
        fast_words = self.new_reg()
        self.emit_inst(f"{fast_words} = load i64*, i64** {fast_wslot}")
        self.emit_inst(f"br label %{merge_bb}")
        self.builder.label(slow_bb)
        slow_id = self.new_reg()
        self.emit_inst(
            f"{slow_id} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {tag})")
        slow_wslot = self.new_reg()
        self.emit_inst(f"{slow_wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
        slow_words = self.new_reg()
        self.emit_inst(f"{slow_words} = load i64*, i64** {slow_wslot}")
        self._arena_words_store(data_name, slow_words)
        self.emit_inst(f"br label %{merge_bb}")
        self.builder.label(merge_bb)
        self.terminated = False
        idreg = self.new_reg()
        self.emit_inst(
            f"{idreg} = phi i64 [ {fast_id}, %{fast_bb} ], [ {slow_id}, %{slow_bb} ]")
        words = self.new_reg()
        self.emit_inst(
            f"{words} = phi i64* [ {fast_words}, %{fast_bb} ], [ {slow_words}, %{slow_bb} ]")
        width = self.adt_widths.get(data_name, 0) + 1
        off = self.new_reg()
        self.emit_inst(f"{off} = mul i64 {idreg}, {width}")
        row = self.new_reg()
        self.emit_inst(f"{row} = getelementptr i64, i64* {words}, i64 {off}")
        self.emit_inst(f"store i64 {tag}, i64* {row}")
        for j, raw in enumerate(raws):
            slot = self.new_reg()
            self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
            self.emit_inst(f"store i64 {raw}, i64* {slot}")
        return idreg

    def compile_data_ctor(self, node: DataCtor) -> Val:
        adt = self.adt_schemas.get(node.data_name)
        if not self.dynamic and adt is not None and adt.layout == "arena":
            arena = self.adt_arenas.get(node.data_name)
            if arena is None:
                raise CompileError(f"no arena for data {node.data_name}", node.loc)
            info = adt.variant(node.variant)
            if info is None:
                raise CompileError(f"unknown data variant '{node.variant}'", node.loc)
            _, fields = info
            areg = self.new_reg()
            self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
            raws = []
            for arg, (_, ftype) in zip(node.args, fields):
                v = self.compile(arg, is_tail=False)
                if v is None:
                    raise CompileError("data field produced no value", arg.loc)
                if (isinstance(ftype, TList)
                        and isinstance(ftype.elem, TAdt)
                        and ftype.elem.layout == "arena"):
                    v = self.ensure_owned(v)
                    raw = self.new_reg()
                    self.emit_inst(
                        f"{raw} = call i64 @lambda_arena_attach_list(%AdtArena* {areg}, %Value* {v.name})")
                    raws.append(raw)
                    continue
                frep = rep_of(ftype)
                v = self.coerce(v, frep, ftype)
                if frep == I64:
                    field_rec = (None if self.arena_rc_disabled
                                 else self._arena_rc_type(ftype))
                    if (field_rec is not None
                            and self._is_owned_arena_expr(arg) is None):
                        # A borrowed field: the constructor takes its own
                        # reference.  A fresh ctor/call result is moved instead
                        # and needs no retain.  Different arena data types have
                        # different arenas (and row ids), so retain in the
                        # child's arena, not the constructor's.
                        if field_rec.name == node.data_name:
                            retain_arena = areg
                        else:
                            retain_arena = self.new_reg()
                            self.emit_inst(
                                f"{retain_arena} = load %AdtArena*, %AdtArena** {self.adt_arenas[field_rec.name]}")
                        self.emit_inst(
                            f"call void @lambda_arena_retain(%AdtArena* {retain_arena}, i64 {v.name})")
                    raws.append(v.name)
                elif frep == F64:
                    raw = self.new_reg()
                    self.emit_inst(f"{raw} = bitcast double {v.name} to i64")
                    raws.append(raw)
                else:
                    raise CompileError(
                        "arena ADT field is not scalar/ADT", arg.loc)
            nfields = len(raws)
            if self.atomic_rc:
                # Shared arenas: allocate and fill under the per-arena lock so
                # a concurrent grow cannot move the row between the two steps.
                if 0 < nfields <= 4:
                    fn = f"@lambda_arena_alloc{nfields}"
                    args = ", ".join(["%AdtArena* " + areg, "i64 " + str(node.tag)]
                                      + ["i64 " + r for r in raws])
                    idreg = self.new_reg()
                    self.emit_inst(f"{idreg} = call i64 {fn}({args})")
                else:
                    idreg = self.new_reg()
                    self.emit_inst(
                        f"{idreg} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {node.tag})")
                    for j, raw in enumerate(raws):
                        self.emit_inst(
                            f"call void @lambda_arena_set(%AdtArena* {areg}, i64 {idreg}, i64 {j}, i64 {raw})")
                wslot = self.new_reg()
                self.emit_inst(f"{wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
                words = self.new_reg()
                self.emit_inst(f"{words} = load i64*, i64** {wslot}")
                self._arena_words_store(node.data_name, words)
                return Val(I64, idreg)
            if nfields <= 4 and os.environ.get("LAMBDA_NO_INLINE_ARENA") != "1":
                idreg = self._emit_inline_arena_alloc(
                    areg, node.data_name, node.tag, raws)
                return Val(I64, idreg)
            if 0 < nfields <= 4:
                fn = f"@lambda_arena_alloc{nfields}"
                args = ", ".join(["%AdtArena* " + areg, "i64 " + str(node.tag)]
                                  + ["i64 " + r for r in raws])
                idreg = self.new_reg()
                self.emit_inst(f"{idreg} = call i64 {fn}({args})")
                wslot = self.new_reg()
                self.emit_inst(f"{wslot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
                words = self.new_reg()
                self.emit_inst(f"{words} = load i64*, i64** {wslot}")
                self._arena_words_store(node.data_name, words)
                return Val(I64, idreg)
            idreg = self.new_reg()
            self.emit_inst(f"{idreg} = call i64 @lambda_arena_alloc(%AdtArena* {areg}, i64 {node.tag})")
            words_ptr = self.new_reg()
            wp_slot = self.new_reg()
            self.emit_inst(f"{wp_slot} = getelementptr %AdtArena, %AdtArena* {areg}, i32 0, i32 3")
            self.emit_inst(f"{words_ptr} = load i64*, i64** {wp_slot}")
            off = self.new_reg()
            self.emit_inst(f"{off} = mul i64 {idreg}, {self.adt_widths.get(node.data_name, 0) + 1}")
            row = self.new_reg()
            self.emit_inst(f"{row} = getelementptr i64, i64* {words_ptr}, i64 {off}")
            self._arena_words_store(node.data_name, words_ptr)
            for j, raw in enumerate(raws):
                slot = self.new_reg()
                self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                self.emit_inst(f"store i64 {raw}, i64* {slot}")
            return Val(I64, idreg)
        vals = []
        for a in node.args:
            v = self.compile(a, is_tail=False)
            if v is None:
                raise CompileError("data field produced no value", a.loc)
            v = self.coerce(v, BOX, a.type)
            v = self.ensure_owned(v)
            vals.append(v)
        lst = self.nil_value()
        for v in reversed(vals):
            res = self.new_reg()
            self.emit_inst(f"{res} = call %Value* @lambda_cons(%Value* {v.name}, %Value* {lst.name})")
            lst = Val(BOX, res, owned=True)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = call %Value* @lambda_box_int(i64 {node.tag})")
        res = self.new_reg()
        self.emit_inst(f"{res} = call %Value* @lambda_cons(%Value* {tag}, %Value* {lst.name})")
        return Val(BOX, res, owned=True)

    def compile_sum(self, node: SumLit) -> Val:
        schema = self.record_schemas.get(node.sum_name)
        if not isinstance(schema, TSum):
            raise CompileError(f"unknown sum type '{node.sum_name}'", node.loc)
        info = schema.variant(node.variant)
        if info is None:
            raise CompileError(f"unknown variant '{node.variant}'", node.loc)
        _, fields = info
        if len(fields) != len(node.args):
            raise CompileError(
                f"'{node.variant}' expects {len(fields)} payload fields",
                node.loc)
        rep = "REC:" + node.sum_name
        ty = self.rep_type(rep)
        all_float = schema.word_rep == F64
        cur = "undef"
        tag_reg = self.new_reg()
        self.emit_inst(f"{tag_reg} = insertvalue {ty} {cur}, i64 {node.tag}, 0")
        cur = tag_reg
        for i in range(schema.max_words):
            if all_float:
                word = "0.0"
                if i < len(fields):
                    arg = node.args[i]
                    ftype = fields[i][1]
                    fval = self.compile(arg, is_tail=False)
                    if fval is None:
                        raise CompileError("sum payload produced no value", arg.loc)
                    fval = self.coerce(fval, F64, ftype)
                    word = fval.name
                nxt = self.new_reg()
                self.emit_inst(
                    f"{nxt} = insertvalue {ty} {cur}, double {word}, {i + 1}")
            else:
                word = "0"
                if i < len(fields):
                    arg = node.args[i]
                    ftype = fields[i][1]
                    fval = self.compile(arg, is_tail=False)
                    if fval is None:
                        raise CompileError("sum payload produced no value", arg.loc)
                    fval = self.coerce(fval, rep_of(ftype), ftype)
                    if rep_of(ftype) == F64:
                        word_reg = self.new_reg()
                        self.emit_inst(
                            f"{word_reg} = bitcast double {fval.name} to i64")
                        word = word_reg
                    else:
                        word = fval.name
                nxt = self.new_reg()
                self.emit_inst(
                    f"{nxt} = insertvalue {ty} {cur}, i64 {word}, {i + 1}")
            cur = nxt
        return Val(rep, cur)

    def compile_record(self, node: RecordLit) -> Val:
        rec = self.record_schemas.get(node.record_name)
        if rec is None:
            raise CompileError(
                f"unknown product type '{node.record_name}'", node.loc)
        rep = "REC:" + node.record_name
        ty = self.rep_type(rep)
        cur = "undef"
        for idx, (arg, (_, ftype)) in enumerate(zip(node.args, rec.fields)):
            fval = self.compile(arg, is_tail=False)
            if fval is None:
                raise CompileError("record field produced no value", arg.loc)
            frep = rep_of(ftype)
            fval = self.coerce(fval, frep, ftype)
            nxt = self.new_reg()
            self.emit_inst(
                f"{nxt} = insertvalue {ty} {cur}, "
                f"{self.rep_type(frep)} {fval.name}, {idx}")
            cur = nxt
        return Val(rep, cur)

    def compile_record_field(self, node: RecordField) -> Val:
        value = self.compile(node.value, is_tail=False)
        if value is None:
            raise CompileError("record field base produced no value", node.loc)
        rep = "REC:" + node.record_name
        value = self.coerce(value, rep, node.value.type)
        rec = self.record_schemas.get(node.record_name)
        if rec is None:
            raise CompileError(
                f"unknown product type '{node.record_name}'", node.loc)
        idx = None
        ftype = None
        for i, (fname, ft) in enumerate(rec.fields):
            if fname == node.field_name:
                idx, ftype = i, ft
                break
        if idx is None:
            raise CompileError(
                f"'{node.record_name}' has no field '{node.field_name}'",
                node.loc)
        res = self.new_reg()
        self.emit_inst(
            f"{res} = extractvalue {self.rep_type(rep)} {value.name}, {idx}")
        return Val(rep_of(ftype), res)

    def compile_match(self, node: Match, is_tail: bool) -> Optional[Val]:
        subject_type = prune(node.subject.type)
        if isinstance(subject_type, TAdt):
            if not self.dynamic and subject_type.layout == "arena":
                return self.compile_adt_arena_match(node, subject_type, is_tail)
            return self.compile_adt_match(node, subject_type, is_tail)
        if isinstance(subject_type, TSum):
            return self.compile_sum_match(node, subject_type, is_tail)
        subject = self.compile(node.subject, is_tail=False)
        if subject is None:
            raise CompileError("match subject produced no value", node.subject.loc)
        if self.dynamic or subject.rep == BOX:
            tag = self.new_reg()
            self.emit_inst(f"{tag} = call i64 @lambda_get_int(%Value* {subject.name})")
            self.release(subject)
        elif subject.rep == I64:
            tag = subject.name
        else:
            raise CompileError("match subject must be an enum", node.subject.loc)

        arms = []
        enum_name = None
        for pattern, arm in node.arms:
            info = self.variant_tags.get(pattern)
            if info is None:
                raise CompileError(f"unknown enum variant '{pattern}'", arm.loc)
            name, arm_tag = info
            if enum_name is None:
                enum_name = name
            elif enum_name != name:
                raise CompileError(
                    f"match mixes variants of {enum_name} and {name}", arm.loc)
            arms.append((arm_tag, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore_branch_state() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("match_default")
        arm_bbs = [self.new_label("match_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _), bb in zip(arms, arm_bbs)
        )
        self.emit_inst(
            f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        if is_tail:
            for bb, (_, arm) in zip(arm_bbs, arms):
                self.builder.label(bb)
                self.terminated = False
                restore_branch_state()
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("match_merge")
        for bb, (_, arm) in zip(arm_bbs, arms):
            self.builder.label(bb)
            self.terminated = False
            restore_branch_state()
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")

        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        if common == I64:
            ty = "i64"
            rep = I64
        elif common == F64:
            ty = "double"
            rep = F64
        elif common.startswith("REC:"):
            ty = self.rep_type(common)
            rep = common
        else:
            ty = "%Value*"
            rep = BOX
        res = self.new_reg()
        self.emit_inst(f"{res} = load {ty}, {ty}* {slot}")
        return Val(rep, res, owned=(rep == BOX))

    def compile_adt_arena_match(self, node: Match, rec: TAdt,
                                is_tail: bool) -> Optional[Val]:
        arena = self.adt_arenas.get(rec.name)
        if arena is None:
            raise CompileError(f"no arena for data {rec.name}", node.loc)
        subject = self.compile(node.subject, is_tail=False)
        if subject is None or subject.rep != I64:
            raise CompileError("arena data subject must be an i64 node id", node.subject.loc)
        areg = self.new_reg()  # retained for diagnostics only; rows use the cache
        self.emit_inst(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
        words_ptr = self.new_reg()
        self._arena_words_load(rec.name, words_ptr)
        subj_off = self.new_reg()
        self.emit_inst(f"{subj_off} = mul i64 {subject.name}, {self.adt_widths.get(rec.name, 0) + 1}")
        subject_row = self.new_reg()
        self.emit_inst(f"{subject_row} = getelementptr i64, i64* {words_ptr}, i64 {subj_off}")
        tag = self.new_reg()
        self.emit_inst(f"{tag} = load i64, i64* {subject_row}")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown data variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("arena_default")
        arm_bbs = [self.new_label("arena_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_fields(idx: int, fields) -> None:
            self.push_scope()
            bindings = node.arm_bindings[idx] if idx < len(node.arm_bindings) else []
            row = subject_row
            for j, ((_, ftype), bnd) in enumerate(zip(fields, bindings)):
                slot = self.new_reg()
                self.emit_inst(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                raw = self.new_reg()
                self.emit_inst(f"{raw} = load i64, i64* {slot}")
                if (isinstance(ftype, TList)
                        and isinstance(ftype.elem, TAdt)
                        and ftype.elem.layout == "arena"):
                    lst = self.new_reg()
                    self.emit_inst(
                        f"{lst} = call %Value* @lambda_arena_get_list(%AdtArena* {areg}, i64 {raw})")
                    self.scope_stack[-1][bnd.uid] = Storage(BOX, lst)
                    self.cleanup_stack[-1].append((lst, False))
                    continue
                frep = rep_of(ftype)
                if frep == F64:
                    val = self.new_reg()
                    self.emit_inst(f"{val} = bitcast i64 {raw} to double")
                    self.scope_stack[-1][bnd.uid] = Storage(F64, val)
                else:
                    self.scope_stack[-1][bnd.uid] = Storage(I64, raw)

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_fields(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("arena_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_fields(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("data match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

    def compile_adt_match(self, node: Match, rec: TAdt,
                          is_tail: bool) -> Optional[Val]:
        subject = self.compile(node.subject, is_tail=False)
        if subject is None or subject.rep != BOX:
            raise CompileError("data match subject must be boxed", node.subject.loc)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = call i64 @lambda_adt_tag(%Value* {subject.name})")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown data variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        # Each arm needs the subject for field extraction; take one retained
        # copy per arm and release the original before switching.
        # One retained copy is enough: only the selected switch arm executes
        # and releases it after extracting its fields.
        copy = self.retain(subject)
        copy_slot = self.builder.new_alloca("%Value*")
        self.emit_inst(f"store %Value* {copy.name}, %Value** {copy_slot}")
        self.release(subject)

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("adt_default")
        arm_bbs = [self.new_label("adt_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_fields(idx: int, fields) -> None:
            self.push_scope()
            copy = self.new_reg()
            self.emit_inst(f"{copy} = load %Value*, %Value** {copy_slot}")
            bindings = node.arm_bindings[idx] if idx < len(node.arm_bindings) else []
            for j, bnd in enumerate(bindings):
                ftype = fields[j][1]
                raw = self.new_reg()
                self.emit_inst(f"{raw} = call %Value* @lambda_adt_field(%Value* {copy}, i64 {j})")
                if self.dynamic:
                    # The boxed backend keeps every field boxed, including
                    # scalar data fields; only the typed arena path unboxes.
                    self.scope_stack[-1][bnd.uid] = Storage(BOX, raw)
                    self.cleanup_stack[-1].append((raw, False))
                    continue
                frep = rep_of(ftype)
                val = self.coerce(Val(BOX, raw, owned=True), frep, ftype)
                self.scope_stack[-1][bnd.uid] = Storage(frep, val.name)
                if frep == BOX:
                    self.cleanup_stack[-1].append((val.name, False))
            self.emit_inst(f"call void @lambda_release(%Value* {copy})")

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_fields(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    # Fields bound from the arena/list are owned.  Reading a
                    # field for the return value retains it (compile_var), so
                    # the binding's own reference can be released here even
                    # when the arm returns that field.  A tail return bypasses
                    # pop_scope's cleanup, hence the explicit loop.
                    for entry in reversed(self.cleanup_stack[-1]):
                        self._emit_cleanup_entry(entry)
                    self.cleanup_stack[-1].clear()
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("adt_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_fields(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("data match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

    def compile_sum_match(self, node: Match, rec: TSum,
                          is_tail: bool) -> Optional[Val]:
        subject = self.compile(node.subject, is_tail=False)
        if subject is None:
            raise CompileError("match subject produced no value", node.subject.loc)
        rep = "REC:" + rec.name
        if subject.rep != rep:
            subject = self.coerce(subject, rep, node.subject.type)
        ty = self.rep_type(rep)
        tag = self.new_reg()
        self.emit_inst(f"{tag} = extractvalue {ty} {subject.name}, 0")

        arms = []
        for pattern, arm in node.arms:
            info = rec.variant(pattern)
            if info is None:
                raise CompileError(f"unknown sum variant '{pattern}'", arm.loc)
            arm_tag, fields = info
            arms.append((arm_tag, fields, arm))

        saved_moved = set(self.moved_uids)
        saved_cleanup = [list(c) for c in self.cleanup_stack]
        saved_allowed = self.moves_allowed

        def restore() -> None:
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed and is_tail

        default_bb = self.new_label("sum_default")
        arm_bbs = [self.new_label("sum_arm") for _ in arms]
        cases = " ".join(
            f"i64 {arm_tag}, label %{bb}"
            for (arm_tag, _, _), bb in zip(arms, arm_bbs))
        self.emit_inst(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")

        def bind_payload(arm_idx: int, fields) -> None:
            self.push_scope()
            bindings = (node.arm_bindings[arm_idx]
                        if arm_idx < len(node.arm_bindings) else [])
            for j, bnd in enumerate(bindings):
                ftype = fields[j][1]
                frep = rep_of(ftype)
                if rec.word_rep == F64:
                    word = self.new_reg()
                    self.emit_inst(
                        f"{word} = extractvalue {ty} {subject.name}, {j + 1}")
                    self.scope_stack[-1][bnd.uid] = Storage(F64, word)
                else:
                    word = self.new_reg()
                    self.emit_inst(
                        f"{word} = extractvalue {ty} {subject.name}, {j + 1}")
                    if frep == F64:
                        val = self.new_reg()
                        self.emit_inst(f"{val} = bitcast i64 {word} to double")
                        self.scope_stack[-1][bnd.uid] = Storage(F64, val)
                    else:
                        self.scope_stack[-1][bnd.uid] = Storage(I64, word)

        if is_tail:
            for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
                self.builder.label(bb)
                self.terminated = False
                restore()
                bind_payload(idx, fields)
                value = self.compile(arm, is_tail=True)
                if not self.terminated:
                    self.emit_return(value, arm.type)
                self.pop_scope()
            self.builder.label(default_bb)
            self.emit_inst("call void @lambda_bad_enum()")
            self.emit_inst("unreachable")
            self.terminated = True
            self.moved_uids = set(saved_moved)
            self.cleanup_stack = [list(c) for c in saved_cleanup]
            self.moves_allowed = saved_allowed
            return None

        common = self.node_rep(node)
        slot = self.builder.new_alloca(self.rep_type(common))
        merge_bb = self.new_label("sum_merge")
        for idx, (bb, (_, fields, arm)) in enumerate(zip(arm_bbs, arms)):
            self.builder.label(bb)
            self.terminated = False
            restore()
            bind_payload(idx, fields)
            value = self.compile(arm, is_tail=False)
            if value is None:
                raise CompileError("sum match arm produced no value", arm.loc)
            value = self.coerce(value, common, arm.type)
            self.pop_scope()
            if common == I64:
                self.emit_inst(f"store i64 {value.name}, i64* {slot}")
            elif common == F64:
                self.emit_inst(f"store double {value.name}, double* {slot}")
            elif common.startswith("REC:"):
                sty = self.rep_type(common)
                self.emit_inst(f"store {sty} {value.name}, {sty}* {slot}")
            else:
                self.emit_inst(f"store %Value* {value.name}, %Value** {slot}")
            self.emit_inst(f"br label %{merge_bb}")

        self.builder.label(default_bb)
        self.emit_inst("call void @lambda_bad_enum()")
        self.emit_inst("unreachable")
        self.builder.label(merge_bb)
        self.terminated = False
        self.moved_uids = set(saved_moved)
        self.cleanup_stack = [list(c) for c in saved_cleanup]
        self.moves_allowed = saved_allowed
        res = self.new_reg()
        if common == I64:
            self.emit_inst(f"{res} = load i64, i64* {slot}")
            return Val(I64, res)
        if common == F64:
            self.emit_inst(f"{res} = load double, double* {slot}")
            return Val(F64, res)
        if common.startswith("REC:"):
            sty = self.rep_type(common)
            self.emit_inst(f"{res} = load {sty}, {sty}* {slot}")
            return Val(common, res)
        self.emit_inst(f"{res} = load %Value*, %Value** {slot}")
        return Val(BOX, res, owned=True)

    def _ensure_adt_printer(self, rec: TAdt) -> Optional[str]:
        """Emit a constructor/field printer for an arena-assigned data type."""
        if self.dynamic or rec.layout != "arena":
            return None
        if getattr(self, "legacy_product_names", set()) and rec.name in self.legacy_product_names:
            return None
        if rec._schema is not None:
            rec = rec._schema
        arena = self.adt_arenas.get(rec.name)
        words_g = self.adt_words.get(rec.name)
        if arena is None or words_g is None:
            return None
        key = rec.name
        cached = self.adt_printers.get(key)
        if cached is not None:
            return cached
        fn = "@print_adt_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        self.adt_printers[key] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(i64 %id) {{")
        b.label("entry")
        areg = b.new_reg()
        b.emit(f"{areg} = load %AdtArena*, %AdtArena** {arena}")
        wp = b.new_reg()
        if self.atomic_rc:
            b.emit(f"{wp} = load atomic i64*, i64** {words_g} seq_cst, align 8")
        else:
            b.emit(f"{wp} = load i64*, i64** {words_g}")
        off = b.new_reg()
        b.emit(f"{off} = mul i64 %id, {self.adt_widths.get(rec.name, 0) + 1}")
        row = b.new_reg()
        b.emit(f"{row} = getelementptr i64, i64* {wp}, i64 {off}")
        tag = b.new_reg()
        b.emit(f"{tag} = load i64, i64* {row}")
        default_bb = b.new_label("print_default")
        labels = []
        for variant, arm_tag, _fields in rec.variants:
            labels.append((variant, arm_tag, self.new_label("print_arm")))
        cases = " ".join(f"i64 {tagv}, label %{bb}"
                         for _v, tagv, bb in labels)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")
        for variant, _tagv, bb in labels:
            b.label(bb)
            name_val = self.string_value(variant)
            b.emit(f"call void @lambda_print_ln(%Value* {name_val.name})")
            info = rec.variant(variant)
            fields = info[1] if info is not None else ()
            for j, (_fname, ftype) in enumerate(fields):
                slot = b.new_reg()
                b.emit(f"{slot} = getelementptr i64, i64* {row}, i64 {j + 1}")
                raw = b.new_reg()
                b.emit(f"{raw} = load i64, i64* {slot}")
                ft = prune(ftype)
                if isinstance(ft, TCon) and ft.name in ("Int", "Bool"):
                    b.emit(f"call void @lambda_print_i64(i64 {raw})")
                elif isinstance(ft, TCon) and ft.name == "Float":
                    dbl = b.new_reg()
                    b.emit(f"{dbl} = bitcast i64 {raw} to double")
                    b.emit(f"call void @lambda_print_float(double {dbl})")
                elif isinstance(ft, TAdt) and ft.layout == "arena":
                    nested = self._ensure_adt_printer(ft)
                    if nested is not None:
                        b.emit(f"call void {nested}(i64 {raw})")
                else:
                    placeholder = self.string_value("<field>")
                    b.emit(f"call void @lambda_print_ln(%Value* {placeholder.name})")
            b.emit("ret void")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.raw("}")
        self.functions.append(b.render())
        return fn

    def _ensure_boxed_adt_printer(self, rec: TAdt) -> Optional[str]:
        """Emit a constructor/field printer for the boxed data representation."""
        if rec._schema is not None:
            rec = rec._schema
        if getattr(self, "legacy_product_names", set()) and rec.name in self.legacy_product_names:
            return None
        key = "boxed:" + rec.name
        cached = self.adt_printers.get(key)
        if cached is not None:
            return cached
        fn = "@print_adt_boxed_" + re.sub(r"[^A-Za-z0-9_]", "_", rec.name)
        self.adt_printers[key] = fn
        b = IRBuilder()
        b.raw(f"define internal void {fn}(%Value* %v) {{")
        b.label("entry")
        tag = b.new_reg()
        b.emit(f"{tag} = call i64 @lambda_adt_tag(%Value* %v)")
        default_bb = b.new_label("print_boxed_default")
        labels = []
        for variant, arm_tag, _fields in rec.variants:
            labels.append((variant, arm_tag, self.new_label("print_boxed_arm")))
        cases = " ".join(f"i64 {tagv}, label %{bb}"
                         for _v, tagv, bb in labels)
        b.emit(f"switch i64 {tag}, label %{default_bb} [ {cases} ]")
        for variant, _tagv, bb in labels:
            b.label(bb)
            name_val = self.string_value(variant)
            b.emit(f"call void @lambda_print_ln(%Value* {name_val.name})")
            info = rec.variant(variant)
            fields = info[1] if info is not None else ()
            for j, (_fname, ftype) in enumerate(fields):
                field = b.new_reg()
                b.emit(f"{field} = call %Value* @lambda_adt_field(%Value* %v, i64 {j})")
                ft = prune(ftype)
                if isinstance(ft, TCon) and ft.name in ("Int", "Bool"):
                    val = b.new_reg()
                    b.emit(f"{val} = call i64 @lambda_get_int(%Value* {field})")
                    b.emit(f"call void @lambda_print_i64(i64 {val})")
                elif isinstance(ft, TCon) and ft.name == "Float":
                    val = b.new_reg()
                    b.emit(f"{val} = call double @lambda_get_float(%Value* {field})")
                    b.emit(f"call void @lambda_print_float(double {val})")
                elif isinstance(ft, TAdt):
                    nested = self._ensure_boxed_adt_printer(ft)
                    if nested is not None:
                        b.emit(f"call void {nested}(%Value* {field})")
                else:
                    b.emit(f"call void @lambda_print_ln(%Value* {field})")
                b.emit(f"call void @lambda_release(%Value* {field})")
            b.emit("ret void")
        b.label(default_bb)
        b.emit("call void @lambda_bad_enum()")
        b.emit("unreachable")
        b.raw("}")
        self.functions.append(b.render())
        return fn
