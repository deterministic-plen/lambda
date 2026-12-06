#!/usr/bin/env python3
"""Conservative reference-count verifier for Lambda LLVM IR.

Lambda has two forms of the dup/drop fast path in generated IR:

* **default (inline RC)** -- ``LAMBDA_ATOMIC_RC`` unset: each dup/drop is
  emitted inline as a reference-count field update
  (``getelementptr %Value ... i32 0, i32 1``, ``load i32``,
  ``icmp``/``add``|``sub``/``select``, ``store``; a drop also has the
  zero-test branch to an ``rc_free`` block that calls
  ``lambda_release_zero``);
* **explicit RC** -- ``LAMBDA_EXPLICIT_RC=1``: every dup/drop is an explicit
  ``call void @lambda_retain(%Value* X)`` / ``call void @lambda_release(%Value* X)``.

This tool accepts either form.  Inline patterns are normalised to virtual
retain/release events, so the same conservative checks run for both:
anything outside the supported fragment is reported as *unverified* and never
as a violation, so correct generated IR cannot false-fail.

Checked (proven violations make the process exit nonzero):

* operand shape: every dup/drop target is a ``%Value*`` SSA value, parameter
  or ``%Value`` global -- never ``null``, ``undef``, a constant expression or
  a wrongly typed value;
* double drop: a release is reachable with zero tracked references left, on
  straight-line code or on a basic-block path where the ownership count is
  provable (a refcount-style must/may analysis over the CFG);
* branches and loops: the ownership analysis follows ``br``/``switch`` edges
  (merges union the possible counts) and reaches a fixpoint, so a release can
  be proven dead on one arm of a branch or on a later loop iteration;
* closure guards: a ``lambda_check_function`` call either dominates a matching
  indirect closure call on every path, or is reported as unverified; an
  indirect call with no recognised guard is reported as unverified;
* null closures: ``lambda_check_function(%Value* null)``, ``null`` passed as a
  function argument to a parameter the callee uses as a closure, and ``null``
  passed to a known higher-order runtime primitive are violations.

Supported fragment for the ownership analysis (see ``docs/rc.md``): straight
line code, ``br`` / ``switch`` / ``unreachable`` terminators, ``ret``, loops,
``phi`` nodes of ``%Value*``, direct and indirect calls, literal-condition
branches, and the ownership conventions of the compiler's generated IR (boxed
owned parameters and captures enter a function with one reference; values
created by a call that returns ``%Value*`` or loaded from a ``%Value*`` slot
start with one tracked reference).  Calls are *not* modelled as consuming
their arguments, and aliasing between distinct SSA names is not modelled;
both only lose detections, never create them.  Borrowed (``nocapture
readonly``) parameters enter a function with no owned reference: generated IR
may retain one to hand ownership to a consuming callee, but a release without
such a retain is a violation.  Inline fast-path patterns that do not match the
recognised shape are reported as ``inline-rc-unrecognised`` and disable the
ownership analysis for their function (still no false-fail).

Usage::

    python tools/rc_verifier.py FILE.ll            # human summary
    python tools/rc_verifier.py FILE.ll --json     # machine-readable report
    python tools/rc_verifier.py FILE.ll --strict   # unverified constructs fail

Exit status: ``0`` verified or clean (no proven violation), ``1`` proven
violation, ``2`` could not read/parse the IR, ``3`` (only with ``--strict``)
no violation but unverified constructs remain.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

VALUE_TYPE = "%Value"
VALUE_PTR = "%Value*"
ARENA_TYPE = "%AdtArena"
ARENA_PTR = "%AdtArena*"

RETAIN = "@lambda_retain"
RELEASE = "@lambda_release"
RELEASE_ZERO = "@lambda_release_zero"
CHECK_FUNCTION = "@lambda_check_function"

ARENA_ALLOC_CALLS = {
    "@lambda_arena_alloc",
    "@lambda_arena_alloc1",
    "@lambda_arena_alloc2",
    "@lambda_arena_alloc3",
    "@lambda_arena_alloc4",
}
ARENA_RETAIN = "@lambda_arena_retain"
ARENA_DEC = "@lambda_arena_dec"
ARENA_RECLAIM = "@lambda_arena_reclaim"
ARENA_MAKE_IMMORTAL = "@lambda_arena_make_immortal"
ARENA_DROP = "@lambda_arena_drop"
ARENA_ENQUEUE_DROP = "@lambda_arena_enqueue_drop"
ARENA_RC_CALLS: Dict[str, int] = {
    ARENA_RETAIN: 2,
    ARENA_DEC: 2,
    ARENA_RECLAIM: 2,
    ARENA_MAKE_IMMORTAL: 2,
    ARENA_DROP: 3,
    ARENA_ENQUEUE_DROP: 3,
}

#: Explicit dup/drop calls handled by the ownership analysis: callee -> kind
#: recorded in reports.  ``lambda_release_zero`` is deliberately excluded: it
#: is the inline-RC free callback (called after the inlined decrement already
#: reached zero), not part of the explicit dup/drop fragment.
RC_CALLS: Dict[str, str] = {
    RETAIN: "retain",
    RELEASE: "release",
}

#: Calls that return ``%Value*`` but whose result is not modelled as a fresh
#: owned claim (a borrowed return such as ``lambda_arrayf_require_len``, or a
#: value whose ownership the verifier deliberately does not track).  A later
#: release of such a result is reported as unverified instead of being counted.
BORROWED_RETURN_CALLS = {
    "@lambda_arrayf_require_len",
    "@lambda_op_immortalize",
}

#: Known higher-order runtime primitives and the argument positions that take a
#: function value.  ``null`` in one of those positions is a violation.
HO_RUNTIME_ARG_POSITIONS: Dict[str, Set[int]] = {
    "@lambda_op_map": {0},
    "@lambda_op_pmap": {0},
    "@lambda_arrayf_map": {0},
    "@lambda_arrayf_pmap": {0},
    "@lambda_arrayf_pmap_into": {0},
    "@lambda_arrayi_pmap": {0},
    "@lambda_arrayi_pmap_chunk": {0},
    "@lambda_gpu_arrayf_pmap": {0},
    "@lambda_gpu_arrayf_pmap1": {0},
}

#: Ownership counts are tracked exactly up to this value; larger counts are
#: saturated (``MAX_COUNT`` means "at least MAX_COUNT references").  Saturation
#: keeps loops that retain without releasing finite, and never invents a zero.
MAX_COUNT = 4

LINKAGE_WORDS = {
    "internal", "private", "external", "available_externally", "linkonce",
    "linkonce_odr", "weak", "weak_odr", "appending", "common", "hidden",
    "protected", "dllimport", "dllexport", "unnamed_addr", "local_unnamed_addr",
}

RE_FUNC_DEF = re.compile(r"^define\s+(?P<rest>.*)$")
RE_DECL = re.compile(
    r"^declare(?:\s+(?:internal|private|external))?\s+(?P<ret>\S+)\s+"
    r"(?P<name>@[A-Za-z0-9_.$-]+)\s*\(")
RE_GLOBAL = re.compile(
    r"^(?P<name>@[A-Za-z0-9_.$-]+)\s*=\s*.*?"
    r"\b(?:global|constant)\s+(?P<ty>[^\s{]+)")
RE_TYPE_DEF = re.compile(r"^(?P<name>%[A-Za-z0-9_.$-]+)\s*=\s*type\b")
RE_LABEL = re.compile(r"^(?P<name>[A-Za-z0-9_.$-]+):\s*$")
RE_REG = re.compile(r"^%[A-Za-z0-9_.$-]+$")
RE_GLOBAL_VALUE = re.compile(r"^@[A-Za-z0-9_.$-]+$")
#: ``getelementptr %Value, %Value* X, i32 0, i32 1`` -- address of the rc field.
RE_RC_GEP_FIELD = re.compile(
    r"^getelementptr\s+(?:inbounds\s+)?%Value,\s*%Value\*\s+"
    r"(?P<value>%[A-Za-z0-9_.$-]+|@[A-Za-z0-9_.$-]+),\s*"
    r"i32 0,\s*i32 1$")
RE_SIMPLE_CONST = re.compile(
    r"^(?:null|undef|poison|true|false|zeroinitializer|none|"
    r"-?0x[0-9A-Fa-f]+|-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)$")


class IRParseError(Exception):
    """Raised when the file does not look like LLVM IR this tool can read."""


# ---------------------------------------------------------------------------
# IR data model
# ---------------------------------------------------------------------------


@dataclass
class Param:
    type: str
    name: Optional[str]
    attrs: str = ""

    @property
    def borrowed(self) -> bool:
        """Borrowed parameters carry ``nocapture``/``readonly`` in the IR."""
        words = set(self.attrs.split())
        return "nocapture" in words or "readonly" in words


@dataclass
class Operand:
    raw: str
    type: Optional[str]
    value: Optional[str]  # '%reg', '@global', or None for a constant
    constant: bool = False

    @property
    def is_null(self) -> bool:
        return self.raw.strip() == "null" or self.raw.strip().endswith(" null")


@dataclass
class Call:
    callee: str
    direct: bool
    ret_type: str
    args: List[Operand]


@dataclass
class Instruction:
    raw: str
    line: int
    index: int
    body: str
    result: Optional[str] = None
    result_type: Optional[str] = None
    opcode: str = ""
    call: Optional[Call] = None
    terminator: bool = False
    successor_labels: Tuple[str, ...] = ()
    phi_incoming: Optional[List[Tuple[str, str]]] = None
    #: ``"retain"``/``"release"`` for a normalised inline fast-path pattern.
    inline_rc_kind: Optional[str] = None
    inline_rc_value: Optional[str] = None

    @property
    def rhs(self) -> str:
        """Instruction text without the ``%result =`` assignment."""
        if "=" in self.body:
            return self.body.split("=", 1)[1].strip()
        return self.body.strip()


@dataclass
class BasicBlock:
    name: str
    instrs: List[Instruction] = field(default_factory=list)

    @property
    def terminator(self) -> Optional[Instruction]:
        for inst in reversed(self.instrs):
            if inst.terminator:
                return inst
        return None

    @property
    def successors(self) -> List[str]:
        term = self.terminator
        return list(term.successor_labels) if term is not None else []


@dataclass
class Function:
    name: str
    ret_type: str
    params: List[Param]
    blocks: List[BasicBlock]
    block_map: Dict[str, BasicBlock] = field(default_factory=dict)
    supported: bool = True
    unsupported_reason: str = ""
    param_index: Dict[str, int] = field(default_factory=dict)
    def_types: Dict[str, Optional[str]] = field(default_factory=dict)
    inline_retains: int = 0
    inline_releases: int = 0
    #: Inline RC patterns found but not recognised; ownership analysis is
    #: skipped for the whole function when this is non-empty.
    inline_problems: List[str] = field(default_factory=list)

    def finish(self) -> None:
        self.block_map = {bb.name: bb for bb in self.blocks}
        self.param_index = {
            p.name: i for i, p in enumerate(self.params) if p.name is not None}
        self.def_types = {}
        for bb in self.blocks:
            for inst in bb.instrs:
                if inst.result is not None:
                    self.def_types[inst.result] = inst.result_type

    def is_local(self, name: str) -> bool:
        return name in self.param_index or name in self.def_types

    def param_type(self, name: str) -> Optional[str]:
        idx = self.param_index.get(name)
        return self.params[idx].type if idx is not None else None


@dataclass
class Module:
    path: str
    functions: List[Function] = field(default_factory=list)
    globals: Dict[str, str] = field(default_factory=dict)
    declarations: Dict[str, str] = field(default_factory=dict)
    type_defs: Dict[str, str] = field(default_factory=dict)

    def function_map(self) -> Dict[str, Function]:
        return {fn.name: fn for fn in self.functions}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    kind: str
    message: str
    function: str = ""
    block: str = ""
    line: int = 0
    instruction: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "message": self.message,
            "function": self.function,
            "block": self.block,
            "line": self.line,
            "instruction": self.instruction,
        }


@dataclass
class Report:
    path: str
    violations: List[Finding] = field(default_factory=list)
    unverified: List[Finding] = field(default_factory=list)
    functions: int = 0
    blocks: int = 0
    retains: int = 0
    releases: int = 0
    inline_retains: int = 0
    inline_releases: int = 0
    indirect_calls: int = 0
    guarded_calls: int = 0

    @property
    def status(self) -> str:
        if self.violations:
            return "violation"
        if self.unverified:
            return "clean-unverified"
        return "verified"

    @property
    def ok(self) -> bool:
        return not self.violations

    def as_dict(self) -> dict:
        return {
            "file": self.path,
            "status": self.status,
            "ok": self.ok,
            "violations": [v.as_dict() for v in self.violations],
            "unverified": [u.as_dict() for u in self.unverified],
            "stats": {
                "functions": self.functions,
                "blocks": self.blocks,
                "retains": self.retains,
                "releases": self.releases,
                "inline_retains": self.inline_retains,
                "inline_releases": self.inline_releases,
                "indirect_calls": self.indirect_calls,
                "guarded_calls": self.guarded_calls,
            },
        }


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def strip_metadata(text: str) -> str:
    """Drop trailing LLVM metadata attachments (``, !invariant.load !0``)."""
    return re.sub(r"(?:,\s*![A-Za-z0-9_.-]+\s+!?[0-9]+)+\s*$", "", text).strip()


def split_top_level(text: str, maxsplit: int = -1) -> List[str]:
    """Split ``text`` on commas that are not nested in (), [], {} or <>."""
    parts: List[str] = []
    depth = 0
    current: List[str] = []
    opening = "([{<"
    closing = ")]}>"
    for ch in text:
        if ch in opening:
            depth += 1
        elif ch in closing:
            depth = max(0, depth - 1)
        if ch == "," and depth == 0 and (maxsplit < 0 or len(parts) < maxsplit):
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def parse_operand(text: str) -> Operand:
    raw = text.strip()
    if not raw:
        return Operand(raw=raw, type=None, value=None, constant=True)
    if RE_SIMPLE_CONST.match(raw):
        return Operand(raw=raw, type=None, value=None, constant=True)
    if raw.startswith("@"):
        # A bare global value, e.g. ``@lambda_nil_value``.
        if RE_GLOBAL_VALUE.match(raw):
            return Operand(raw=raw, type=None, value=raw, constant=False)
        return Operand(raw=raw, type=None, value=None, constant=True)
    if raw.startswith("%") and " " not in raw:
        # Bare register value, e.g. ``%r1`` (constant expressions never
        # start with '%' at the top level of a call argument).
        if RE_REG.match(raw):
            return Operand(raw=raw, type=None, value=raw, constant=False)
        return Operand(raw=raw, type=None, value=None, constant=True)
    parts = raw.rsplit(None, 1)
    if len(parts) == 2:
        ty, value = parts
        if value.startswith("@") and RE_GLOBAL_VALUE.match(value):
            return Operand(raw=raw, type=ty.strip(), value=value, constant=False)
        if value.startswith("%") and RE_REG.match(value):
            return Operand(raw=raw, type=ty.strip(), value=value, constant=False)
        if RE_SIMPLE_CONST.match(value):
            return Operand(raw=raw, type=ty.strip(), value=None, constant=True)
    # Constant expression or a type we do not model: keep the raw text.
    first = raw.split(None, 1)[0]
    return Operand(raw=raw, type=first, value=None, constant=True)


def parse_params(text: str) -> List[Param]:
    params: List[Param] = []
    for chunk in split_top_level(text):
        chunk = chunk.strip()
        if not chunk or chunk == "void":
            continue
        tokens = chunk.split()
        ty = tokens[0]
        name: Optional[str] = None
        attrs: List[str] = []
        for tok in tokens[1:]:
            if tok.startswith("%") and RE_REG.match(tok):
                name = tok
            else:
                attrs.append(tok)
        params.append(Param(type=ty, name=name, attrs=" ".join(attrs)))
    return params


def parse_arg_values(text: str) -> List[Operand]:
    args: List[Operand] = []
    for chunk in split_top_level(text):
        if chunk.strip():
            args.append(parse_operand(chunk))
    return args


def infer_def_type(opcode: str, rhs: str, call: Optional[Call]) -> Optional[str]:
    """Best-effort LLVM result type for a definition, or None if unknown."""
    if call is not None:
        return call.ret_type
    if opcode == "load":
        first = split_top_level(rhs, maxsplit=1)[0].strip()
        if first.startswith("load "):
            first = first[5:].strip()
        tokens = first.split()
        return tokens[-1] if tokens else None
    if opcode == "phi":
        tokens = rhs.split()
        return tokens[0] if tokens else None
    if opcode in ("bitcast", "inttoptr", "ptrtoint", "addrspacecast"):
        if " to " in rhs:
            return rhs.rsplit(" to ", 1)[1].strip()
        return None
    if opcode == "alloca":
        tokens = rhs.split()
        if not tokens:
            return None
        return tokens[0] + "*"
    if opcode == "select":
        chunks = split_top_level(rhs)
        if len(chunks) >= 2:
            tokens = chunks[1].split()
            return tokens[0] if tokens else None
        return None
    if opcode in ("add", "sub", "mul", "sdiv", "udiv", "srem", "urem", "shl",
                  "lshr", "ashr", "and", "or", "xor"):
        return None
    return None


def parse_function_header(line: str) -> Optional[Tuple[str, str, str, str]]:
    """Return ``(ret_type, name, params_text, attrs)`` for a ``define`` line."""
    m = RE_FUNC_DEF.match(line)
    if not m:
        return None
    rest = m.group("rest").strip()
    base = rest
    while True:
        parts = base.split(None, 1)
        if len(parts) == 2 and parts[0] in LINKAGE_WORDS:
            base = parts[1]
        else:
            break
    match = re.match(r"(?P<ret>\S+)\s+(?P<name>@[A-Za-z0-9_.$-]+)\(", base)
    if not match:
        return None
    ret_type = match.group("ret")
    name = match.group("name")
    after = base[match.end():]
    depth = 1
    i = 0
    while i < len(after) and depth:
        ch = after[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    if depth != 0:
        return None
    params_text = after[:i]
    tail = after[i + 1:].strip()
    if tail.endswith("{"):
        tail = tail[:-1].strip()
    return ret_type, name, params_text, tail


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class IRParser:
    """Line-oriented parser for the structured LLVM IR the compiler emits."""

    def __init__(self, text: str, path: str = "<memory>") -> None:
        self.text = text
        self.path = path
        self.module = Module(path=path)
        self._lines = text.splitlines()

    # -- entry point ----------------------------------------------------

    def parse(self) -> Module:
        current: Optional[Function] = None
        current_block: Optional[BasicBlock] = None
        for lineno, line in enumerate(self._lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith(";") or stripped.startswith("!"):
                continue
            if current is not None:
                if line.startswith("}"):
                    self._close_function(current)
                    current = None
                    current_block = None
                    continue
                label = RE_LABEL.match(line)
                if label and not line.startswith(" "):
                    current_block = BasicBlock(name=label.group("name"))
                    current.blocks.append(current_block)
                    continue
                if current_block is None:
                    raise IRParseError(
                        f"{self.path}:{lineno}: instruction outside a basic block")
                try:
                    inst = self._parse_instruction(stripped, lineno,
                                                   len(current_block.instrs))
                except IRParseError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive
                    raise IRParseError(
                        f"{self.path}:{lineno}: cannot parse instruction "
                        f"{stripped!r}: {exc}") from exc
                current_block.instrs.append(inst)
                continue
            if line.startswith("define"):
                header = parse_function_header(stripped)
                if header is None:
                    raise IRParseError(
                        f"{self.path}:{lineno}: cannot parse function header")
                ret_type, name, params_text, _attrs = header
                current = Function(name=name, ret_type=ret_type,
                                   params=parse_params(params_text), blocks=[])
                current_block = None
                continue
            decl = RE_DECL.match(stripped)
            if decl:
                self.module.declarations[decl.group("name")] = decl.group("ret")
                continue
            gdef = RE_GLOBAL.match(stripped)
            if gdef:
                self.module.globals[gdef.group("name")] = gdef.group("ty").rstrip(",")
                continue
            tdef = RE_TYPE_DEF.match(stripped)
            if tdef:
                self.module.type_defs[tdef.group("name")] = stripped
                continue
            # Other module-level lines (attributes, module asm, ...) are ignored.
        if current is not None:
            raise IRParseError(
                f"{self.path}: unterminated function definition {current.name}")
        if not self.module.functions:
            raise IRParseError(
                f"{self.path}: no function definitions found")
        return self.module

    def _close_function(self, fn: Function) -> None:
        if not fn.blocks:
            raise IRParseError(
                f"{self.path}: function {fn.name} has no basic blocks")
        fn.finish()
        self._normalise_inline_rc(fn)
        fn.finish()
        self.module.functions.append(fn)

    # -- instructions ---------------------------------------------------

    def _parse_instruction(self, raw: str, lineno: int,
                           index: int) -> Instruction:
        body = strip_metadata(raw)
        inst = Instruction(raw=raw, line=lineno, index=index, body=body)
        rest = body
        m = re.match(r"^(%[A-Za-z0-9_.$-]+)\s*=\s*(.*)$", rest)
        if m:
            inst.result = m.group(1)
            rest = m.group(2)
        call_match = re.match(
            r"^(?:(?:musttail|notail|tail)\s+)?call\s+(.*)$", rest)
        if call_match:
            call = self._parse_call(call_match.group(1))
            if call is None:
                raise IRParseError(f"{self.path}:{lineno}: cannot parse call "
                                   f"{raw!r}")
            inst.opcode = "call"
            inst.call = call
            inst.result_type = call.ret_type
            return inst
        tokens = rest.split(None, 1)
        inst.opcode = tokens[0]
        rhs = tokens[1].strip() if len(tokens) > 1 else ""
        if inst.opcode in ("ret", "br", "switch", "unreachable", "indirectbr",
                           "invoke", "resume", "cleanupret", "catchret",
                           "catchswitch", "callbr"):
            inst.terminator = True
            inst.successor_labels = self._parse_successors(inst.opcode, rhs,
                                                           lineno)
            return inst
        inst.result_type = infer_def_type(inst.opcode, rhs, None)
        if inst.opcode == "phi" and inst.result_type == VALUE_PTR:
            inst.phi_incoming = self._parse_phi(rhs)
        return inst

    def _parse_call(self, text: str) -> Optional[Call]:
        paren = text.find("(")
        if paren < 0:
            return None
        head = text[:paren].strip()
        match = re.match(r"^(.*?)\s+(@[A-Za-z0-9_.$-]+|%[A-Za-z0-9_.$-]+)$",
                         head)
        if not match:
            return None
        ret_type = match.group(1).strip()
        callee = match.group(2)
        depth = 0
        i = paren
        while i < len(text):
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if depth != 0:
            return None
        args_text = text[paren + 1:i]
        return Call(callee=callee, direct=callee.startswith("@"),
                    ret_type=ret_type, args=parse_arg_values(args_text))

    def _parse_successors(self, opcode: str, rhs: str,
                          lineno: int) -> Tuple[str, ...]:
        if opcode in ("ret", "unreachable", "resume"):
            return ()
        if opcode == "br":
            simple = re.match(r"^label\s+%([A-Za-z0-9_.$-]+)$", rhs)
            if simple:
                return (simple.group(1),)
            constant = re.match(
                r"^i1\s+(true|false)\s*,\s*label\s+%([A-Za-z0-9_.$-]+)\s*,"
                r"\s*label\s+%([A-Za-z0-9_.$-]+)$", rhs)
            if constant:
                # A branch on a literal condition has exactly one feasible
                # successor; ignoring the dead edge avoids inventing paths.
                if constant.group(1) == "true":
                    return (constant.group(2),)
                return (constant.group(3),)
            cond = re.match(
                r"^i1\s+.+?,\s*label\s+%([A-Za-z0-9_.$-]+)\s*,\s*"
                r"label\s+%([A-Za-z0-9_.$-]+)$", rhs)
            if cond:
                return (cond.group(1), cond.group(2))
            raise IRParseError(f"{self.path}:{lineno}: cannot parse branch "
                               f"{rhs!r}")
        if opcode == "switch":
            match = re.match(
                r"^\S+\s+.+?,\s*label\s+%([A-Za-z0-9_.$-]+)\s*"
                r"\[\s*(.*?)\s*\]$", rhs)
            if not match:
                raise IRParseError(
                    f"{self.path}:{lineno}: cannot parse switch {rhs!r}")
            labels = [match.group(1)]
            labels.extend(re.findall(r"label\s+%([A-Za-z0-9_.$-]+)",
                                     match.group(2)))
            return tuple(labels)
        # Unsupported terminator: we let the caller mark the function as
        # unsupported rather than guess at the control flow.
        return ()

    def _parse_phi(self, rhs: str) -> Optional[List[Tuple[str, str]]]:
        # phi %Value* [ %a, %pred0 ], [ %b, %pred1 ]
        incoming: List[Tuple[str, str]] = []
        chunks = re.findall(
            r"\[\s*([^,\]]+?)\s*,\s*%([A-Za-z0-9_.$-]+)\s*\]", rhs)
        if not chunks:
            return None
        for value, label in chunks:
            op = parse_operand(value)
            if op.value is None:
                return None
            incoming.append((op.value, label))
        return incoming

    # -- inline RC fast-path normalisation ------------------------------

    def _inline_use_counts(self, fn: Function) -> Dict[str, int]:
        """Count operand uses of every locally-defined SSA register."""
        defined = set(fn.def_types)
        uses: Dict[str, int] = {}
        for bb in fn.blocks:
            for inst in bb.instrs:
                for match in re.finditer(r"%[A-Za-z0-9_.$-]+", inst.rhs):
                    name = match.group(0)
                    if name in defined:
                        uses[name] = uses.get(name, 0) + 1
        return uses

    @staticmethod
    def _inline_virtual(kind: str, value: str, source: Instruction,
                        successor: Optional[str] = None) -> Instruction:
        body = f"{kind} {value} (inline RC fast path)"
        return Instruction(
            raw=body, line=source.line, index=source.index, body=body,
            opcode=f"inline_{kind}", inline_rc_kind=kind,
            inline_rc_value=value,
            terminator=successor is not None,
            successor_labels=(successor,) if successor is not None else ())

    @staticmethod
    def _match_rc_field_gep(inst: Instruction) -> Optional[Tuple[str, str]]:
        if inst.opcode != "getelementptr" or inst.result is None:
            return None
        match = RE_RC_GEP_FIELD.match(inst.rhs)
        if not match:
            return None
        return match.group("value"), inst.result

    def _match_inline_retain(
            self, bb: BasicBlock, idx: int,
            uses: Dict[str, int]) -> Optional[Tuple[str, int]]:
        """Match the compiler's inline dup: GEP field 1, load, icmp, add,
        select, store.  Returns ``(value, instruction_count)``."""
        instrs = bb.instrs
        if idx + 6 > len(instrs):
            return None
        gep, load, cmp_, add, select, store = instrs[idx:idx + 6]
        field = self._match_rc_field_gep(gep)
        if field is None:
            return None
        value, rcp = field
        if load.opcode != "load" or load.result is None:
            return None
        match = re.match(r"^load i32, i32\* (%[A-Za-z0-9_.$-]+)$", load.rhs)
        if not match or match.group(1) != rcp:
            return None
        rc = load.result
        if cmp_.opcode != "icmp" or cmp_.result is None:
            return None
        match = re.match(r"^icmp sgt i32 (%[A-Za-z0-9_.$-]+), 0$", cmp_.rhs)
        if not match or match.group(1) != rc:
            return None
        pos = cmp_.result
        if add.opcode != "add" or add.result is None:
            return None
        match = re.match(r"^add i32 (%[A-Za-z0-9_.$-]+), 1$", add.rhs)
        if not match or match.group(1) != rc:
            return None
        inc = add.result
        if select.opcode != "select" or select.result is None:
            return None
        match = re.match(
            r"^select i1 (%[A-Za-z0-9_.$-]+), i32 (%[A-Za-z0-9_.$-]+), "
            r"i32 (%[A-Za-z0-9_.$-]+)$", select.rhs)
        if not match or tuple(match.groups()) != (pos, inc, rc):
            return None
        new = select.result
        if store.opcode != "store":
            return None
        match = re.match(
            r"^store i32 (%[A-Za-z0-9_.$-]+), i32\* (%[A-Za-z0-9_.$-]+)$",
            store.rhs)
        if not match or tuple(match.groups()) != (new, rcp):
            return None
        expected_uses = {rcp: 2, rc: 3, pos: 1, inc: 1, new: 1}
        for reg, count in expected_uses.items():
            if uses.get(reg, 0) != count:
                return None
        return value, 6

    def _match_inline_release(
            self, fn: Function, bb: BasicBlock, idx: int,
            uses: Dict[str, int]) -> Optional[Tuple[str, int, str, str]]:
        """Match the compiler's inline drop: the decrement/select/store
        sequence, the zero test and branch, and the ``rc_free`` block that
        calls ``lambda_release_zero``.  Returns
        ``(value, instruction_count, free_label, done_label)``."""
        instrs = bb.instrs
        if idx + 9 > len(instrs):
            return None
        (gep, load, cmp_, sub, select, store, last, drop,
         branch) = instrs[idx:idx + 9]
        field = self._match_rc_field_gep(gep)
        if field is None:
            return None
        value, rcp = field
        if load.opcode != "load" or load.result is None:
            return None
        match = re.match(r"^load i32, i32\* (%[A-Za-z0-9_.$-]+)$", load.rhs)
        if not match or match.group(1) != rcp:
            return None
        rc = load.result
        if cmp_.opcode != "icmp" or cmp_.result is None:
            return None
        match = re.match(r"^icmp sgt i32 (%[A-Za-z0-9_.$-]+), 0$", cmp_.rhs)
        if not match or match.group(1) != rc:
            return None
        pos = cmp_.result
        if sub.opcode != "sub" or sub.result is None:
            return None
        match = re.match(r"^sub i32 (%[A-Za-z0-9_.$-]+), 1$", sub.rhs)
        if not match or match.group(1) != rc:
            return None
        dec = sub.result
        if select.opcode != "select" or select.result is None:
            return None
        match = re.match(
            r"^select i1 (%[A-Za-z0-9_.$-]+), i32 (%[A-Za-z0-9_.$-]+), "
            r"i32 (%[A-Za-z0-9_.$-]+)$", select.rhs)
        if not match or tuple(match.groups()) != (pos, dec, rc):
            return None
        new = select.result
        if store.opcode != "store":
            return None
        match = re.match(
            r"^store i32 (%[A-Za-z0-9_.$-]+), i32\* (%[A-Za-z0-9_.$-]+)$",
            store.rhs)
        if not match or tuple(match.groups()) != (new, rcp):
            return None
        if last.opcode != "icmp" or last.result is None:
            return None
        match = re.match(r"^icmp eq i32 (%[A-Za-z0-9_.$-]+), 0$", last.rhs)
        if not match or match.group(1) != new:
            return None
        last_reg = last.result
        if drop.opcode != "and" or drop.result is None:
            return None
        match = re.match(
            r"^and i1 (%[A-Za-z0-9_.$-]+), (%[A-Za-z0-9_.$-]+)$", drop.rhs)
        if not match or tuple(match.groups()) != (pos, last_reg):
            return None
        drop_reg = drop.result
        if branch.opcode != "br" or not branch.terminator:
            return None
        if len(branch.successor_labels) != 2:
            return None
        match = re.match(
            r"^i1 (%[A-Za-z0-9_.$-]+), label %([A-Za-z0-9_.$-]+), "
            r"label %([A-Za-z0-9_.$-]+)$", branch.rhs.replace("br ", "", 1))
        if not match or tuple(match.groups()) != (
                drop_reg, branch.successor_labels[0],
                branch.successor_labels[1]):
            return None
        free_label, done_label = branch.successor_labels
        if free_label == done_label:
            return None
        free_block = fn.block_map.get(free_label)
        if free_block is None or done_label not in fn.block_map:
            return None
        fins = free_block.instrs
        if len(fins) != 2:
            return None
        release_zero, free_br = fins
        if (release_zero.call is None or not release_zero.call.direct
                or release_zero.call.callee != RELEASE_ZERO
                or len(release_zero.call.args) != 1):
            return None
        arg = release_zero.call.args[0]
        if arg.type != VALUE_PTR or arg.value != value:
            return None
        if not free_br.terminator or free_br.successor_labels != (done_label,):
            return None
        expected_uses = {rcp: 2, rc: 3, pos: 2, dec: 1, new: 2, last_reg: 1,
                         drop_reg: 1}
        for reg, count in expected_uses.items():
            if uses.get(reg, 0) != count:
                return None
        return value, 9, free_label, done_label

    def _normalise_inline_rc(self, fn: Function) -> None:
        """Rewrite compiler inline dup/drop fast-path patterns as explicit
        virtual retain/release instructions so the same verifier can check
        default (inline-RC) builds.  Unrecognised patterns are recorded in
        ``fn.inline_problems`` and make the ownership analysis skip the
        function (reported as unverified) so they can never false-fail."""
        uses = self._inline_use_counts(fn)
        absorbed: Set[str] = set()
        blocks: List[BasicBlock] = []
        retains = releases = 0
        for bb in fn.blocks:
            if bb.name in absorbed:
                continue
            new_instrs: List[Instruction] = []
            idx = 0
            while idx < len(bb.instrs):
                matched = self._match_inline_retain(bb, idx, uses)
                if matched is not None:
                    value, length = matched
                    new_instrs.append(self._inline_virtual(
                        "retain", value, bb.instrs[idx]))
                    retains += 1
                    idx += length
                    continue
                matched = self._match_inline_release(fn, bb, idx, uses)
                if matched is not None:
                    value, length, free_label, done_label = matched
                    new_instrs.append(self._inline_virtual(
                        "release", value, bb.instrs[idx],
                        successor=done_label))
                    releases += 1
                    absorbed.add(free_label)
                    idx += length
                    continue
                new_instrs.append(bb.instrs[idx])
                idx += 1
            bb.instrs = new_instrs
            blocks.append(bb)
        fn.blocks = blocks
        fn.inline_retains = retains
        fn.inline_releases = releases
        problems: List[str] = []
        for bb in fn.blocks:
            for inst in bb.instrs:
                if (inst.opcode == "getelementptr"
                        and RE_RC_GEP_FIELD.match(inst.rhs)):
                    problems.append(
                        f"unrecognised inline RC field access at "
                        f"{fn.name}:{inst.line}")
                elif (inst.call is not None and inst.call.direct
                        and inst.call.callee == RELEASE_ZERO):
                    problems.append(
                        f"unrecognised {RELEASE_ZERO} call at "
                        f"{fn.name}:{inst.line}")
            for succ in bb.successors:
                if succ in absorbed:
                    problems.append(
                        f"removed inline-RC block '{succ}' is still "
                        f"referenced from '{bb.name}'")
        fn.inline_problems = problems


# ---------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------


class RcVerifier:
    """Conservative checks over one parsed module."""

    def __init__(self, module: Module) -> None:
        self.module = module
        self.report = Report(path=module.path)
        self._violation_keys: Set[Tuple[str, str, str, int]] = set()
        self._unverified_keys: Set[Tuple[str, str, str, int, str]] = set()
        self._funcmap = module.function_map()
        self._function_expected: Dict[str, Set[int]] = {}

    # -- public ---------------------------------------------------------

    def run(self) -> Report:
        for fn in self.module.functions:
            self.report.functions += 1
            self.report.blocks += len(fn.blocks)
            self.report.inline_retains += fn.inline_retains
            self.report.inline_releases += fn.inline_releases
            if fn.inline_problems:
                self.report.unverified.append(Finding(
                    kind="inline-rc-unrecognised",
                    message=(
                        fn.inline_problems[0]
                        + " -- inline RC pattern outside the supported "
                          "fragment; ownership analysis skipped for this "
                          "function"),
                    function=fn.name))
            if not self._function_supported(fn):
                self.report.unverified.append(Finding(
                    kind="unsupported-function",
                    message=fn.unsupported_reason,
                    function=fn.name))
                continue
            for bb in fn.blocks:
                for inst in bb.instrs:
                    if not inst.call:
                        continue
                    if inst.call.direct and inst.call.callee in RC_CALLS:
                        if RC_CALLS[inst.call.callee] == "retain":
                            self.report.retains += 1
                        else:
                            self.report.releases += 1
                    elif not inst.call.direct:
                        self.report.indirect_calls += 1
            self._check_operands(fn)
            self._check_closure_guards(fn)
            if not fn.inline_problems:
                self._check_ownership(fn)
            self._check_arena_ownership(fn)
        self._check_null_closures()
        return self.report

    # -- setup / support -------------------------------------------------

    def _function_supported(self, fn: Function) -> bool:
        block_names = {bb.name for bb in fn.blocks}
        for bb in fn.blocks:
            term = bb.terminator
            if term is None:
                fn.supported = False
                fn.unsupported_reason = (
                    f"function {fn.name}: basic block '{bb.name}' has no "
                    "recognised terminator")
                return False
            if term.opcode in ("indirectbr", "invoke", "resume", "cleanupret",
                               "catchret", "catchswitch", "callbr"):
                fn.supported = False
                fn.unsupported_reason = (
                    f"function {fn.name}: unsupported terminator "
                    f"'{term.opcode}' in block '{bb.name}'")
                return False
            if term.opcode == "switch" and not term.successor_labels:
                fn.supported = False
                fn.unsupported_reason = (
                    f"function {fn.name}: unparsed switch in block '{bb.name}'")
                return False
            for succ in bb.successors:
                if succ not in block_names:
                    fn.supported = False
                    fn.unsupported_reason = (
                        f"function {fn.name}: branch to unknown block "
                        f"'{succ}' from '{bb.name}'")
                    return False
        return True

    # -- operand validation ---------------------------------------------

    def _check_operands(self, fn: Function) -> None:
        for bb in fn.blocks:
            for inst in bb.instrs:
                if inst.inline_rc_kind is not None:
                    self._check_inline_rc(fn, bb, inst)
                    continue
                if inst.call is None:
                    continue
                if inst.call.direct and inst.call.callee in RC_CALLS:
                    self._check_rc_call(fn, bb, inst)
                elif inst.call.direct and inst.call.callee == CHECK_FUNCTION:
                    self._check_check_function(fn, bb, inst)
                elif inst.call.direct and inst.call.callee in ARENA_RC_CALLS:
                    self._check_arena_rc_call(fn, bb, inst)

    def _check_inline_rc(self, fn: Function, bb: BasicBlock,
                         inst: Instruction) -> None:
        """Operand-shape check for a normalised inline dup/drop pattern."""
        value = inst.inline_rc_value or ""
        op = Operand(raw=value, type=VALUE_PTR,
                     value=value if value else None, constant=False)
        problem = self._operand_problem(fn, op)
        if problem is not None:
            self._add_violation(Finding(
                kind="operand-shape",
                message=f"inline lambda_{inst.inline_rc_kind}: {problem}",
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))

    def _add_violation(self, finding: Finding) -> None:
        key = (finding.kind, finding.function, finding.block, finding.line)
        if key in self._violation_keys:
            return
        self._violation_keys.add(key)
        self.report.violations.append(finding)

    def _add_unverified(self, finding: Finding) -> None:
        key = (finding.kind, finding.function, finding.block, finding.line,
               finding.message)
        if key in self._unverified_keys:
            return
        self._unverified_keys.add(key)
        self.report.unverified.append(finding)

    def _operand_problem(self, fn: Function, op: Operand) -> Optional[str]:
        """Return a description of why ``op`` is not a valid value operand."""
        if op.type != VALUE_PTR:
            return (f"operand is typed {op.type!r}, expected {VALUE_PTR!r}")
        if op.value is None:
            return f"operand {op.raw!r} is not an SSA value, parameter or global"
        if op.value.startswith("%"):
            if not fn.is_local(op.value):
                return (f"operand {op.value} is not defined in function "
                        f"{fn.name}")
            known = fn.def_types.get(op.value, fn.param_type(op.value))
            if known is not None and known != VALUE_PTR:
                return (f"operand {op.value} has type {known}, expected "
                        f"{VALUE_PTR}")
            return None
        if op.value.startswith("@"):
            if op.value in self.module.declarations:
                return (f"operand {op.value} is a function, not a "
                        f"{VALUE_PTR} value")
            storage = self.module.globals.get(op.value)
            if storage is None:
                return f"operand {op.value} is not a module global"
            if storage != VALUE_TYPE:
                return (f"operand {op.value} has storage type {storage}; "
                        f"its address is not a {VALUE_PTR}")
            return None
        return f"operand {op.raw!r} is not an SSA value, parameter or global"

    def _check_rc_call(self, fn: Function, bb: BasicBlock,
                       inst: Instruction) -> None:
        call = inst.call
        assert call is not None
        if len(call.args) != 1:
            self._add_violation(Finding(
                kind="operand-shape",
                message=(f"{call.callee} expects exactly one {VALUE_PTR} "
                         f"operand, got {len(call.args)}"),
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))
            return
        problem = self._operand_problem(fn, call.args[0])
        if problem is not None:
            self._add_violation(Finding(
                kind="operand-shape",
                message=f"{call.callee}: {problem}",
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))

    def _check_check_function(self, fn: Function, bb: BasicBlock,
                              inst: Instruction) -> None:
        call = inst.call
        assert call is not None
        if len(call.args) != 1:
            self._add_violation(Finding(
                kind="operand-shape",
                message=(f"{CHECK_FUNCTION} expects exactly one {VALUE_PTR} "
                         f"operand, got {len(call.args)}"),
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))
            return
        op = call.args[0]
        if op.is_null:
            self._add_violation(Finding(
                kind="null-closure",
                message=(f"explicit null passed to {CHECK_FUNCTION}: a "
                         "function value is expected"),
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))
            return
        problem = self._operand_problem(fn, op)
        if problem is not None:
            self._add_violation(Finding(
                kind="operand-shape",
                message=f"{CHECK_FUNCTION}: {problem}",
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))

    def _arena_ptr_problem(self, fn: Function, op: Operand) -> Optional[str]:
        if op.type != ARENA_PTR:
            return f"arena operand is typed {op.type!r}, expected {ARENA_PTR!r}"
        if op.is_null or op.value is None:
            return f"arena operand {op.raw!r} is null or not an SSA value/global"
        if op.value.startswith("%"):
            if not fn.is_local(op.value):
                return f"arena operand {op.value} is not defined in function {fn.name}"
            known = fn.def_types.get(op.value, fn.param_type(op.value))
            if known is not None and known != ARENA_PTR:
                return f"arena operand {op.value} has type {known}, expected {ARENA_PTR}"
            return None
        if op.value.startswith("@"):
            storage = self.module.globals.get(op.value)
            if storage is None:
                return f"arena operand {op.value} is not a module global"
            if storage != ARENA_TYPE:
                return (f"arena operand {op.value} has storage type {storage}; "
                        f"its address is not a {ARENA_PTR}")
            return None
        return f"arena operand {op.raw!r} is not an SSA value or global"

    def _arena_id_problem(self, fn: Function, op: Operand) -> Optional[str]:
        if op.type != "i64":
            return f"row id operand is typed {op.type!r}, expected 'i64'"
        raw = op.raw.strip()
        if raw in ("undef", "poison", "null"):
            return f"row id operand {op.raw!r} is invalid"
        if op.value is not None and op.value.startswith("%"):
            if not fn.is_local(op.value):
                return f"row id operand {op.value} is not defined in function {fn.name}"
            known = fn.def_types.get(op.value, fn.param_type(op.value))
            if known is not None and known != "i64":
                return f"row id operand {op.value} has type {known}, expected 'i64'"
            return None
        try:
            val = int(raw, 10)
        except ValueError:
            return f"row id operand {op.raw!r} is not an i64 SSA register or integer"
        if val < 0:
            return f"row id operand {val} is negative"
        return None

    def _arena_step_problem(self, fn: Function, op: Operand) -> Optional[str]:
        if op.type != "i8*":
            return f"drop step operand is typed {op.type!r}, expected 'i8*'"
        if op.is_null or op.raw.strip() in ("undef", "poison", "null"):
            return f"drop step operand {op.raw!r} is null or undefined"
        if op.value is not None and op.value.startswith("%"):
            if not fn.is_local(op.value):
                return f"drop step operand {op.value} is not defined in function {fn.name}"
            return None
        if op.raw.strip().startswith("bitcast"):
            return None
        if op.value is not None and op.value.startswith("@"):
            return None
        return f"drop step operand {op.raw!r} is not a valid callback pointer"

    def _check_arena_rc_call(self, fn: Function, bb: BasicBlock,
                             inst: Instruction) -> None:
        call = inst.call
        assert call is not None
        expected_arity = ARENA_RC_CALLS[call.callee]
        if len(call.args) != expected_arity:
            self._add_violation(Finding(
                kind="operand-shape",
                message=(f"{call.callee} expects {expected_arity} operands, "
                         f"got {len(call.args)}"),
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))
            return
        arena_err = self._arena_ptr_problem(fn, call.args[0])
        if arena_err is not None:
            self._add_violation(Finding(
                kind="operand-shape",
                message=f"{call.callee}: {arena_err}",
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))
            return
        if expected_arity == 3:
            step_err = self._arena_step_problem(fn, call.args[1])
            if step_err is not None:
                self._add_violation(Finding(
                    kind="operand-shape",
                    message=f"{call.callee}: {step_err}",
                    function=fn.name, block=bb.name, line=inst.line,
                    instruction=inst.raw))
                return
            id_op = call.args[2]
        else:
            id_op = call.args[1]
        id_err = self._arena_id_problem(fn, id_op)
        if id_err is not None:
            self._add_violation(Finding(
                kind="operand-shape",
                message=f"{call.callee}: {id_err}",
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))

    # -- closure guard verification -------------------------------------

    def _find_def(self, fn: Function,
                  name: str) -> Optional[Tuple[BasicBlock, Instruction]]:
        for bb in fn.blocks:
            for inst in bb.instrs:
                if inst.result == name:
                    return bb, inst
        return None

    def _closure_base(
            self, fn: Function,
            call_inst: Instruction) -> Optional[str]:
        """Resolve the ``%Value*`` closure whose code pointer a call uses."""
        call = call_inst.call
        if call is None or call.direct:
            return None
        current = call.callee
        seen: Set[str] = set()
        for _ in range(6):
            if current in seen:
                return None
            seen.add(current)
            found = self._find_def(fn, current)
            if found is None:
                return None
            _bb, inst = found
            if inst.opcode == "bitcast":
                match = re.match(
                    r"^bitcast\s+\S+\s+([%][A-Za-z0-9_.$-]+)\s+to\s", inst.rhs)
                if not match:
                    return None
                current = match.group(1)
                continue
            if inst.opcode == "load":
                match = re.match(
                    r"^load\s+[^,]+,\s*\S+\*\s+([%][A-Za-z0-9_.$-]+)", inst.rhs)
                if not match:
                    return None
                current = match.group(1)
                continue
            if inst.opcode == "getelementptr":
                match = re.match(
                    r"^getelementptr\s+(?:inbounds\s+)?%Value,\s*"
                    r"%Value\*\s+([%][A-Za-z0-9_.$-]+),\s*i32 0,\s*i32 3\s*$",
                    inst.rhs)
                if not match:
                    return None
                return match.group(1)
            return None
        return None

    def _check_closure_guards(self, fn: Function) -> None:
        checks: List[Tuple[BasicBlock, Instruction, str]] = []
        calls: List[Tuple[BasicBlock, Instruction, Optional[str]]] = []
        for bb in fn.blocks:
            for inst in bb.instrs:
                if inst.call is None:
                    continue
                if inst.call.direct and inst.call.callee == CHECK_FUNCTION:
                    if inst.call.args and inst.call.args[0].value:
                        checks.append((bb, inst, inst.call.args[0].value))
                    continue
                if not inst.call.direct:
                    calls.append((bb, inst, self._closure_base(fn, inst)))
        if not calls and not checks:
            return
        dominators = self._compute_dominators(fn)
        matched_calls: Set[int] = set()
        for check_bb, check_inst, value in checks:
            candidates: List[int] = []
            for i, (call_bb, call_inst, base) in enumerate(calls):
                if base != value:
                    continue
                if check_bb.name == call_bb.name:
                    if check_inst.index < call_inst.index:
                        candidates.append(i)
                elif check_bb.name in dominators.get(call_bb.name, set()):
                    candidates.append(i)
            # Prefer a call this guard has not already been paired with, so
            # several checks of the same closure map onto several calls.
            chosen = next((i for i in candidates if i not in matched_calls),
                          candidates[0] if candidates else None)
            if chosen is None:
                self._add_unverified(Finding(
                    kind="unguarded-check",
                    message=(f"{CHECK_FUNCTION}({value}) does not dominate a "
                             "recognised indirect closure call using that "
                             "closure; guard not verified"),
                    function=fn.name, block=check_bb.name,
                    line=check_inst.line, instruction=check_inst.raw))
            else:
                matched_calls.add(chosen)
        for i, (call_bb, call_inst, base) in enumerate(calls):
            if i in matched_calls:
                self.report.guarded_calls += 1
                continue
            if base is None:
                self._add_unverified(Finding(
                    kind="unrecognised-guard",
                    message=("indirect call uses a closure whose value cannot "
                             "be traced to a guarded closure object"),
                    function=fn.name, block=call_bb.name,
                    line=call_inst.line, instruction=call_inst.raw))
            else:
                self._add_unverified(Finding(
                    kind="unguarded-indirect-call",
                    message=(f"indirect call through {base} has no preceding "
                             f"dominating {CHECK_FUNCTION}({base})"),
                    function=fn.name, block=call_bb.name,
                    line=call_inst.line, instruction=call_inst.raw))

    def _compute_dominators(self, fn: Function) -> Dict[str, Set[str]]:
        names = [bb.name for bb in fn.blocks]
        preds: Dict[str, Set[str]] = {name: set() for name in names}
        for bb in fn.blocks:
            for succ in bb.successors:
                if succ in preds:
                    preds[succ].add(bb.name)
        entry = names[0]
        dom: Dict[str, Set[str]] = {name: set(names) for name in names}
        dom[entry] = {entry}
        changed = True
        while changed:
            changed = False
            for name in names:
                if name == entry:
                    continue
                prev = preds[name]
                if prev:
                    inter = set.intersection(*(dom[p] for p in prev))
                else:
                    inter = set()
                new = inter | {name}
                if new != dom[name]:
                    dom[name] = new
                    changed = True
        return dom

    # -- ownership analysis ---------------------------------------------

    def _initial_state(self, fn: Function) -> Dict[str, FrozenSet[int]]:
        state: Dict[str, FrozenSet[int]] = {}
        for param in fn.params:
            if param.type == VALUE_PTR and param.name:
                # Owned boxed parameters and captures enter with one
                # reference.  Borrowed parameters enter with zero: the
                # compiler may retain them to hand ownership to a consuming
                # callee, but it never releases the borrowed reference itself.
                state[param.name] = frozenset({0} if param.borrowed else {1})
        return state

    @staticmethod
    def _inc(count: int) -> int:
        return MAX_COUNT if count >= MAX_COUNT else count + 1

    @staticmethod
    def _dec(count: int) -> int:
        if count >= MAX_COUNT:
            return MAX_COUNT
        if count <= 0:
            return 0
        return count - 1

    def _check_ownership(self, fn: Function) -> None:
        entry = fn.blocks[0]
        in_states: Dict[str, Dict[str, FrozenSet[int]]] = {
            bb.name: {} for bb in fn.blocks}
        # ``out_states`` starts empty (not "all blocks have empty out state"):
        # a block's first transfer must propagate to its successors even when
        # it produced no tracked values.
        out_states: Dict[str, Dict[str, FrozenSet[int]]] = {}
        in_states[entry.name] = self._initial_state(fn)
        queue: List[str] = [entry.name]
        queued: Set[str] = {entry.name}
        iterations = 0
        max_iterations = 200 + 20 * len(fn.blocks)
        while queue:
            iterations += 1
            if iterations > max_iterations:
                self._add_unverified(Finding(
                    kind="analysis-budget",
                    message=(f"ownership analysis for {fn.name} did not "
                             "converge within the step budget; not verified"),
                    function=fn.name))
                return
            name = queue.pop(0)
            queued.discard(name)
            bb = fn.block_map[name]
            state = {ptr: set(counts)
                     for ptr, counts in in_states[name].items()}
            out = self._transfer(fn, bb, state, out_states, record=False)
            if out_states.get(name) != out:
                out_states[name] = out
                for succ in bb.successors:
                    if succ not in in_states:
                        continue
                    if self._merge_into(in_states[succ], out):
                        if succ not in queued:
                            queued.add(succ)
                            queue.append(succ)
        # Final recording pass over the converged states.
        for bb in fn.blocks:
            if bb.name not in out_states:
                continue
            state = {ptr: set(counts)
                     for ptr, counts in in_states[bb.name].items()}
            self._transfer(fn, bb, state, out_states, record=True)

    @staticmethod
    def _merge_into(dst: Dict[str, FrozenSet[int]],
                    src: Dict[str, FrozenSet[int]]) -> bool:
        changed = False
        for ptr, counts in src.items():
            old = dst.get(ptr)
            if old is None:
                dst[ptr] = counts
                changed = True
            else:
                new = old | counts
                if new != old:
                    dst[ptr] = new
                    changed = True
        return changed

    def _value_counts(
            self, value: str,
            out_states: Dict[str, Dict[str, FrozenSet[int]]],
            label: str) -> Optional[FrozenSet[int]]:
        if value.startswith("@"):
            # Immortal module values (nil / string constants): releasing them
            # is a no-op at runtime, so a single harmless claim is assumed.
            return frozenset({1})
        state = out_states.get(label, {})
        return state.get(value)

    def _transfer(
            self, fn: Function, bb: BasicBlock,
            state: Dict[str, Set[int]],
            out_states: Dict[str, Dict[str, FrozenSet[int]]],
            *, record: bool) -> Dict[str, FrozenSet[int]]:
        for inst in bb.instrs:
            if inst.inline_rc_kind is not None:
                ptr = inst.inline_rc_value
                if ptr is not None and ptr.startswith("%"):
                    if inst.inline_rc_kind == "retain":
                        current = state.get(ptr)
                        if current is None:
                            state[ptr] = {1}
                        else:
                            state[ptr] = {self._inc(c) for c in current}
                    else:
                        self._release(state, ptr, fn, bb, inst, record)
                continue
            if inst.phi_incoming is not None and inst.result is not None:
                tracked = True
                merged: Set[int] = set()
                for value, label in inst.phi_incoming:
                    counts = self._value_counts(value, out_states, label)
                    if counts is None:
                        tracked = False
                        break
                    merged |= counts
                if tracked:
                    state[inst.result] = merged
                else:
                    state.pop(inst.result, None)
                continue
            if inst.call is not None:
                call = inst.call
                if call.direct and call.callee in RC_CALLS and len(call.args) == 1:
                    op = call.args[0]
                    ptr = op.value
                    if ptr is not None and ptr.startswith("%"):
                        if call.callee == RETAIN:
                            current = state.get(ptr)
                            if current is None:
                                state[ptr] = {1}
                            else:
                                state[ptr] = {self._inc(c)
                                              for c in current}
                        else:
                            self._release(state, ptr, fn, bb, inst, record)
                if inst.result is not None and inst.result_type == VALUE_PTR:
                    if call.direct and call.callee in BORROWED_RETURN_CALLS:
                        state.pop(inst.result, None)
                    else:
                        state[inst.result] = {1}
                continue
            if inst.result is not None and inst.result_type == VALUE_PTR:
                state[inst.result] = {1}
                continue
            if inst.opcode == "ret":
                self._check_return(state, fn, bb, inst, record)
        return {ptr: frozenset(counts) for ptr, counts in state.items()}

    def _check_return(
            self, state: Dict[str, Set[int]], fn: Function, bb: BasicBlock,
            inst: Instruction, record: bool) -> None:
        """A returning function transfers ownership: a returned ``%Value*``
        must still have a tracked reference (returning a dropped value hands
        the caller a dangling pointer)."""
        ret_val = inst.rhs.split()
        if ret_val and ret_val[0] == "ret":
            ret_val = ret_val[1:]
        if len(ret_val) < 2 or ret_val[0] != VALUE_PTR:
            return
        value = ret_val[1]
        if not value.startswith("%"):
            return
        current = state.get(value)
        if current is None:
            return
        if 0 in current and record:
            self._add_violation(Finding(
                kind="return-after-drop",
                message=(f"returns {value} after its last tracked reference "
                         "was released (dangling return value)"),
                function=fn.name, block=bb.name, line=inst.line,
                instruction=inst.raw))

    def _release(
            self, state: Dict[str, Set[int]], ptr: str, fn: Function,
            bb: BasicBlock, inst: Instruction, record: bool) -> None:
        current = state.get(ptr)
        if current is None:
            if record and not any(
                    key[0] == "operand-shape" and key[1] == fn.name
                    and key[2] == bb.name and key[3] == inst.line
                    for key in self._violation_keys):
                self._add_unverified(Finding(
                    kind="untracked-release",
                    message=(f"release of {ptr} whose ownership claim is not "
                             "tracked by this verifier"),
                    function=fn.name, block=bb.name, line=inst.line,
                    instruction=inst.raw))
            return
        if 0 in current:
            if record:
                self._add_violation(Finding(
                    kind="double-drop",
                    message=(f"release of {ptr} when no tracked reference is "
                             "left (release after last reference / double "
                             "drop)"),
                    function=fn.name, block=bb.name, line=inst.line,
                    instruction=inst.raw))
        state[ptr] = {self._dec(c) for c in current}

    # -- conservative arena-RC ownership analysis ------------------------

    def _check_arena_ownership(self, fn: Function) -> None:
        if not fn.blocks:
            return
        has_arena_rc = any(
            inst.call is not None and inst.call.direct
            and (inst.call.callee in ARENA_RC_CALLS
                 or inst.call.callee in ARENA_ALLOC_CALLS)
            for bb in fn.blocks for inst in bb.instrs
        )
        if not has_arena_rc:
            return
        in_counts: Dict[str, Dict[str, FrozenSet[int]]] = {
            bb.name: {} for bb in fn.blocks
        }
        out_counts: Dict[str, Dict[str, FrozenSet[int]]] = {
            bb.name: {} for bb in fn.blocks
        }
        in_reclaimed: Dict[str, FrozenSet[str]] = {
            bb.name: frozenset() for bb in fn.blocks
        }
        out_reclaimed: Dict[str, FrozenSet[str]] = {
            bb.name: frozenset() for bb in fn.blocks
        }
        visited: Set[str] = set()
        worklist: List[str] = [fn.blocks[0].name]
        steps = 0
        max_steps = max(256, len(fn.blocks) * 24)
        while worklist and steps < max_steps:
            steps += 1
            bname = worklist.pop(0)
            bb = fn.block_map[bname]
            counts = {r: set(cs) for r, cs in in_counts[bname].items()}
            recl = set(in_reclaimed[bname])
            new_c, new_r = self._transfer_arena(
                fn, bb, counts, recl, out_counts, out_reclaimed, record=False)
            if (bname not in visited
                    or new_c != out_counts[bname]
                    or new_r != out_reclaimed[bname]):
                visited.add(bname)
                out_counts[bname] = new_c
                out_reclaimed[bname] = new_r
                for succ in bb.successors:
                    if succ not in fn.block_map:
                        continue
                    changed = self._merge_into(in_counts[succ], new_c)
                    merged_r = in_reclaimed[succ] | new_r
                    if merged_r != in_reclaimed[succ]:
                        in_reclaimed[succ] = merged_r
                        changed = True
                    if (changed or succ not in visited) and succ not in worklist:
                        worklist.append(succ)
        for bb in fn.blocks:
            if bb.name not in visited:
                continue
            counts = {r: set(cs) for r, cs in in_counts[bb.name].items()}
            recl = set(in_reclaimed[bb.name])
            self._transfer_arena(
                fn, bb, counts, recl, out_counts, out_reclaimed, record=True)

    def _transfer_arena(
            self, fn: Function, bb: BasicBlock,
            counts: Dict[str, Set[int]],
            reclaimed: Set[str],
            out_counts: Dict[str, Dict[str, FrozenSet[int]]],
            out_reclaimed: Dict[str, FrozenSet[str]],
            *, record: bool,
    ) -> Tuple[Dict[str, FrozenSet[int]], FrozenSet[str]]:
        for inst in bb.instrs:
            if inst.phi_incoming is not None and inst.result is not None:
                if inst.result_type == "i64":
                    reclaimed.discard(inst.result)
                    tracked = True
                    merged: Set[int] = set()
                    any_recl = False
                    for value, label in inst.phi_incoming:
                        if value in out_reclaimed.get(label, frozenset()):
                            any_recl = True
                        cs = out_counts.get(label, {}).get(value)
                        if cs is None:
                            tracked = False
                        else:
                            merged |= cs
                    if any_recl:
                        reclaimed.add(inst.result)
                    if tracked and merged:
                        counts[inst.result] = merged
                    else:
                        counts.pop(inst.result, None)
                continue
            if inst.call is not None and inst.call.direct:
                call = inst.call
                callee = call.callee
                if callee in ARENA_ALLOC_CALLS and inst.result is not None:
                    counts[inst.result] = {1}
                    reclaimed.discard(inst.result)
                    continue
                if callee in ARENA_RC_CALLS:
                    expected = ARENA_RC_CALLS[callee]
                    if len(call.args) == expected:
                        row = call.args[expected - 1].value
                        if row is not None and row.startswith("%"):
                            if callee == ARENA_RETAIN:
                                if row in reclaimed:
                                    if record:
                                        self._add_violation(Finding(
                                            kind="double-drop",
                                            message=(f"arena retain of {row} "
                                                     "after it was reclaimed"),
                                            function=fn.name, block=bb.name,
                                            line=inst.line,
                                            instruction=inst.raw))
                                elif row in counts:
                                    if 0 in counts[row] and record:
                                        self._add_violation(Finding(
                                            kind="double-drop",
                                            message=(f"arena retain of {row} "
                                                     "when no tracked reference "
                                                     "is left"),
                                            function=fn.name, block=bb.name,
                                            line=inst.line,
                                            instruction=inst.raw))
                                    counts[row] = {
                                        self._inc(c) for c in counts[row]
                                    }
                            elif callee in (ARENA_DROP, ARENA_DEC):
                                if row in reclaimed:
                                    if record:
                                        self._add_violation(Finding(
                                            kind="double-drop",
                                            message=(f"{callee} on {row} after "
                                                     "it was reclaimed"),
                                            function=fn.name, block=bb.name,
                                            line=inst.line,
                                            instruction=inst.raw))
                                elif row in counts:
                                    if 0 in counts[row] and record:
                                        self._add_violation(Finding(
                                            kind="double-drop",
                                            message=(f"{callee} on {row} when "
                                                     "no tracked arena "
                                                     "reference is left"),
                                            function=fn.name, block=bb.name,
                                            line=inst.line,
                                            instruction=inst.raw))
                                    counts[row] = {
                                        self._dec(c) for c in counts[row]
                                    }
                            elif callee == ARENA_RECLAIM:
                                if row in reclaimed and record:
                                    self._add_violation(Finding(
                                        kind="double-drop",
                                        message=(f"double reclaim of arena row "
                                                 f"{row}"),
                                        function=fn.name, block=bb.name,
                                        line=inst.line,
                                        instruction=inst.raw))
                                reclaimed.add(row)
                                if row in counts:
                                    counts[row] = {0}
                            elif callee == ARENA_MAKE_IMMORTAL:
                                if row in reclaimed and record:
                                    self._add_violation(Finding(
                                        kind="double-drop",
                                        message=(f"immortalizing arena row "
                                                 f"{row} after it was reclaimed"),
                                        function=fn.name, block=bb.name,
                                        line=inst.line,
                                        instruction=inst.raw))
                                counts.pop(row, None)
                    if inst.result is not None:
                        counts.pop(inst.result, None)
                        reclaimed.discard(inst.result)
                    continue
            if inst.result is not None:
                counts.pop(inst.result, None)
                reclaimed.discard(inst.result)
            if inst.opcode == "ret":
                ret_val = inst.rhs.split()
                if ret_val and ret_val[0] == "ret":
                    ret_val = ret_val[1:]
                if len(ret_val) >= 2 and ret_val[0] == "i64":
                    value = ret_val[1]
                    if value.startswith("%"):
                        if (value in reclaimed
                                or (value in counts and 0 in counts[value])):
                            if record:
                                self._add_violation(Finding(
                                    kind="return-after-drop",
                                    message=(f"returns arena row {value} after "
                                             "it was dropped or reclaimed"),
                                    function=fn.name, block=bb.name,
                                    line=inst.line, instruction=inst.raw))
        return (
            {r: frozenset(cs) for r, cs in counts.items()},
            frozenset(reclaimed),
        )

    # -- interprocedural null-closure check ------------------------------

    def _compute_function_expected_params(self) -> None:
        expected: Dict[str, Set[int]] = {
            name: set() for name in self._funcmap}
        for fn in self.module.functions:
            for bb in fn.blocks:
                for inst in bb.instrs:
                    if inst.call is None:
                        continue
                    call = inst.call
                    if call.direct and call.callee == CHECK_FUNCTION:
                        for arg in call.args:
                            if arg.value and arg.value.startswith("%"):
                                pidx = fn.param_index.get(arg.value)
                                if pidx is not None:
                                    expected[fn.name].add(pidx)
                    elif not call.direct:
                        base = self._closure_base(fn, inst)
                        if base is not None and base.startswith("%"):
                            idx = fn.param_index.get(base)
                            if idx is not None:
                                expected[fn.name].add(idx)
        # Propagate through direct calls: if callee parameter j is
        # function-expected and the caller forwards its parameter i there,
        # then the caller parameter i is function-expected too.
        changed = True
        rounds = 0
        while changed and rounds < 50:
            changed = False
            rounds += 1
            for fn in self.module.functions:
                for bb in fn.blocks:
                    for inst in bb.instrs:
                        if inst.call is None or not inst.call.direct:
                            continue
                        callee = self._funcmap.get(inst.call.callee)
                        if callee is None:
                            continue
                        for pos in expected.get(callee.name, set()):
                            if pos >= len(inst.call.args):
                                continue
                            arg = inst.call.args[pos].value
                            if arg is None or not arg.startswith("%"):
                                continue
                            pidx = fn.param_index.get(arg)
                            if pidx is not None and pidx not in expected[fn.name]:
                                expected[fn.name].add(pidx)
                                changed = True
        self._function_expected = expected

    def _check_null_closures(self) -> None:
        self._compute_function_expected_params()
        for fn in self.module.functions:
            for bb in fn.blocks:
                for inst in bb.instrs:
                    if inst.call is None:
                        continue
                    call = inst.call
                    positions: Set[int] = set()
                    if call.direct:
                        callee_fn = self._funcmap.get(call.callee)
                        if callee_fn is not None:
                            positions = set(
                                self._function_expected.get(callee_fn.name,
                                                            set()))
                        positions |= HO_RUNTIME_ARG_POSITIONS.get(
                            call.callee, set())
                    for idx in sorted(positions):
                        if idx >= len(call.args):
                            continue
                        if not call.args[idx].is_null:
                            continue
                        callee_name = call.callee
                        if call.direct:
                            callee_fn = self._funcmap.get(call.callee)
                            if (callee_fn is not None
                                    and idx < len(callee_fn.params)):
                                where = f"parameter {idx} of {callee_name}"
                            else:
                                where = f"argument {idx} of {callee_name}"
                        else:
                            where = f"argument {idx} of an indirect call"
                        self._add_violation(Finding(
                            kind="null-closure",
                            message=(f"explicit null passed where a function "
                                     f"is expected ({where})"),
                            function=fn.name, block=bb.name, line=inst.line,
                            instruction=inst.raw))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def verify_file(path: str | Path) -> Report:
    """Parse and verify one ``.ll`` file, returning its :class:`Report`."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise IRParseError(f"cannot read {path}: {exc}") from exc
    module = IRParser(text, str(path)).parse()
    return RcVerifier(module).run()


