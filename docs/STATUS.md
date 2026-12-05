# Project status (canonical entry point)

This page is the single place to start for the project's current status.  It is
deliberately a short hub: the authoritative snapshot and verification evidence
live in [`MISSION-STATUS.md`](MISSION-STATUS.md), and the written reasons for
every known remaining limit live in [`P2-DEFERRED.md`](P2-DEFERRED.md).
Do not add a second status table here; update or link the canonical documents
instead.

## Where the status lives

| question | canonical document |
| --- | --- |
| What works today, and what was verified on this tree? | [`MISSION-STATUS.md`](MISSION-STATUS.md) |
| What remains, and why is it deferred? | [`P2-DEFERRED.md`](P2-DEFERRED.md) |
| What are the documented deviations and limits? | [`MISSION-STATUS.md`](MISSION-STATUS.md#known-deviations--limits), [`P2-DEFERRED.md`](P2-DEFERRED.md) |
| What did the historical reviews find, and how was it tracked? | [`archive/README.md`](archive/README.md) |
| How do I build/run/test the project? | [`../README.md`](../README.md), [`../documentation.md`](../documentation.md) |

## One-paragraph snapshot

Strict-by-default Hindley–Milner typing is the only default mode (`--strict` was
removed; `--allow-dynamic` is the explicit boxed fallback).  The P0/P1 gates are
met, and the PR-1..PR-16 fix cycle landed, with a small set of documented
ratified design (PR-11 lazy codepoint index; width-class storage rejected)
storage; PR-14 keeps the closure ABI instead of a tagged dispatcher; PR-15/16
cover typed linear arrays and boxed-RC verification rather than a full
ownership type system).  Of the P2 programme, PR-4 (linear pruner), PR-7
(restricted function summaries), PR-8 (structural size-change graphs), PR-9
(preconditions and replay witnesses), PR-10 (recursive `data` printing),
PR-12 (`read-result`) and PR-17 (conservative arena refcount/free-list
reclamation) are landed in restricted domains; the missing generalisations are
listed in [`P2-DEFERRED.md`](P2-DEFERRED.md).  No false halting proofs are
claimed, and unreclaimed arena cases leak safely rather than corrupt memory.

## Status hygiene rules

- `MISSION-STATUS.md` is the only current snapshot; dated review/audit logs are
  archived under [`archive/`](archive/).
- Test/suite counts are generated (`python run_tests.py --list`) rather than
  copied between documents; prefer commands over hard-coded numbers.
- When a deferred item is closed, update `MISSION-STATUS.md` and
  `P2-DEFERRED.md` together, and leave the archived reviews untouched.
- `python tools/check_md_links.py` must report zero broken internal links; CI
  runs the same check (`.github/workflows/ci.yml`).
