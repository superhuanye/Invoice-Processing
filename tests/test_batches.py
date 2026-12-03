from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from threading import Event, Thread

import pymupdf
import pytest

from invoice_manager.batches import BatchService
from invoice_manager.config import AppConfig
from invoice_manager.models import InvoiceMetadata, InvoiceState
from invoice_manager.repository import InvoiceRepository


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
    result = repo.register_file(original_name=name, relative_path=path.relative_to(root),
                                sha256=sha256(data).hexdigest(), mime_type="application/pdf", source="test")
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
    output = service.output_dir / "batch-recoverable.pdf"
    doc = pymupdf.open(); doc.new_page(); doc.save(output); doc.close()
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,?,?)",
                   ("now", "recoverable", "batch_artifact_prepared", "success", sha256(output.read_bytes()).hexdigest()))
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
    multi_bytes = path.read_bytes()
    with sqlite3.connect(repo.db_path) as db:
        db.execute("UPDATE invoices SET sha256=? WHERE id=?", (sha256(multi_bytes).hexdigest(), invoice.id))
    with pytest.raises(ValueError):
        service.generate([invoice.id], {}, "multi-no-choice")
    # No mutation after rejected layout choice.
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    batch1 = service.generate([invoice.id], {path: "all"}, "multi-all")
    assert batch1.page_count == 1
    assert batch1.output_path.exists()


def _write_pdf(target, label="generated"):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((30, 30), label)
    doc.save(target)
    doc.close()


def test_reconcile_rejects_different_valid_pdf_at_reserved_path(tmp_path):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "identity.pdf")
    path = service.output_dir / "batch-identity.pdf"
    _write_pdf(path, "unrelated artifact")
    expected_digest = sha256(b"different expected bytes").hexdigest()
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?,?)",
                   ("identity", "now", str(path), 1, 123, "generating"))
        db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,?,?)",
                   ("now", "identity", "batch_artifact_prepared", "success", expected_digest))
        db.execute("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,?)",
                   ("identity", invoice.id, 0, "generating"))
    result = service.reconcile()
    assert "identity" in result["failed"]
    assert batch_rows(repo)[0][6] == "failed"
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE


def _start_blocked_render(monkeypatch, service):
    entered, release = Event(), Event()
    calls = []
    def render(items, target, **kwargs):
        calls.append(target)
        entered.set()
        assert release.wait(5)
        _write_pdf(target)
        return sum(item.metadata.amount_cents for item in items)
    monkeypatch.setattr("invoice_manager.batches.render_batch", render)
    return entered, release, calls


def test_same_request_retry_does_not_reconcile_live_render(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "retry.pdf")
    entered, release, calls = _start_blocked_render(monkeypatch, service)
    outcome = []
    worker = Thread(target=lambda: outcome.append(service.generate([invoice.id], {}, "live-request")))
    worker.start()
    assert entered.wait(5)
    retry = service.generate([invoice.id], {}, "live-request")
    assert retry.state == "generating"
    assert len(calls) == 1
    release.set(); worker.join(5)
    assert not worker.is_alive()
    assert outcome[0].state == "generated"


def test_overlapping_invoice_reservation_blocks_second_pdf(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "overlap.pdf")
    entered, release, calls = _start_blocked_render(monkeypatch, service)
    outcome = []
    worker = Thread(target=lambda: outcome.append(service.generate([invoice.id], {}, "first-request")))
    worker.start()
    assert entered.wait(5)
    with pytest.raises(ValueError, match="reserved"):
        service.generate([invoice.id], {}, "second-request")
    assert len(calls) == 1
    release.set(); worker.join(5)
    assert not worker.is_alive()
    assert outcome[0].state == "generated"
    assert len(list(service.output_dir.glob("batch-*.pdf"))) == 1


def test_metadata_correction_is_blocked_while_rendering(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "freeze.pdf", 321)
    entered, release, _ = _start_blocked_render(monkeypatch, service)
    outcome = []
    worker = Thread(target=lambda: outcome.append(service.generate([invoice.id], {}, "metadata-request")))
    worker.start()
    assert entered.wait(5)
    with pytest.raises(ValueError, match="reserved"):
        repo.confirm_metadata(invoice.id, InvoiceMetadata("corrected", "2026-01-02", "Seller", 999))
    release.set(); worker.join(5)
    assert not worker.is_alive()
    assert outcome[0].total_cents == 321
    assert repo.get(invoice.id).metadata.amount_cents == 321


