"""Crash-recoverable reimbursement batch generation and explicit confirmation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import os
import shutil
from pathlib import Path
import re
import sqlite3
import tempfile
from threading import RLock
from uuid import uuid4

import pymupdf

from .db import connect
from .layout import render_batch
from .models import Invoice, InvoiceState
from .repository import InvoiceRepository


_BATCH_LOCKS: dict[str, RLock] = {}
_BATCH_LOCKS_GUARD = RLock()

def _batch_lock(batch_id: str) -> RLock:
    with _BATCH_LOCKS_GUARD:
        return _BATCH_LOCKS.setdefault(batch_id, RLock())


@dataclass(frozen=True, slots=True)
class Batch:
    id: str
    output_path: Path
    page_count: int
    generated_at: str
    invoice_count: int
    total_cents: int
    state: str
    confirmed_at: str | None = None


class BatchService:
    """Generate validated PDFs then commit their invoice ledger transitions."""

    def __init__(self, repository: InvoiceRepository, source_root: str | Path,
                 output_dir: str | Path) -> None:
        self.repository = repository
        self.source_root = Path(source_root)
        self.output_dir = Path(output_dir)

    @staticmethod
    def _record(row: sqlite3.Row) -> Batch:
        return Batch(row["id"], Path(row["output_path"]) if row["output_path"] else Path(),
                     row["page_count"] or 0, row["generated_at"] or "", row["invoice_count"],
                     row["total_cents"], row["state"], row["confirmed_at"])

    def _get_batch(self, batch_id: str) -> Batch | None:
        with connect(self.repository.db_path) as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            return self._record(row) if row else None

    def generate(self, invoice_ids, page_choices, request_id: str, page_rotations=None) -> Batch:
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", request_id):
            raise ValueError("request_id must contain 1-80 letters, digits, underscores, or hyphens")
        # Read retries under the same lock held through completion and post-commit verification.
        with _batch_lock(request_id):
            existing = self._get_batch(request_id)
        if existing:
            # A retry is observational: startup reconciliation, not an arbitrary request,
            # decides whether a generating row was abandoned by a prior process.
            if existing.state in {"generating", "generated", "confirmed"}:
                return existing
            raise ValueError(f"Batch request is already in state {existing.state}")
        ids = list(dict.fromkeys(invoice_ids))
        if not ids:
            raise ValueError("At least one invoice is required")
        invoices = []
        for invoice_id in ids:
            invoice = self.repository.get(invoice_id)
            if invoice is None:
                raise KeyError(invoice_id)
            if invoice.state != InvoiceState.REIMBURSABLE:
                raise ValueError(f"Invoice {invoice_id} is not reimbursable")
            meta = invoice.metadata
            if (not meta.invoice_number or not meta.issue_date or not meta.seller
                    or type(meta.amount_cents) is not int):
                raise ValueError(f"Invoice {invoice_id} has unconfirmed metadata or amount")
            invoices.append(invoice)
        total = sum(item.metadata.amount_cents + (item.metadata.tax_cents or 0) for item in invoices)
        now = datetime.now(UTC).isoformat()
        final = self.output_dir / f"batch-{request_id}.pdf"
        if final.exists():
            final = self.output_dir / f"batch-{request_id}-{uuid4().hex}.pdf"
        # Reserve a durable generating record and ordered membership before rendering.
        with _batch_lock(request_id), connect(self.repository.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            existing_row = db.execute("SELECT * FROM batches WHERE id=?", (request_id,)).fetchone()
            if existing_row is not None:
                if existing_row["state"] in {"generating", "generated", "confirmed"}:
                    return self._record(existing_row)
                raise ValueError(f"Batch request is already in state {existing_row['state']}")
            for item in invoices:
                current = db.execute("SELECT state,invoice_number,issue_date,seller,amount_cents,tax_cents,recognition_source,notes FROM invoices WHERE id=?", (item.id,)).fetchone()
                meta = item.metadata
                snapshot = (meta.invoice_number, meta.issue_date, meta.seller, meta.amount_cents,
                            meta.tax_cents, meta.recognition_source, meta.notes)
                if current is None or current[0] != InvoiceState.REIMBURSABLE or tuple(current[1:]) != snapshot:
                    raise ValueError(f"Invoice {item.id} is no longer eligible or its metadata changed")
                reserved = db.execute("SELECT 1 FROM batch_items bi JOIN batches b ON b.id=bi.batch_id WHERE bi.invoice_id=? AND b.state='generating' LIMIT 1", (item.id,)).fetchone()
                if reserved:
                    raise ValueError(f"Invoice {item.id} is already reserved by a generating batch")
            db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?, 'generating')",
                       (request_id, now, str(final), len(invoices), total))
            db.executemany("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,'generating')",
                           [(request_id, item.id, index) for index, item in enumerate(invoices)])
        temporary = None
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            handle, temp_name = tempfile.mkstemp(prefix=f".{request_id}.", suffix=".pdf", dir=self.output_dir)
            os.close(handle)
            temporary = Path(temp_name)
            temporary.unlink()
            self._assert_source_integrity(invoices)
            render_sources, snapshot_dir = self._snapshot_sources(invoices)
            try:
                render_batch(render_sources, temporary,
                             page_choices=self._remap_paths(page_choices, invoices, snapshot_dir),
                             page_rotations=self._remap_paths(page_rotations, invoices, snapshot_dir),
                             source_root=snapshot_dir)
            finally:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
            # Snapshot once: validation and identity refer to identical immutable bytes.
            validated_bytes = temporary.read_bytes()
            artifact_digest = hashlib.sha256(validated_bytes).hexdigest()
            with pymupdf.open(stream=validated_bytes, filetype="pdf") as pdf:
                if pdf.page_count < 1:
                    raise ValueError("Generated PDF contains no pages")
                page_count = pdf.page_count
            # Publish a staging file reconstructed from that snapshot, not mutable renderer output.
            stage_handle, stage_name = tempfile.mkstemp(prefix=f".{request_id}.prepared.", suffix=".pdf", dir=self.output_dir)
            with os.fdopen(stage_handle, "wb") as stage:
                stage.write(validated_bytes)
                stage.flush()
                os.fsync(stage.fileno())
            stage_path = Path(stage_name)
            temporary.unlink(missing_ok=True)
            temporary = stage_path
            # Commit the validated artifact identity before making it visible at its final path.
            with connect(self.repository.db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute("SELECT 1 FROM batches WHERE id=? AND state='generating'", (request_id,)).fetchone()
                if changed is None:
                    raise ValueError("Batch reservation is no longer generating")
                db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,'success',?)",
                           (datetime.now(UTC).isoformat(), request_id, "batch_artifact_prepared", artifact_digest))
            # Hard-link publication is atomic and refuses to overwrite an existing output.
            try:
                os.link(temporary, final)
            except FileExistsError:
                final = self.output_dir / f"batch-{request_id}-{uuid4().hex}.pdf"
                with connect(self.repository.db_path) as db:
                    db.execute("UPDATE batches SET output_path=? WHERE id=? AND state='generating'", (str(final), request_id))
                os.link(temporary, final)
            published_bytes = final.read_bytes()
            published_digest = hashlib.sha256(published_bytes).hexdigest()
            if published_digest != artifact_digest:
                with connect(self.repository.db_path) as db:
                    db.execute("BEGIN IMMEDIATE")
                    failed = db.execute("UPDATE batches SET state='failed' WHERE id=? AND state='generating'", (request_id,))
                    if failed.rowcount == 1:
                        db.execute("DELETE FROM batch_items WHERE batch_id=?", (request_id,))
                raise ValueError("Published PDF does not match its committed validated artifact identity")
            with pymupdf.open(stream=published_bytes, filetype="pdf") as pdf:
                page_count = pdf.page_count
                if page_count < 1:
                    raise ValueError("Published PDF contains no pages")
            temporary.unlink(missing_ok=True)
            temporary = None
            completed = self._complete(request_id, page_count, published_digest)
            if not completed:
                current = self._get_batch(request_id)
                if current is None or current.state != "generated":
                    raise ValueError("Published PDF does not match its committed validated artifact identity")
        except BaseException:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            # If publication occurred but ledger commit failed, retain generating for startup reconciliation.
            row = self._get_batch(request_id)
            if row and (not row.output_path.exists()):
                with connect(self.repository.db_path) as db:
                    db.execute("BEGIN IMMEDIATE")
                    failed = db.execute("UPDATE batches SET state='failed' WHERE id=? AND state='generating'", (request_id,))
                    if failed.rowcount == 1:
                        db.execute("DELETE FROM batch_items WHERE batch_id=?", (request_id,))
            raise
        batch = self._get_batch(request_id)
        assert batch is not None
        return batch

    def _snapshot_sources(self, invoices):
        """Copy verified sources to a private directory the renderer reads exclusively.

        The HTTP layer validates sources before generation, but render_batch reopens
        them by path. Rendering from these private copies means a concurrent same-user
        rewrite of the originals cannot alter what the published PDF embeds.
        """
        snapshot_dir = Path(tempfile.mkdtemp(prefix=f".{uuid4().hex}.sources.", dir=self.source_root))
        for invoice in invoices:
            relative = invoice.relative_path
            source = self.source_root / relative if not relative.is_absolute() else relative
            destination = snapshot_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        return invoices, snapshot_dir

    def _remap_paths(self, mapping, invoices, snapshot_dir):
        """Rewrite page decision keys from original absolute paths to snapshot paths."""
        if not mapping:
            return mapping
        remapped = {}
        for invoice in invoices:
            relative = invoice.relative_path
            original = self.source_root / relative if not relative.is_absolute() else relative
            snapshot = snapshot_dir / relative
            for key, value in mapping.items():
                try:
                    if Path(key).resolve() == original.resolve():
                        remapped[snapshot] = value
                        break
                except (TypeError, OSError):
                    continue
        return remapped

    def _assert_source_integrity(self, invoices) -> None:
        """Re-verify each source file against its recorded digest before rendering.

        A same-user process could replace a source file after the HTTP batch preview
        validated it. Re-reading and comparing the ledger hash here closes that window,
        so a published PDF can never embed unreviewed replacement content.
        """
        for invoice in invoices:
            path = invoice.relative_path
            source = self.source_root / path if not path.is_absolute() else path
            try:
                actual = self._file_digest(source)
            except OSError as error:
                raise ValueError(f"Invoice source {path} is unavailable") from error
            if actual != invoice.sha256:
                raise ValueError(f"Invoice source {path} changed since it was recorded")

    @staticmethod
    def _file_digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _complete(self, batch_id: str, page_count: int, artifact_digest: str) -> bool:
        # Serialize application-owned completion/confirmation per batch. External arbitrary
        # same-user rewrites remain outside this lock's authority.
        with _batch_lock(batch_id):
            completed = self._complete_locked(batch_id, page_count, artifact_digest)
            if completed:
                batch = self._get_batch(batch_id)
                try:
                    current_digest = (self._file_digest(batch.output_path)
                                      if batch and batch.output_path.is_file() else None)
                except OSError:
                    # An unreadable path is not evidence of an intact published artifact.
                    current_digest = None
                if current_digest != artifact_digest:
                    now = datetime.now(UTC).isoformat()
                    with connect(self.repository.db_path) as db:
                        db.execute("BEGIN IMMEDIATE")
                        changed = db.execute("UPDATE batches SET state='failed' WHERE id=? AND state='generated'", (batch_id,))
                        if changed.rowcount == 1:
                            db.execute("UPDATE invoices SET state='reimbursable',updated_at=? WHERE id IN (SELECT invoice_id FROM batch_items WHERE batch_id=?) AND state='pending_reimbursement'", (now, batch_id))
                            db.execute("DELETE FROM batch_items WHERE batch_id=?", (batch_id,))
                            db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,'success',?)",
                                       (now, batch_id, "batch_generation_compensated", "post_commit_artifact_validation_failed"))
                    return False
            return completed

    def _complete_locked(self, batch_id: str, page_count: int, artifact_digest: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with connect(self.repository.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if batch is None or batch["state"] != "generating":
                return False
            identity = db.execute("SELECT details FROM events WHERE batch_id=? AND action='batch_artifact_prepared' AND result='success' ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
            output = Path(batch["output_path"]) if batch["output_path"] else None
            output_digest = self._file_digest(output) if output is not None and output.is_file() else None
            if identity is None or identity[0] != artifact_digest or output_digest != artifact_digest:
                failed = db.execute("UPDATE batches SET state='failed' WHERE id=? AND state='generating'", (batch_id,))
                if failed.rowcount == 1:
                    db.execute("DELETE FROM batch_items WHERE batch_id=?", (batch_id,))
                return False
            members = db.execute("SELECT invoice_id FROM batch_items WHERE batch_id=? ORDER BY position", (batch_id,)).fetchall()
            for member in members:
                updated = db.execute("UPDATE invoices SET state='pending_reimbursement',updated_at=? WHERE id=? AND state='reimbursable'", (now, member[0]))
                if updated.rowcount != 1:
                    raise ValueError(f"Invoice {member[0]} changed state during generation")
                db.execute("UPDATE batch_items SET state='generated' WHERE batch_id=? AND invoice_id=?", (batch_id, member[0]))
                db.execute("INSERT INTO events(occurred_at,invoice_id,batch_id,action,result) VALUES(?,?,?,'batch_generated','success')", (now, member[0], batch_id))
            db.execute("UPDATE batches SET state='generated',page_count=?,generated_at=? WHERE id=?", (page_count, now, batch_id))
            return True

    def confirm(self, batch_id: str) -> Batch:
        with _batch_lock(batch_id):
            return self._confirm_locked(batch_id)

    def _confirm_locked(self, batch_id: str) -> Batch:
        now = datetime.now(UTC).isoformat()
        with connect(self.repository.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(batch_id)
            if row["state"] == "confirmed":
                return self._record(row)
            if row["state"] != "generated" or not row["output_path"] or not Path(row["output_path"]).is_file():
                raise ValueError("Only a successfully generated batch can be confirmed")
            identity = db.execute("SELECT details FROM events WHERE batch_id=? AND action='batch_artifact_prepared' AND result='success' ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
            current_digest = self._file_digest(Path(row["output_path"]))
            if identity is None or current_digest != identity[0]:
                raise ValueError("Batch PDF no longer matches its validated artifact")
            members = db.execute("SELECT invoice_id FROM batch_items WHERE batch_id=? ORDER BY position", (batch_id,)).fetchall()
            for member in members:
                changed = db.execute("UPDATE invoices SET state='reimbursed',updated_at=? WHERE id=? AND state='pending_reimbursement'", (now, member[0]))
                if changed.rowcount != 1:
                    raise ValueError(f"Invoice {member[0]} is not pending reimbursement")
                db.execute("UPDATE batch_items SET state='confirmed' WHERE batch_id=? AND invoice_id=?", (batch_id, member[0]))
                db.execute("INSERT INTO events(occurred_at,invoice_id,batch_id,action,result) VALUES(?,?,?,'reimbursement_confirmed','success')", (now, member[0], batch_id))
            db.execute("UPDATE batches SET state='confirmed',confirmed_at=? WHERE id=?", (now, batch_id))
            db.execute("INSERT INTO events(occurred_at,batch_id,action,result) VALUES(?,?,'batch_confirmed','success')", (now,batch_id))
            return self._record(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())

    def reconcile(self) -> dict[str, list[str]]:
        """Resolve committed generating rows; report, but never delete, orphan PDFs."""
        with connect(self.repository.db_path) as db:
            pending = [(row["id"], Path(row["output_path"]) if row["output_path"] else None)
                       for row in db.execute("SELECT id,output_path FROM batches WHERE state='generating'")]
        recovered, failed = [], []
        for batch_id, path in pending:
            if path and path.is_file():
                try:
                    artifact_bytes = path.read_bytes()
                    artifact_digest = hashlib.sha256(artifact_bytes).hexdigest()
                    with pymupdf.open(stream=artifact_bytes, filetype="pdf") as pdf:
                        page_count = pdf.page_count
                        if page_count < 1:
                            raise ValueError("empty PDF")
                    if self._complete(batch_id, page_count, artifact_digest):
                        recovered.append(batch_id)
                    else:
                        current = self._get_batch(batch_id)
                        if current is not None and current.state in {"generated", "confirmed"}:
                            recovered.append(batch_id)
                        else:
                            failed.append(batch_id)
                    continue
                except Exception:
                    pass
            with connect(self.repository.db_path) as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute("UPDATE batches SET state='failed' WHERE id=? AND state='generating'", (batch_id,))
                if changed.rowcount == 1:
                    db.execute("DELETE FROM batch_items WHERE batch_id=?", (batch_id,))
                    failed.append(batch_id)
        with connect(self.repository.db_path) as db:
            tracked = {str(Path(row[0]).resolve()) for row in db.execute("SELECT output_path FROM batches WHERE output_path IS NOT NULL")}
        orphans = [str(path) for path in self.output_dir.glob("batch-*.pdf") if str(path.resolve()) not in tracked]
        return {"recovered": recovered, "failed": failed, "orphans": orphans}
