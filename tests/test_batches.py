from pathlib import Path
import sqlite3

import pymupdf
import pytest

from invoice_manager.config import AppConfig
from invoice_manager.models import InvoiceMetadata, InvoiceState
from invoice_manager.repository import InvoiceRepository
from invoice_manager.batches import BatchService


def make_service(tmp_path):
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    config = AppConfig(root)
    config.batches_dir.mkdir(parents=True)
    repo = InvoiceRepository(config.db_path)
    repo.initialize()
    return repo, BatchService(repo, root, config.batches_dir)


def add_invoice(repo, root, name, amount=123):
    path = root / "src" / name
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((40, 40), name)
    data = doc.tobytes()
    doc.close()
    path.write_bytes(data)
    import hashlib
    result = repo.register_file(original_name=name, relative_path=path.relative_to(root),
                                sha256=hashlib.sha256(data).hexdigest(), mime_type="application/pdf", source="test")
    invoice = repo.confirm_metadata(result.invoice.id, InvoiceMetadata("N-"+name, "2026-01-01", "Seller", amount))
    return invoice


def batch_rows(repo):
    with sqlite3.connect(repo.db_path) as db:
        return db.execute("SELECT id,output_path,page_count,generated_at,invoice_count,total_cents,state,confirmed_at FROM batches").fetchall()


def test_generates_five_invoices_as_two_pages_and_deduplicates_selection(tmp_path):
    repo, service = make_service(tmp_path)
    root = tmp_path / "root"
    invoices = [add_invoice(repo, root, f"{i}.pdf", 100) for i in range(5)]
    batch = service.generate([invoices[0].id, invoices[0].id, *[i.id for i in invoices[1:]]], {}, "request-five")
    assert batch.invoice_count == 5
    assert batch.total_cents == 500
    assert batch.page_count == 2
    with pymupdf.open(batch.output_path) as pdf:
        assert pdf.page_count == 2
    assert all(repo.get(i.id).state == InvoiceState.PENDING_REIMBURSEMENT for i in invoices)


def test_output_failure_preserves_reimbursable_invoice(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "one.pdf")
    def fail(*args, **kwargs):
        raise OSError("disk disconnected")
    monkeypatch.setattr("invoice_manager.batches.render_batch", fail)
    with pytest.raises(OSError):
        service.generate([invoice.id], {}, "request-fail")
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    assert batch_rows(repo)[0][6] == "failed"
    assert not list(service.output_dir.glob("*.pdf"))


def test_generation_recovery_and_confirm_are_idempotent(tmp_path):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "one.pdf")
    batch = service.generate([invoice.id], {}, "request-confirm")
    assert repo.get(invoice.id).state == InvoiceState.PENDING_REIMBURSEMENT
    first = service.confirm(batch.id)
    second = service.confirm(batch.id)
    assert first.confirmed_at == second.confirmed_at
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSED
    with pytest.raises(ValueError):
        service.generate([invoice.id], {}, "request-again")


def test_generating_without_output_is_failed_by_reconcile(tmp_path):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "one.pdf")
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?,?)",
                   ("lost", "now", str(service.output_dir / "batch-lost.pdf"), 1, 123, "generating"))
        db.execute("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,?)",
                   ("lost", invoice.id, 0, "generating"))
    service.reconcile()
    assert batch_rows(repo)[0][6] == "failed"
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE


def test_reconcile_publishes_existing_output_with_generating_row(tmp_path):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "one.pdf")
    # Simulate crash after renderer publishes output but before ledger commit.
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?,?)",
                   ("recoverable", "now", str(service.output_dir / "batch-recoverable.pdf"), 1, 123, "generating"))
        db.execute("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,?)",
                   ("recoverable", invoice.id, 0, "generating"))
    doc = pymupdf.open(); doc.new_page(); doc.save(service.output_dir / "batch-recoverable.pdf"); doc.close()
    service.reconcile()
    assert batch_rows(repo)[0][6] == "generated"
    assert repo.get(invoice.id).state == InvoiceState.PENDING_REIMBURSEMENT


def test_unique_outputs_and_multi_page_choice(tmp_path):
    repo, service = make_service(tmp_path)
    root = tmp_path / "root"
    invoice = add_invoice(repo, root, "multi.pdf")
    path = root / "src" / "multi.pdf"
    doc = pymupdf.open(path); doc.new_page(); doc.save(path.with_suffix(".tmp")); doc.close()
    path.with_suffix(".tmp").replace(path)
    with pytest.raises(ValueError):
        service.generate([invoice.id], {}, "multi-no-choice")
    # No mutation after rejected layout choice.
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    batch1 = service.generate([invoice.id], {path: "all"}, "multi-all")
    assert batch1.page_count == 1
    assert batch1.output_path.exists()