def test_reconcile_page_count_and_digest_come_from_same_file_bytes(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "racing.pdf")
    output = service.output_dir / "batch-racing.pdf"
    _write_pdf(output, "committed artifact")
    committed_bytes = output.read_bytes()
    decoy = pymupdf.open()
    decoy.new_page()
    decoy.new_page()
    decoy_bytes = decoy.tobytes()
    decoy.close()
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?,?)",
                   ("racing", "now", str(output), 1, 123, "generating"))
        db.execute("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,?)",
                   ("racing", invoice.id, 0, "generating"))
        db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,?,?)",
                   ("now", "racing", "batch_artifact_prepared", "success", sha256(committed_bytes).hexdigest()))
    original_open = pymupdf.open
    injected = False
    def replace_during_first_read(*args, **kwargs):
        nonlocal injected
        if args and args[0] == output and not injected:
            injected = True
            return original_open(stream=decoy_bytes, filetype="pdf")
        return original_open(*args, **kwargs)
    monkeypatch.setattr(pymupdf, "open", replace_during_first_read)
    service.reconcile()
    with sqlite3.connect(repo.db_path) as db:
        state, page_count = db.execute("SELECT state,page_count FROM batches WHERE id='racing'").fetchone()
    assert state == "generated"
    assert page_count == 1


def test_generation_rejects_replaced_published_pdf_before_ledger_commit(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "publish-race.pdf")
    decoy = pymupdf.open()
    decoy.new_page()
    decoy.new_page()
    replacement = decoy.tobytes()
    decoy.close()
    real_link = os.link
    def publish_then_replace(source, destination):
        real_link(source, destination)
        if Path(destination).name.startswith("batch-"):
            Path(destination).write_bytes(replacement)
    monkeypatch.setattr("invoice_manager.batches.os.link", publish_then_replace)
    with pytest.raises(ValueError, match="artifact"):
        service.generate([invoice.id], {}, "publish-race")
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    assert batch_rows(repo)[0][6] == "failed"


def test_generation_rechecks_published_identity_inside_completion(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "complete-race.pdf")
    decoy = pymupdf.open()
    decoy.new_page()
    decoy.new_page()
    replacement = decoy.tobytes()
    decoy.close()
    original_complete = service._complete
    output = service.output_dir / "batch-complete-race.pdf"
    def replace_before_completion(batch_id, page_count, artifact_digest):
        output.write_bytes(replacement)
        return original_complete(batch_id, page_count, artifact_digest)
    monkeypatch.setattr(service, "_complete", replace_before_completion)
    with pytest.raises(ValueError, match="artifact"):
        service.generate([invoice.id], {}, "complete-race")
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    assert batch_rows(repo)[0][6] != "generated"


def test_generation_uses_one_temp_snapshot_for_validation_and_hash(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "temp-race.pdf")
    decoy = pymupdf.open(); decoy.new_page(); decoy.new_page()
    replacement = decoy.tobytes(); decoy.close()
    original_digest = service._file_digest
    def replace_before_temp_hash(path):
        if path.suffix == ".pdf" and path.name.startswith("."):
            Path(path).write_bytes(replacement)
        return original_digest(path)
    monkeypatch.setattr(service, "_file_digest", replace_before_temp_hash)
    batch = service.generate([invoice.id], {}, "temp-race")
    with pymupdf.open(batch.output_path) as pdf:
        assert pdf.page_count == 1
    assert batch.state == "generated"


def test_generation_compensates_when_final_path_changes_after_digest_read(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "commit-window.pdf")
    decoy = pymupdf.open(); decoy.new_page(); decoy.new_page()
    replacement = decoy.tobytes(); decoy.close()
    original_digest = service._file_digest
    output = service.output_dir / "batch-commit-window.pdf"
    injected = False
    def replace_after_identity_read(path):
        nonlocal injected
        digest = original_digest(path)
        if Path(path) == output and not injected:
            injected = True
            output.write_bytes(replacement)
        return digest
    monkeypatch.setattr(service, "_file_digest", replace_after_identity_read)
    with pytest.raises(ValueError, match="artifact"):
        service.generate([invoice.id], {}, "commit-window")
    assert batch_rows(repo)[0][6] != "generated"
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE


