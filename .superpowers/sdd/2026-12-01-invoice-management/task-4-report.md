# Task 4 — batches and reimbursement confirmation

## Scope and schema decision

Implemented `src/invoice_manager/batches.py`, `tests/test_batches.py`, and the `InvoiceRepository.confirm_metadata` reservation guard required to freeze metadata during generation. No migration/schema edit is necessary: the existing schema version 1 already contains all batch columns needed, `batches.state` is a text state field, batch membership, and event links. This is explicitly a no-schema-change strategy; existing version-1 databases remain readable and are not silently migrated or rebuilt. Existing schema-version validation remains strict.

## Behavior

- `BatchService.generate(invoice_ids, page_choices, request_id, page_rotations=None)` de-duplicates invoice IDs in first-seen order; accepts only reimbursable records with complete confirmed metadata and integer-cent amount.
- Commits a `generating` batch and ordered member rows before rendering. Renders to a temporary PDF in the batch directory, opens and validates it, publishes it atomically using a no-overwrite hard link, then commits page count, timestamps, events, member state, and invoice transition to pending reimbursement together.
- Output failures mark their batch explicitly `failed`, remove provisional member rows, and keep source invoice state reimbursable. If a valid output was published but the final ledger transaction did not commit, the row remains `generating` so reconciliation can complete it.
- `reconcile()` validates output PDFs for generating rows, completes valid published output, fails generating rows without a valid output while retaining invoice eligibility, and reports untracked batch-named PDFs without deleting them. It is callable by startup orchestration.
- `confirm(batch_id)` is a separate transaction, changes invoices to reimbursed only after explicit confirmation, stores the timestamp and invoice/batch events, and returns the original timestamp on repeats. Request retries return the existing generating, generated, or confirmed batch without starting duplicate work. Reimbursed invoices cannot be added again.
- Batch request IDs are validated before use in filenames. Output names are unique per request and collision publication uses a randomized suffix rather than overwriting an existing file.

## TDD and verification

- RED: `python -m pytest tests/test_batches.py -q` failed during collection because `invoice_manager.batches` did not yet exist.
- GREEN: focused tests passed: 6 passed. One initial recovery test exposed reading PDF page count after closing the document; corrected to capture it while open, then reran focused tests successfully.
- Full suite: `python -m pytest -q` — 66 passed, 13 third-party deprecation warnings from installed langsmith code.
- `git diff --check` — clean.

## Self-review / concerns

