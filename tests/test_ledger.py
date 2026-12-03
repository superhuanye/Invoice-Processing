from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import os
import subprocess
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import sqlite3
from string import ascii_uppercase

import pytest

from invoice_manager.config import AppConfig, initialize_root, preview_root
from invoice_manager.db import SCHEMA_VERSION, LedgerError, connect, initialize_database
from invoice_manager.models import InvoiceMetadata, InvoiceState
from invoice_manager.repository import InvoiceRepository


def test_default_config_is_only_a_path():
    assert AppConfig().root_dir == Path("D:/documents/发票管理")


def test_unicode_config_round_trip(tmp_path):
    config_file = tmp_path / "配置.json"
    config = AppConfig(tmp_path / "发票 管理")

    config.save(config_file)

    assert AppConfig.load(config_file) == config

    assert "发票 管理" in config_file.read_text(encoding="utf-8")
    assert not config.root_dir.exists()


def test_preview_missing_root_does_not_create_it(tmp_path):
    root = tmp_path / "发票管理"

    assert preview_root(root).candidates == ()
    assert not root.exists()


def test_preview_lists_candidates_without_writing(tmp_path):
    sample = tmp_path / "发票打印样例.pdf"
    sample.write_bytes(b"sample")
    (tmp_path / "候选.PDF").write_bytes(b"candidate")
    (tmp_path / "notes.txt").touch()
    (tmp_path / "发票原件").mkdir()
    (tmp_path / "发票原件" / "原件.jpg").touch()
    for name in ("数据", "报销批次"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "output.pdf").touch()
    before = set(tmp_path.rglob("*"))

    assert set(preview_root(tmp_path).candidates) == {Path("候选.PDF"), Path("发票原件/原件.jpg")}
    assert set(tmp_path.rglob("*")) == before
    assert sample.read_bytes() == b"sample"