def test_reconcile_rechecks_row_after_concurrent_terminal_completion(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "reconcile-race.pdf")
    output = service.output_dir / "batch-reconcile-race.pdf"
    _write_pdf(output)
    with sqlite3.connect(repo.db_path) as db:
        db.execute("INSERT INTO batches(id,created_at,output_path,invoice_count,total_cents,state) VALUES(?,?,?,?,?,?)",
                   ("reconcile-race", "now", str(output), 1, 123, "generating"))
        db.execute("INSERT INTO batch_items(batch_id,invoice_id,position,state) VALUES(?,?,?,?)",
                   ("reconcile-race", invoice.id, 0, "generating"))
        db.execute("INSERT INTO events(occurred_at,batch_id,action,result,details) VALUES(?,?,?,?,?)",
                   ("now", "reconcile-race", "batch_artifact_prepared", "success", sha256(output.read_bytes()).hexdigest()))
    def concurrently_confirmed(batch_id, page_count, artifact_digest):
        with sqlite3.connect(repo.db_path) as db:
            db.execute("UPDATE batches SET state='confirmed' WHERE id=?", (batch_id,))
        return False
    monkeypatch.setattr(service, "_complete", concurrently_confirmed)
    result = service.reconcile()
    assert "reconcile-race" not in result["failed"]
    assert batch_rows(repo)[0][6] == "confirmed"


def test_same_request_retry_waits_for_post_commit_validation(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "retry-window.pdf")
    digest_read, release = Event(), Event()
    original_digest = service._file_digest
    calls = 0
    def pause_post_commit_digest(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            digest_read.set()
            assert release.wait(5)
        return original_digest(path)
    monkeypatch.setattr(service, "_file_digest", pause_post_commit_digest)
    generated = []
    first = Thread(target=lambda: generated.append(service.generate([invoice.id], {}, "retry-window")))
    first.start()
    assert digest_read.wait(5)
    retries = []
    second = Thread(target=lambda: retries.append(service.generate([], {}, "retry-window")))
    second.start()
    second.join(0.1)
    assert second.is_alive()
    release.set()
    first.join(5); second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert generated[0].state == retries[0].state == "generated"


def test_post_commit_permission_error_compensates_and_audits(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "permission-race.pdf")
    original_digest = service._file_digest
    calls = 0
    def fail_post_commit_read(path):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise PermissionError("file temporarily unavailable")
        return original_digest(path)
    monkeypatch.setattr(service, "_file_digest", fail_post_commit_read)
    # The first read is the source-integrity check; the second is the post-commit read.
    with pytest.raises(ValueError, match="artifact"):
        service.generate([invoice.id], {}, "permission-race")
    assert repo.get(invoice.id).state == InvoiceState.REIMBURSABLE
    assert batch_rows(repo)[0][6] == "failed"
    with sqlite3.connect(repo.db_path) as db:
        actions = [row[0] for row in db.execute("SELECT action FROM events WHERE batch_id=?", ("permission-race",))]
    assert "batch_generated" in actions
    assert "batch_generation_compensated" in actions


def test_generation_revalidates_source_before_render(tmp_path, monkeypatch):
    repo, service = make_service(tmp_path)
    root = tmp_path / "root"
    invoice = add_invoice(repo, root, "swapped-source.pdf")
    source = root / "src" / "swapped-source.pdf"
    original_bytes = source.read_bytes()
    decoy = pymupdf.open(); decoy.new_page()
    decoy_page = decoy[0]; decoy_page.insert_text((40, 40), "REPLACED SOURCE")
    replacement = decoy.tobytes(); decoy.close()
    original_render = __import__("invoice_manager.layout", fromlist=["render_batch"]).render_batch
    def render_after_source_swap(items, target, **kwargs):
        source.write_bytes(replacement)
        return original_render(items, target, **kwargs)
    monkeypatch.setattr("invoice_manager.batches.render_batch", render_after_source_swap)
    batch = service.generate([invoice.id], {}, "source-swap-request")
    with pymupdf.open(batch.output_path) as pdf:
        text = "".join(page.get_text() for page in pdf)
    assert "swapped-source.pdf" in text
    assert "REPLACED SOURCE" not in text
    source.write_bytes(original_bytes)


def test_confirm_rejects_replaced_output(tmp_path):
    repo, service = make_service(tmp_path)
    invoice = add_invoice(repo, tmp_path / "root", "confirm-integrity.pdf")
    batch = service.generate([invoice.id], {}, "confirm-integrity-request")
    assert repo.get(invoice.id).state == InvoiceState.PENDING_REIMBURSEMENT
    decoy = pymupdf.open(); decoy.new_page(); decoy.new_page()
    batch.output_path.write_bytes(decoy.tobytes()); decoy.close()
    with pytest.raises(ValueError, match="no longer matches"):
        service.confirm(batch.id)
    assert repo.get(invoice.id).state == InvoiceState.PENDING_REIMBURSEMENT
    assert batch_rows(repo)[0][6] == "generated"