No schema migration was introduced. The requested root-path concurrent-operation caveat remains deliberately unbroadened. Reconciliation reports orphan PDFs but does not delete them, preserving potentially user-valued output for manual inspection. Startup integration is left to the application layer via the public `reconcile()` method (consistent with the next task's app wiring). No printing is performed.

## Reviewer-fix round

Four reported defects were reproduced before implementation: the four added regressions produced `4 failed, 6 passed` against the prior implementation.

1. **Recovery artifact identity:** after the temporary PDF is rendered and validated, stream-compute SHA-256 and commit only the digest in an `events.details` row keyed by batch and `batch_artifact_prepared` before atomic publication. Completion and reconciliation now require the published PDF's digest to match this persisted identity. The event contains no invoice or page text; no schema migration is needed. A readable but different PDF is marked failed and does not change invoice state.
2. **Same-request retry:** request retries now return the existing `generating` row without calling global reconciliation. The reservation transaction also handles duplicate request IDs that race past the initial lookup. Startup reconciliation remains responsible for abandoned rows. Failed cleanup uses a generating→failed compare-and-set and deletes member rows only when that transition changes exactly one row.
3. **Exclusive invoice membership:** under `BEGIN IMMEDIATE`, reservation checks for membership in any generating batch before writing the new membership. A conflicting request is rejected before rendering and cannot publish a second PDF.
4. **Metadata freeze:** reservation rechecks the complete reviewed metadata snapshot (all metadata columns) against the invoice values fetched before rendering. `InvoiceRepository.confirm_metadata` uses an immediate transaction and refuses edits while the invoice belongs to a generating batch, preserving the amount snapshot until generation completes or fails.

### Fix-round verification

- RED: `python -m pytest tests/test_batches.py -q` — all four new regressions failed for the intended reasons (identity acceptance, same-request retry causing failure, overlapping request reaching render, metadata edit accepted).
- GREEN focused: `python -m pytest tests/test_batches.py -q` — 10 passed.
- Full suite: `python -m pytest -q` — 70 passed; 13 third-party langsmith deprecation warnings.
- Scope: changes limited to batch service, batch tests, and the repository metadata guard required by finding 4; no schema migration, printing, or unrelated behavior added.

## Reviewer-fix round 2 — consistent recovery snapshot

The new regression builds a generating batch whose committed identity is a one-page PDF, then simulates a replacement during the first PDF open with a readable two-page decoy while the path still contains the originally committed bytes. Before the fix, reconciliation persisted state `generated` with `page_count=2` despite the committed artifact being one page (observed RED: expected 1, got 2).

Recovery now reads the target PDF bytes once, hashes that byte string, and opens that same in-memory byte buffer with PyMuPDF to derive page count. It passes the matching digest and page count into the ledger completion transaction, which checks the digest against the previously committed artifact event without reopening the output file. The normal generation path continues to render and validate as before and passes its digest into the same completion gate.

### Round-2 verification

- RED: `python -m pytest tests/test_batches.py::test_reconcile_page_count_and_digest_come_from_same_file_bytes -q` — failed as intended: persisted page count was 2 instead of 1.
- GREEN focused: `python -m pytest tests/test_batches.py -q` — 11 passed.
- Full suite: `python -m pytest -q` — 71 passed; 13 third-party langsmith deprecation warnings.
- No schema changes, printing, or unrelated files were changed.

## Reviewer-fix round 3 — validate the published generation artifact

The new regression intercepts final-path publication, replaces the newly published output with a different valid two-page PDF, and resumes generation before ledger completion. Before this fix, the temporary artifact digest was passed to completion and completion checked only that an output file existed. The regression failed as intended because generation did not raise (the unverified replacement could be marked successful).

Normal generation now reads the published destination once, computes its SHA-256, compares that digest with the committed `batch_artifact_prepared` identity, and opens the same in-memory byte snapshot with PyMuPDF to derive the final page count. A mismatch compare-and-sets the batch to `failed` and releases provisional member rows; invoice states stay reimbursable. Recovery already uses this same one-snapshot digest/page-count pattern. Both paths pass the verified digest and matching page count into `_complete`, which checks the committed expected digest inside its transaction before changing invoice states.

### Round-3 verification

- RED: `python -m pytest tests/test_batches.py::test_generation_rejects_replaced_published_pdf_before_ledger_commit -q` — failed as intended: expected a validation error, but generation accepted the replaced output.
- GREEN focused: `python -m pytest tests/test_batches.py -q` — 12 passed.
- Full suite: `python -m pytest -q` — 72 passed; 13 third-party langsmith deprecation warnings.
- No schema migration or automatic printing was added.

### Round-3 completion-window follow-up

A second RED regression replaces the published destination after generation has read and checked its first byte snapshot but immediately before `_complete`. This reproduced the remaining narrow window: before the follow-up, completion accepted the file because the committed digest argument matched the event and the path still existed. `_complete` now hashes the currently published path inside the `BEGIN IMMEDIATE` transaction and requires both that digest and the caller's digest to match the committed artifact identity before any invoice or batch-item transition. The page count still comes from the exact byte snapshot whose digest is passed to completion; the in-transaction read is identity-only, not a separate page-count source. A mismatch fails the batch by compare-and-set and removes provisional memberships only if the state transition succeeds.

- RED: `python -m pytest tests/test_batches.py::test_generation_rechecks_published_identity_inside_completion -q` — failed as intended because no `ValueError` was raised.
- GREEN focused: `python -m pytest tests/test_batches.py -q` — 13 passed.
- Full suite: `python -m pytest -q` — 73 passed; 13 third-party langsmith deprecation warnings.

## Reviewer-fix round 4 — immutable generation snapshot and completion race handling

Three regressions were added before implementation and confirmed RED: `python -m pytest tests/test_batches.py::test_generation_uses_one_temp_snapshot_for_validation_and_hash tests/test_batches.py::test_generation_compensates_when_final_path_changes_after_digest_read tests/test_batches.py::test_reconcile_rechecks_row_after_concurrent_terminal_completion -q` — 3 failed for the reported reasons.

- Generation now reads the renderer output bytes once, computes SHA-256 and derives page count from that same in-memory snapshot, then writes and fsyncs a separate staging file from those exact bytes for atomic no-overwrite publication. A mutation of the renderer's temp path after the snapshot cannot change what is published or hashed.
- A process-local per-batch reentrant lock serializes application-owned completion and confirmation. Completion verifies final-path identity within its SQLite transaction and performs a post-commit identity check; if a changed identity is observed, it compensates by moving pending invoices back to reimbursable, marking the batch failed, and removing provisional membership. Reconciliation re-reads state after _complete() returns false and treats generated/confirmed rows as success rather than failure.
- The lock is an application-level coordination mechanism, not an OS lock. It does not claim protection from a malicious same-user process that can arbitrarily rewrite managed files. A rewrite observed by the in-transaction or post-commit validation prevents reported generation success; an infinitesimal external rewrite after the final verification remains outside this process's guarantees.

### Round-4 verification

- RED: focused three-regression command above — 3 failed as intended.
- GREEN focused: `python -m pytest tests/test_batches.py -q` — 16 passed, 13 third-party langsmith deprecation warnings.
- Full suite: `python -m pytest -q` — 76 passed, 13 third-party langsmith deprecation warnings.
- `git diff --check` — clean after removing a trailing blank line.
- Synthetic race tests only; no schema changes.