def test_confirmed_initialization_preserves_original_and_existing_ledger(tmp_path):
    root = tmp_path / "发票管理"
    root.mkdir()
    original = root / "原件.pdf"
    original.write_bytes(b"synthetic invoice")
    original_hash = sha256(original.read_bytes()).hexdigest()

    result = initialize_root(root, selection=[Path("原件.pdf")], preview=preview_root(root))
    assert result.config.root_dir == root
    assert result.selected_files == (Path("原件.pdf"),)
    assert all((root / name).is_dir() for name in ("发票原件", "报销批次", "数据"))
    repository = InvoiceRepository(result.config.db_path)
    assert repository.list() == []
    registered = register(repository)
    before = result.config.db_path.read_bytes()

    initialize_root(root, selection=[], preview=preview_root(root))

    assert result.config.db_path.read_bytes() == before
    assert InvoiceRepository(result.config.db_path).get(registered.id) == registered
    assert sha256(original.read_bytes()).hexdigest() == original_hash
    with connect(result.config.db_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_version_one_ledger_migrates_tax_inclusive_amounts(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    initialize_database(path)
    with connect(path) as connection:
        connection.execute(
            "INSERT INTO invoices (id,original_name,relative_path,sha256,mime_type,source,imported_at,"
            "invoice_number,issue_date,seller,amount_cents,tax_cents,recognition_source,state,notes,created_at,updated_at) "
            "VALUES ('i1','a.pdf','发票原件/a.pdf',?,'application/pdf','external','2026-01-01',"
            "'1','2026-01-01','Seller',2000,113,NULL,'reimbursable',NULL,'2026-01-01','2026-01-01')",
            (sha256(b"a").hexdigest(),),
        )
        connection.execute("PRAGMA user_version = 1")
    initialize_database(path)
    with connect(path) as connection:
        amount, tax = connection.execute(
            "SELECT amount_cents, tax_cents FROM invoices WHERE id='i1'"
        ).fetchone()
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert (amount, tax, version) == (1887, 113, SCHEMA_VERSION)


def test_initialize_rejects_unpreviewed_selection_without_writes(tmp_path):
    root = tmp_path / "发票管理"

    with pytest.raises(ValueError, match="selection"):
        initialize_root(root, selection=[Path("../outside.pdf")], preview=preview_root(root))

    assert not root.exists()


def test_missing_windows_drive_is_reported():
    unavailable = next(
        (Path(f"{letter}:/") for letter in reversed(ascii_uppercase)
         if not Path(f"{letter}:/").exists()),
        None,
    )
    if Path("C:/").anchor != "C:\\" or unavailable is None:
        pytest.skip("requires an unavailable Windows drive")
    root = unavailable / "发票管理"

    with pytest.raises(FileNotFoundError, match="Drive"):
        preview_root(root)
    with pytest.raises(FileNotFoundError, match="Drive"):
        initialize_root(root, selection=[])


@pytest.mark.parametrize("data", [b"not a SQLite database", b""])
def test_initialization_preserves_corrupt_database(tmp_path, data):
    config = AppConfig(tmp_path)
    config.db_path.parent.mkdir()
    config.db_path.write_bytes(data)

    with pytest.raises(LedgerError, match="backup"):
        initialize_root(tmp_path, selection=[], preview=preview_root(tmp_path))

    assert config.db_path.read_bytes() == data


@pytest.fixture
def repository(tmp_path):
    result = InvoiceRepository(AppConfig(tmp_path).db_path)
    result.initialize()
    return result


def register(repository, name="原件.pdf", content=b"invoice"):
    return repository.register_file(
        original_name=name,
        relative_path=Path("发票原件") / name,
        sha256=sha256(content).hexdigest(),
        mime_type="application/pdf",
        source="upload",
    ).invoice


def test_concurrent_duplicate_registration_returns_one_pending_invoice(repository):
    with ThreadPoolExecutor(2) as workers:
        first, second = workers.map(lambda name: register(repository, name), ("一.pdf", "二.pdf"))

    assert first == second
    assert first.state is InvoiceState.PENDING_REVIEW
    assert first.relative_path == Path("发票原件") / first.original_name
    assert datetime.fromisoformat(first.imported_at).utcoffset() is not None
    assert repository.get(first.id) == first
    assert repository.get("absent") is None
    assert repository.list() == [first]
    with connect(repository.db_path) as connection:
        assert connection.execute("SELECT action FROM events").fetchone()[0] == "register_file"

    different = register(repository, "other.pdf", b"other invoice")
    with connect(repository.db_path) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "UPDATE invoices SET sha256 = ? WHERE id = ?", (first.sha256, different.id)
            )

def test_confirm_metadata_preserves_text_and_integer_cents(repository):
    invoice = register(repository)
    metadata = InvoiceMetadata("000123", "2026-12-01", "销售方", 12345, 730)

    confirmed = repository.confirm_metadata(invoice.id, metadata)

    assert confirmed.state is InvoiceState.REIMBURSABLE
    assert confirmed.metadata == metadata
    assert repository.get(invoice.id) == confirmed
    assert repository.list(state=InvoiceState.PENDING_REVIEW) == []
    assert repository.list(state=InvoiceState.REIMBURSABLE) == [confirmed]
    with connect(repository.db_path) as connection:
        assert connection.execute(
            "SELECT action FROM events WHERE invoice_id = ? ORDER BY id", (invoice.id,)
        ).fetchall()[1][0] == "confirm_metadata"


def test_incomplete_confirmation_keeps_invoice_pending(repository):
    invoice = register(repository)

    with pytest.raises(ValueError):
        repository.confirm_metadata(invoice.id, InvoiceMetadata(invoice_number="000123"))

    assert repository.get(invoice.id) == invoice


def test_confirmation_after_batch_reservation_keeps_state(repository):
    invoice = register(repository)
    with connect(repository.db_path) as connection:
        connection.execute("UPDATE invoices SET state = 'pending_reimbursement' WHERE id = ?", (invoice.id,))

    with pytest.raises(ValueError, match="state"):
        repository.confirm_metadata(invoice.id, InvoiceMetadata("001", "2026-12-01", "店", 0))

    assert repository.get(invoice.id).state is InvoiceState.PENDING_REIMBURSEMENT


def test_audit_failure_rolls_back_registration(repository):
    with connect(repository.db_path) as connection:
        connection.execute("""CREATE TRIGGER reject_events BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT, 'event write failed'); END""")

    with pytest.raises(sqlite3.IntegrityError, match="event write failed"):
        register(repository)

    assert repository.list() == []


def test_audit_failure_rolls_back_confirmation(repository):
    invoice = register(repository)
    with connect(repository.db_path) as connection:
        connection.execute("""CREATE TRIGGER reject_events BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT, 'event write failed'); END""")

    with pytest.raises(sqlite3.IntegrityError, match="event write failed"):
        repository.confirm_metadata(invoice.id, InvoiceMetadata("001", "2026-12-01", "店", 0))

    assert repository.get(invoice.id) == invoice


def test_schema_enforces_states_and_batch_item_references(repository):
    invoice = register(repository)
    with connect(repository.db_path) as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        )}
        assert {"invoices", "batches", "batch_items", "events"} <= tables
        connection.execute(
            "INSERT INTO batches (id, created_at, state, output_path, page_count, generated_at) "
            "VALUES ('batch', '2026-12-01T00:00:00+00:00', 'generated', "
            "'报销批次/batch.pdf', 2, '2026-12-01T01:00:00+00:00')"
        )
        connection.execute(
            "INSERT INTO batch_items (batch_id, invoice_id, position) VALUES ('batch', ?, 0)",
            (invoice.id,),
        )
        for state in ("pending_review", "reimbursable", "pending_reimbursement", "reimbursed"):
            connection.execute("UPDATE invoices SET state = ? WHERE id = ?", (state, invoice.id))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            connection.execute("UPDATE invoices SET state = 'unknown' WHERE id = ?", (invoice.id,))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(
                "INSERT INTO batch_items (batch_id, invoice_id, position) VALUES (?, ?, 0)",
                ("absent", invoice.id),
            )


