# SDD ledger — plan: docs/superpowers/plans/2026-12-01-invoice-management.md

## Preflight scan

| Scope | Files/interfaces | Finding | Ruling |
|---|---|---|---|
| Task 1→2 | repository/config consumed by ingest/watcher | Compatible: Task 2 consumes AppConfig and repository interfaces from Task 1. | Proceed. |
| Task 1→3 | repository/status consumed by batches | Compatible: Task 3 depends on status constraints and batch tables from Task 1. | Proceed. |
| Task 2→3 | validated paths consumed by PDF layout/batches | Compatible: Task 2 supplies safe paths; Task 3 reads only those paths. | Proceed. |
| Task 3→4 | batch services consumed by API | Compatible: Task 4 exposes Task 3 services. | Proceed. |
| Task 4→5 | API/static mounting consumed by UI | Compatible: Task 5 consumes same-origin API and static mount. | Proceed. |
| Task 5→6 | app factory consumed by launcher/skill | Compatible: Task 6 wraps the completed app. | Proceed. |
| Task 1 self-check | tests vs files/interfaces | Paired. | Proceed. |
| Task 2 self-check | tests vs files/interfaces | Paired. | Proceed. |
| Task 3 self-check | tests vs files/interfaces | Paired. | Proceed. |
| Task 4 self-check | tests vs files/interfaces | Paired. | Proceed. |
| Task 5 self-check | tests vs files/interfaces | Paired. | Proceed. |
| Task 6 self-check | tests vs files/interfaces | Paired. | Proceed. |

Ruling: implement the application from scratch because the repository had no source or tests. Cost if wrong: initial structure may need adaptation if hidden conventions appear.
Ruling: use `.superpowers/sdd/2026-12-01-invoice-management/` as the canonical execution workspace emitted by the skill script; an earlier scratch ledger at `.superpowers/sdd/invoice-management/` was a setup mistake and is not authoritative. Cost if wrong: progress would be split; all further entries use the canonical path.
Ruling: plan headings were changed from numbered titles to `Task N:` so the mandatory task-brief extractor can identify sections. Cost if wrong: only document section labels need reverting.

## Task 1 review

Base 696c1f6, implementation d84e00e. Reviewer verdict: Spec Compliance FAIL; Task quality Needs fixes. Important findings: (1) initialize_root did not require a preview-confirmation token, allowing an empty/unseen preview to create data; (2) root/junction and linked ledger redirection could escape selected root; (3) version-1 schema validation checked names/quick_check but not exact constraints or foreign-key integrity. Fix loop round 1 pending.
Task 1: fix round 1/5 (3 addressed, 0 open; preview-bound setup, path redirection rejection, full schema validation; commits d84e00e..b242a6e).
Task 1: Minor (deferred): root/database pathname checks do not hold OS handles against concurrent replacement by another local process; local TOCTOU risk remains (report notes this), triage in final review.
Task 1: complete (commits 696c1f6..b242a6e, review clean).
Task 2: implementation commit 42d8d6d; Windows focused 14/14 and full 41/41, review pending. Initial changes predated retry implementer and were preserved; implementer reported initial failing tests (5 failed/6 passed/1 skipped), expanded RED (5 failed/8 passed), then green.Task 2: Minor (deferred): upload validation uses bounded chunks but buffers the accepted file up to 20 MiB before publication; bounded memory usage, not fully streaming. Reviewer classified Minor; final review triage.
Task 2: complete (commits b242a6e..42d8d6d, review clean).
Task 3: complete (commits 42d8d6d..84540cf, tests: python -m pytest tests/test_layout.py -q → 17 passed; python -m pytest -q → 58 passed). Report: .superpowers/sdd/2026-12-01-invoice-management/task-3-report.md. Task 5 must expose caller-confirmed rotation for image-only PDFs with unknown orientation.
Task 3 review fix: complete (commit 84540cf..dac873a; focused 19/19; full 60/60). Reproduced and fixed glyph-vector sign handling; mixed vertical signs now require explicit page_rotations. See the rotation-review section in task-3-report.md.Task 3: fix round 1/5 (1 Critical addressed by implementation, independent re-review pending; dual sign glyph directions now use sign-specific CW mappings; conflicting signs require explicit choice; commits 84540cf..dac873a).
Task 3: fix round 1/5 (1 Critical addressed, 0 open; re-review confirms sign-specific mappings and mixed-sign vertical-dominant rejection; commits 84540cf..dac873a).
Task 3: Minor (deferred): mixed vertical directions are rejected when vertical text dominates; when horizontal text dominates the conservative 0° default leaves the page as-is. Sample has 214 vertical lines/3 horizontal and is normalized; final reviewer should triage unusual mixed layouts.
Task 3: complete (commits 42d8d6d..dac873a, review clean).Task 3: fix round 1/5 (1 Critical addressed, 0 open; fresh review confirms both direction signs, mixed vertical-dominant text requires caller choice; commits 84540cf..dac873a).
Task 3: complete (commits 42d8d6d..dac873a, scoped re-review clean).
Task 4: implementation commit d8ef450; focused 6/6, full 66/66, review pending. Design uses committed generating state, no-overwrite hard-link output, reconciliation, separate idempotent confirm.
Task 4 review: Spec Compliance FAIL. High: recovery trusts any readable PDF at reserved path; same-ID retry reconciliation can fail live rendering batch and delete committed members; different requests can concurrently reserve same invoice; Medium: amount snapshot not frozen/revalidated during generation. Fix round 1 pending.
Task 4: fix round 1/5 implementation claims all 4 defects fixed with RED evidence; commit d8ef450..9d22b4a; focused 10/10, full 70/70. Independent re-review pending.
Task 4: fix round 1/5 addressed four original findings; scoped re-review found new Medium: reconcile parsed page count from one file open then verified digest on a later open, permitting TOCTOU mismatch. Fix round 2 pending: derive hash and page count from the same bytes.
Task 4: fix round 2/5 implementation report includes RED race test, focused 11/11 and full 71/71; commit 9d22b4a..423739f. Re-review pending.
Task 4: fix round 2/5 closed prior recovery byte-snapshot finding but scoped re-review found new breakage: normal generation passes the temporary PDF digest to _complete and checks only output exists, so replacing published output before ledger transition can still commit wrong PDF. Fix round 3 pending: hash/read the published artifact and validate digest+page count from the same published bytes before commit.
Task 4: fix round 3/5 addresses normal generation output replacement. Added second RED test for replacement between snapshot verification and `_complete`; `_complete` now rechecks published identity in transaction. Focused 13/13, full 73/73; re-review pending; commit 423739f..0057a07.
Task 4: fix round 3/5 remains open. Reviewer reports: temp PDF validated then reopened to hash, allowing substitution before digest commit; published path can be replaced after final digest closes and before ledger commit; reconcile interprets _complete() == False for already-generated/confirmed state as failed. Fix round 4 pending; use fresh implementer.
Task 4: fix round 4/5: three RED regressions reproduced temp substitution between validation/hash, final-path replacement after digest and before commit, and reconcile terminal-row race. Fixed with single immutable render-byte snapshot published via fsynced staging copy, per-batch in-process completion/confirmation lock plus transaction/post-commit identity validation and compensation, and terminal-state reread after reconcile completion false. Focused tests: python -m pytest tests/test_batches.py -q → 16 passed; full: python -m pytest -q → 76 passed (13 third-party langsmith deprecation warnings); git diff --check clean. Scope limitation: process lock does not protect against arbitrary same-user external rewrites after final verification; any observed mismatch prevents success. Report: task-4-report.md. Commit pending.
