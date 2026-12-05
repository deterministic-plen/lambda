# Lambda documentation index

Lambda's language and runtime reference has one home: [`README.md`](README.md).
This page used to duplicate that material as a separate "minimal documentation"
tour; it is now a short index so the two cannot drift apart.

## Start here

- [`README.md`](README.md) — full guide: syntax, type system, ADTs and `match`,
  recursion/TCO, arrays, strings, borrows/worlds, IO, GUI, includes, tests,
  limitations, and repository layout.
- [`docs/STATUS.md`](docs/STATUS.md) — canonical status entry point.  The
  current snapshot is [`docs/MISSION-STATUS.md`](docs/MISSION-STATUS.md);
  remaining limits are in [`docs/P2-DEFERRED.md`](docs/P2-DEFERRED.md).
- [`Pi/README.md`](Pi/README.md) — Pi coordinator language/runtime guide, with
  [`pispec.md`](pispec.md) as the normative Pi specification.

## Topic index

| topic | canonical document |
| --- | --- |
| Project status and verification evidence | [`docs/STATUS.md`](docs/STATUS.md), [`docs/MISSION-STATUS.md`](docs/MISSION-STATUS.md) |
| Deferred work and hard limits | [`docs/P2-DEFERRED.md`](docs/P2-DEFERRED.md) |
| Data model: arrays, products, sums, purity | [`docs/data-model.md`](docs/data-model.md) |
| Recursive ADTs and type algebra | [`docs/type-algebra-status.md`](docs/type-algebra-status.md), [`docs/type-algebra.md`](docs/type-algebra.md) |
| Strings, Unicode and indexing | [`docs/strings.md`](docs/strings.md) |
| Ownership, borrows and linear arrays | [`docs/linearity.md`](docs/linearity.md) |
| Reference counting and verifiers | [`docs/rc.md`](docs/rc.md) |
| Arena reclamation and PR-17 | [`docs/arena-performance.md`](docs/arena-performance.md) |
| Safety and security posture | [`docs/safety.md`](docs/safety.md), [`SECURITY.md`](SECURITY.md) |
| IO state machine | [`docs/io.md`](docs/io.md) |
| `read-result` API | [`docs/read-result.md`](docs/read-result.md) |
| GUI and headless rendering | [`docs/gui.md`](docs/gui.md) |
| Parallelism and `pmap` | [`docs/parallelism.md`](docs/parallelism.md) |
| Closures and defunctionalization | [`docs/defunctionalization.md`](docs/defunctionalization.md) |
| Proof assistant | [`docs/proofs.md`](docs/proofs.md) |
| Self-hosting plan | [`docs/self-hosting-plan.md`](docs/self-hosting-plan.md), [`docs/bootstrap.md`](docs/bootstrap.md) |
| Roadmap history (pre-mission checklists) | [`docs/roadmap.md`](docs/roadmap.md), [`docs/roadmap-checklist.md`](docs/roadmap-checklist.md) |
| Benchmarks | [`bench/results.md`](bench/results.md) |
| Editor support | [`editors/README.md`](editors/README.md) |
| Pi wire protocol / AOT / worker guide | [`Pi/docs/protocol.md`](Pi/docs/protocol.md), [`Pi/docs/aot.md`](Pi/docs/aot.md), [`Pi/docs/worker.md`](Pi/docs/worker.md), [`Pi/docs/embedded.md`](Pi/docs/embedded.md) |
| Historical review and audit logs (not current status) | [`docs/archive/README.md`](docs/archive/README.md) |

## Quick commands

```sh
python lambda.py hello.lambda -o hello   # compile and link a program
./hello
python run_tests.py                      # full compile/run/leak suite (needs PyYAML)
python run_tests.py --list               # current case count (never hard-code it)
python tools/check_md_links.py           # zero broken internal Markdown links
```

Types, the `--strict` removal, `--allow-dynamic`/`--dynamic`, and the exact
semantics are documented in the README sections linked above; keep this index
pointing at the canonical pages rather than restating their contents.
