"""SQLite connection and versioned ledger initialization."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


SCHEMA_VERSION = 1
TABLES = {"invoices", "batches", "batch_items", "events"}
SCHEMA = (
    """CREATE TABLE invoices (
        id TEXT PRIMARY KEY NOT NULL,
        original_name TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        sha256 TEXT NOT NULL UNIQUE
            CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        mime_type TEXT NOT NULL,
        source TEXT NOT NULL,
        imported_at TEXT NOT NULL,
        invoice_number TEXT,
        issue_date TEXT,
        seller TEXT,
        amount_cents INTEGER CHECK (typeof(amount_cents) IN ('integer', 'null')),
        tax_cents INTEGER CHECK (typeof(tax_cents) IN ('integer', 'null')),
        recognition_source TEXT,
        state TEXT NOT NULL DEFAULT 'pending_review' CHECK (state IN (
            'pending_review', 'reimbursable', 'pending_reimbursement', 'reimbursed'
        )),
        notes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE batches (
        id TEXT PRIMARY KEY NOT NULL,
        created_at TEXT NOT NULL,
        output_path TEXT,
        page_count INTEGER,
        generated_at TEXT,
        invoice_count INTEGER NOT NULL DEFAULT 0,
        total_cents INTEGER NOT NULL DEFAULT 0 CHECK (typeof(total_cents) = 'integer'),
        state TEXT NOT NULL,
        confirmed_at TEXT
    )""",
    """CREATE TABLE batch_items (
        batch_id TEXT NOT NULL REFERENCES batches(id),
        invoice_id TEXT NOT NULL REFERENCES invoices(id),
        position INTEGER NOT NULL,
        state TEXT,
        PRIMARY KEY (batch_id, invoice_id),
        UNIQUE (batch_id, position)
    )""",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        occurred_at TEXT NOT NULL,
        invoice_id TEXT REFERENCES invoices(id),
        batch_id TEXT REFERENCES batches(id),
        action TEXT NOT NULL,
        result TEXT NOT NULL,
        details TEXT
    )""",
)


class LedgerError(RuntimeError):
    """A ledger could not be safely initialized or opened."""


@contextmanager
def _connection(path: Path, mode: str) -> Iterator[sqlite3.Connection]:
    uri = f"{path.absolute().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            yield connection


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Open an existing ledger and commit or roll back on context exit."""
    with _connection(Path(path), "rw") as connection:
        yield connection


def initialize_database(path: Path) -> None:
    """Create the version 1 schema or validate the existing ledger in place."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Capture existence before SQLite can create the file. A second initializer
    # reads the version under the write lock after the first commits.
    exists = path.exists()
    try:
        with _connection(path, "rw" if exists else "rwc") as connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not exists:
                for statement in SCHEMA:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                return
            if version != SCHEMA_VERSION:
                raise LedgerError(f"Ledger {path} has schema version {version}. Check your backup and app version.")
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            )}
            integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
            if not TABLES <= tables or integrity != "ok":
                raise LedgerError(f"Ledger {path} failed validation. Check your backup before recovery.")
    except sqlite3.DatabaseError as error:
        raise LedgerError(f"Cannot initialize ledger {path}. Check access and your backup before recovery.") from error
