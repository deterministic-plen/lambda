# Archived audits and review logs

This directory keeps the historical review and fix-tracker documents for
traceability.  **Nothing here is current status.**  The authoritative current
status is [`../MISSION-STATUS.md`](../MISSION-STATUS.md) (entry point:
[`../STATUS.md`](../STATUS.md)); remaining known limits and their written
reasons are in [`../P2-DEFERRED.md`](../P2-DEFERRED.md).

Why these files are kept: they record what the outside review found, what was
fixed and when, and the evidence/ownership model used during the fix cycle.
Deleting them would lose that history, but keeping them next to the live docs
made the repository look self-contradictory (superseded status tables were
being read as current).  Archiving resolves that without dropping the record.

| file | what it is | date / baseline |
| --- | --- | --- |
| [PR.md](PR.md) | Original outside-in review: severity index, verified repros, coverage limits | review of commit `4a89a95`, 2026-11 |
| [PR-COMPLIANCE.md](PR-COMPLIANCE.md) | Per-finding fix tracker: status, owner, evidence for every PR.md item | fix cycle after the review |
| [SECURITY_REVIEW.md](SECURITY_REVIEW.md) | Pi/Lambda security and memory-safety review | 2026-11-14, before the PR fix cycle |

Corrections made when moving the files (content retained, not rewritten):

- `PR-COMPLIANCE.md` had two sections both numbered `## 9`; they are now
  `## 9` and `## 10`, and the following section is `## 11`.
- Its F2/F6 rows were updated in place (marked `[later note]`) because later
  rounds fixed them: F6 by PR-10 (recursive `data` printing) and F2 by the
  conservative PR-17 arena refcount/free-list subset.  The rows still record
  the originally missing work and the remaining PR-17 limits.
- The stale claim that `Pi/README.md` had out-of-repo links was updated: the
  links are now `../README.md`, `../pispec.md`, `../editors/vscode`, and
  `python tools/check_md_links.py` reports zero broken links.
- Relative links were adjusted for the new location.
- The old paths (`PR.md`, `SECURITY_REVIEW.md`, `docs/PR-COMPLIANCE.md`) are
  kept as short "moved to the archive" stubs so existing links in the
  repository (for example `SECURITY.md` and `TASKS.md`) keep resolving.
- P2 halting status (PR-7/8/9) and PR-17 advanced after this tracker was
  written; see [`../MISSION-STATUS.md`](../MISSION-STATUS.md) for the current
  landed/remaining split instead of the historical tables here.