def test_review_setup_requires_preview_even_with_empty_selection(tmp_path):
    root = tmp_path / "new-root"

    with pytest.raises(ValueError, match="preview"):
        initialize_root(root, selection=[])

    assert not root.exists()


def test_review_setup_rejects_cross_root_and_unissued_previews(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    preview = preview_root(first)

    with pytest.raises(ValueError, match="preview"):
        initialize_root(second, selection=[], preview=preview)
    with pytest.raises(ValueError, match="preview"):
        initialize_root(first, selection=[], preview=replace(preview_root(first)))

    assert not first.exists()
    assert not second.exists()


def test_review_setup_confirmation_is_single_use(tmp_path):
    root = tmp_path / "new-root"
    preview = preview_root(root)
    result = initialize_root(root, selection=[], preview=preview)
    assert result.config.db_path.is_file()

    with pytest.raises(ValueError, match="preview"):
        initialize_root(root, selection=[], preview=preview)


def test_review_setup_rejects_stale_candidate_content(tmp_path):
    candidate = tmp_path / "candidate.pdf"
    candidate.write_bytes(b"old")
    preview = preview_root(tmp_path)
    candidate.write_bytes(b"replacement file")

    with pytest.raises(ValueError, match="stale"):
        initialize_root(tmp_path, selection=[candidate.name], preview=preview)

    assert not AppConfig(tmp_path).data_dir.exists()


def test_review_setup_rejects_replaced_root_with_empty_selection(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    preview = preview_root(root)
    root.rename(tmp_path / "previous-root")
    root.mkdir()

    with pytest.raises(ValueError, match="stale"):
        initialize_root(root, selection=[], preview=preview)

    assert list(root.iterdir()) == []


@pytest.mark.parametrize("subdirectory", [False, True], ids=["root", "ancestor"])
def test_review_setup_rejects_linked_root(tmp_path, subdirectory):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "linked"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    root = link / "new-root" if subdirectory else link

    with pytest.raises(ValueError, match="link|reparse"):
        preview_root(root)

    assert list(target.iterdir()) == []


def test_review_setup_rejects_linked_database_before_sqlite_opens(tmp_path, monkeypatch):
    target = tmp_path / "outside.sqlite3"
    InvoiceRepository(target).initialize()
    linked_db = AppConfig(tmp_path / "root").db_path
    linked_db.parent.mkdir(parents=True)
    os.link(target, linked_db)
    original = target.read_bytes()

    def unexpected_connect(*args, **kwargs):
        pytest.fail("SQLite opened a linked database")

    monkeypatch.setattr(sqlite3, "connect", unexpected_connect)
    with pytest.raises(LedgerError, match="link|reparse"):
        InvoiceRepository(linked_db).initialize()
    with pytest.raises(LedgerError, match="link|reparse"):
        with connect(linked_db):
            pytest.fail("Linked database connection opened")

    assert target.read_bytes() == original


@pytest.mark.parametrize("change", ["constraint", "index", "foreign_key"])
def test_review_setup_rejects_altered_version_one_ledger(repository, change):
    with closing(sqlite3.connect(repository.db_path)) as connection, connection:
        if change == "constraint":
            schema = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE name = 'invoices'"
            ).fetchone()[0]
            connection.execute("DROP TABLE invoices")
            connection.execute(schema.replace("sha256 TEXT NOT NULL UNIQUE", "sha256 TEXT NOT NULL"))
        elif change == "index":
            connection.execute("CREATE INDEX unexpected_index ON invoices(state)")
        else:
            connection.execute(
                "INSERT INTO batch_items (batch_id, invoice_id, position) VALUES ('missing', 'orphan', 0)"
            )
    before = repository.db_path.read_bytes()

    with pytest.raises(LedgerError, match="backup"):
        repository.initialize()

    assert repository.db_path.read_bytes() == before
