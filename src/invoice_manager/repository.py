"""Transactional operations on the local invoice ledger."""

from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path, PureWindowsPath
import re
import sqlite3
from uuid import uuid4

from .db import connect, initialize_database
from .models import Invoice, InvoiceMetadata, InvoiceState, RegistrationResult


def _invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        id=row["id"], original_name=row["original_name"],
        relative_path=Path(row["relative_path"]), sha256=row["sha256"],
        mime_type=row["mime_type"], source=row["source"],
        imported_at=row["imported_at"], state=InvoiceState(row["state"]),
        created_at=row["created_at"], updated_at=row["updated_at"],
        metadata=InvoiceMetadata(**{name: row[name] for name in InvoiceMetadata.__dataclass_fields__}),
    )


class InvoiceRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def initialize(self) -> None:
        initialize_database(self.db_path)

    def register_file(
        self,
        *,
        original_name: str,
        relative_path: str | Path,
        sha256: str,
        mime_type: str,
        source: str,
        metadata: InvoiceMetadata = InvoiceMetadata(),
    ) -> RegistrationResult:
        """Register a validated file or return the existing invoice with that hash."""
        digest = sha256.lower()
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("Expected a SHA-256 hex digest")
        windows_path = PureWindowsPath(relative_path)
        if windows_path.anchor or not windows_path.parts or ".." in windows_path.parts:
            raise ValueError("Invoice path must be relative to the root")
        now = datetime.now(UTC).isoformat()
        values = dict(
            id=uuid4().hex, original_name=original_name,
            relative_path=Path(relative_path).as_posix(), sha256=digest,
            mime_type=mime_type, source=source, now=now, **asdict(metadata),
        )
        with connect(self.db_path) as connection:
            row = connection.execute(
                """INSERT INTO invoices (
                    id, original_name, relative_path, sha256, mime_type, source,
                    imported_at, invoice_number, issue_date, seller, amount_cents,
                    tax_cents, recognition_source, notes, created_at, updated_at
                ) VALUES (
                    :id, :original_name, :relative_path, :sha256, :mime_type, :source,
                    :now, :invoice_number, :issue_date, :seller, :amount_cents,
                    :tax_cents, :recognition_source, :notes, :now, :now
                ) ON CONFLICT(sha256) DO NOTHING RETURNING *""", values,
            ).fetchone()
            if row is not None:
                self._add_event(connection, row["id"], "register_file", now)
                return RegistrationResult(_invoice(row), created=True)
            existing = connection.execute(
                "SELECT * FROM invoices WHERE sha256 = ?", (digest,)
            ).fetchone()
            return RegistrationResult(_invoice(existing), created=False)

    def get(self, invoice_id: str) -> Invoice | None:
        with connect(self.db_path) as connection:
            row = connection.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
            return _invoice(row) if row is not None else None

    def list(self, state: InvoiceState | None = None) -> list[Invoice]:
        with connect(self.db_path) as connection:
            if state is None:
                rows = connection.execute("SELECT * FROM invoices ORDER BY imported_at, id")
            else:
                rows = connection.execute(
                    "SELECT * FROM invoices WHERE state = ? ORDER BY imported_at, id", (state,)
                )
            return [_invoice(row) for row in rows]

    def confirm_metadata(self, invoice_id: str, metadata: InvoiceMetadata) -> Invoice:
        """Save reviewed fields and make the invoice eligible for reimbursement."""
        for text in (metadata.invoice_number, metadata.issue_date, metadata.seller):
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Invoice number, issue date and seller are required")
        date.fromisoformat(metadata.issue_date)
        if type(metadata.amount_cents) is not int:
            raise ValueError("Amount must be an integer number of cents")
        if metadata.tax_cents is not None and type(metadata.tax_cents) is not int:
            raise ValueError("Tax must be an integer number of cents")
        now = datetime.now(UTC).isoformat()
        with connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            reserved = connection.execute(
                "SELECT 1 FROM batch_items bi JOIN batches b ON b.id=bi.batch_id "
                "WHERE bi.invoice_id=? AND b.state='generating' LIMIT 1",
                (invoice_id,),
            ).fetchone()
            if reserved is not None:
                raise ValueError("Invoice metadata is reserved by a generating batch")
            row = connection.execute(
                """UPDATE invoices SET invoice_number = :invoice_number, issue_date = :issue_date,
                    seller = :seller, amount_cents = :amount_cents, tax_cents = :tax_cents,
                    recognition_source = :recognition_source, notes = :notes,
                    state = 'reimbursable', updated_at = :now
                WHERE id = :id AND state IN ('pending_review', 'reimbursable') RETURNING *""",
                dict(id=invoice_id, now=now, **asdict(metadata)),
            ).fetchone()
            if row is None:
                if connection.execute("SELECT 1 FROM invoices WHERE id = ?", (invoice_id,)).fetchone() is None:
                    raise KeyError(invoice_id)
                raise ValueError("Invoice metadata cannot be confirmed in its current state")
            self._add_event(connection, invoice_id, "confirm_metadata", now)
            return _invoice(row)

    def update_notes(self, invoice_id: str, notes: str) -> Invoice:
        """Change only the free-text note, including after reimbursement is confirmed."""
        if not isinstance(notes, str) or len(notes) > 500:
            raise ValueError("Notes must be text up to 500 characters")
        now = datetime.now(UTC).isoformat()
        with connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            reserved = connection.execute(
                "SELECT 1 FROM batch_items bi JOIN batches b ON b.id=bi.batch_id "
                "WHERE bi.invoice_id=? AND b.state='generating' LIMIT 1",
                (invoice_id,),
            ).fetchone()
            if reserved is not None:
                raise ValueError("Invoice is reserved by a generating batch")
            row = connection.execute(
                "UPDATE invoices SET notes=?, updated_at=? WHERE id=? RETURNING *",
                (notes, now, invoice_id),
            ).fetchone()
            if row is None:
                raise KeyError(invoice_id)
            self._add_event(connection, invoice_id, "update_notes", now)
            return _invoice(row)

    def relocate(self, invoice_id: str, relative_path: str | Path) -> Invoice:
        """Point an invoice at a moved original after a managed reclassification."""
        windows_path = PureWindowsPath(relative_path)
        if windows_path.anchor or not windows_path.parts or ".." in windows_path.parts:
            raise ValueError("Invoice path must be relative to the root")
        now = datetime.now(UTC).isoformat()
        with connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "UPDATE invoices SET relative_path=?, updated_at=? WHERE id=? RETURNING *",
                (Path(relative_path).as_posix(), now, invoice_id),
            ).fetchone()
            if row is None:
                raise KeyError(invoice_id)
            self._add_event(connection, invoice_id, "relocate", now)
            return _invoice(row)

    @staticmethod
    def _add_event(connection: sqlite3.Connection, invoice_id: str, action: str, now: str) -> None:
        connection.execute(
            "INSERT INTO events (occurred_at, invoice_id, action, result) VALUES (?, ?, ?, 'success')",
            (now, invoice_id, action),
        )
