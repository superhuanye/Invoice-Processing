"""SQLite connection and versioned ledger initialization."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path
import sqlite3
import stat

from .paths import absolute_path, directory_chain, is_reparse_point


SCHEMA_VERSION = 2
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


def _check_database_paths(path: Path) -> bool:
    try:
        directory_chain(path.parent)
    except (ValueError, NotADirectoryError) as error:
        raise LedgerError(f"Unsafe ledger directory for {path}: {error}") from error

    exists = False
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        try:
            entry = candidate.lstat()
        except FileNotFoundError:
            continue
        if is_reparse_point(entry) or entry.st_nlink > 1:
            raise LedgerError(f"Ledger path is a link or reparse point: {candidate}")
        if not stat.S_ISREG(entry.st_mode):
            raise LedgerError(f"Ledger path is not a regular file: {candidate}")
        if not suffix:
            exists = True
    return exists


def _schema(connection: sqlite3.Connection) -> tuple[tuple, ...]:
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    )
    return tuple(tuple(row) for row in rows)


@cache
def _expected_schema() -> tuple[tuple, ...]:
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in SCHEMA:
            reference.execute(statement)
        return _schema(reference)


@contextmanager
def _connection(path: Path, mode: str) -> Iterator[sqlite3.Connection]:
    path = absolute_path(path)
    _check_database_paths(path)
    uri = f"{path.as_uri()}?mode={mode}"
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
    """Create the current schema or migrate and validate an existing ledger in place."""
    path = absolute_path(Path(path))
    exists = _check_database_paths(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _connection(path, "rw" if exists else "rwc") as connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not exists:
                for statement in SCHEMA:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                return
            if version == 1:
                # Version 1 stored the tax-inclusive total in amount_cents. The ledger now keeps
                # 金额 (pre-tax), 税额 and 总计 (= 金额 + 税额), so convert old totals to the pre-tax amount.
                connection.execute(
                    "UPDATE invoices SET amount_cents = amount_cents - tax_cents "
                    "WHERE amount_cents IS NOT NULL AND tax_cents IS NOT NULL AND tax_cents > 0"
                )
                connection.execute("PRAGMA user_version = 2")
            elif version != SCHEMA_VERSION:
                raise LedgerError(
                    f"Ledger {path} has schema version {version}. Check your backup and app version."
                )
            if _schema(connection) != _expected_schema():
                raise LedgerError(f"Ledger {path} has an unexpected schema. Check your backup.")
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_key_violation = connection.execute("PRAGMA foreign_key_check").fetchone()
            if integrity != "ok" or foreign_key_violation is not None:
                raise LedgerError(f"Ledger {path} failed integrity validation. Check your backup.")
    except sqlite3.DatabaseError as error:
        raise LedgerError(
            f"Cannot initialize ledger {path}. Check access and your backup before recovery."
        ) from error