def _print_report(report: Report, *, show_unverified: int = 20) -> None:
    print(f"rc_verifier: {report.path}")
    print(f"  functions: {report.functions}  blocks: {report.blocks}")
    print(f"  rc ops: explicit retain: {report.retains} "
          f"release: {report.releases}; inline retain: "
          f"{report.inline_retains} release: {report.inline_releases}")
    if report.indirect_calls:
        print(f"  indirect closure calls: {report.indirect_calls}  "
              f"guarded: {report.guarded_calls}")
    for violation in report.violations:
        where = violation.function
        if violation.block:
            where += f" block {violation.block}"
        print(f"  VIOLATION [{violation.kind}] {where}:{violation.line}: "
              f"{violation.message}")
        if violation.instruction:
            print(f"    {violation.instruction}")
    shown = 0
    for item in report.unverified:
        if shown >= show_unverified:
            remaining = len(report.unverified) - show_unverified
            if remaining > 0:
                print(f"  ... {remaining} more unverified item(s)")
            break
        where = item.function or "module"
        if item.block:
            where += f" block {item.block}"
        print(f"  unverified [{item.kind}] {where}:{item.line}: {item.message}")
        shown += 1
    if report.status == "verified":
        print("  RESULT: VERIFIED (all checks passed)")
    elif report.status == "violation":
        print(f"  RESULT: VIOLATION ({len(report.violations)} proven "
              "reference-count violation(s))")
    else:
        print(f"  RESULT: CLEAN-WITH-UNVERIFIED (no proven violation; "
              f"{len(report.unverified)} construct(s) outside the supported "
              "fragment)")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=("Conservatively verify reference counting in a Lambda "
                     "explicit-RC LLVM IR file (build with "
                     "LAMBDA_EXPLICIT_RC=1 --keep-ir)."))
    parser.add_argument("ir_file", help="generated .ll file to verify")
    parser.add_argument("--json", action="store_true",
                        help="print a machine-readable JSON report")
    parser.add_argument("--strict", action="store_true",
                        help=("exit with status 3 when no violation is proven "
                              "but unverified constructs remain"))
    parser.add_argument("--max-unverified", type=int, default=20,
                        metavar="N",
                        help="number of unverified items to print (default 20)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_file(args.ir_file)
    except IRParseError as exc:
        print(f"rc_verifier: error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        _print_report(report, show_unverified=args.max_unverified)
    if report.violations:
        return 1
    if args.strict and report.unverified:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
