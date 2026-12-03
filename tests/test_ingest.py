from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
import re
import subprocess
from threading import Barrier, Event

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

from invoice_manager.config import initialize_root, preview_root
from invoice_manager.models import InvoiceMetadata, InvoiceState
from invoice_manager.repository import InvoiceRepository


def png(color='red', fmt='PNG'):
    output = BytesIO()
    Image.new('RGB', (4, 4), color).save(output, format=fmt)
    return output.getvalue()


def pdf(*lines):
    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject({
            NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica'),
        })})
    })
    stream = DecodedStreamObject()
    stream.set_data(('BT /F1 12 Tf 20 280 Td 16 TL ' +
                     ' T* '.join(f'({line}) Tj' for line in lines) + ' ET').encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / 'root'
    config = initialize_root(root, [], preview=preview_root(root)).config
    return config, InvoiceRepository(config.db_path)


def service(ledger, **kwargs):
    from invoice_manager.ingest import InvoiceIngestor

    return InvoiceIngestor(*ledger, **kwargs)


def test_upload_and_discovery_race_deduplicate_by_hash(ledger, tmp_path):
    config, repo = ledger
    raw = png()
    staged, dropped = tmp_path / 'staged.png', config.root_dir / 'renamed.png'
    staged.write_bytes(raw)
    dropped.write_bytes(raw)
    events = []
    intake = service(ledger, on_change=events.append, settle_seconds=0)
    barrier = Barrier(2)

    def run(action):
        barrier.wait(timeout=5)
        return action()

    with ThreadPoolExecutor(2) as pool:
        upload = pool.submit(run, lambda: intake.ingest(staged, 'upload'))
        discovery = pool.submit(run, intake.rescan)
        uploaded = upload.result(timeout=5)
        scanned = discovery.result(timeout=5)
    assert not scanned.issues
    [invoice] = repo.list()
    assert sum(result.created for result in (uploaded, *scanned.registrations)) == 1
    assert all(result.invoice.id == invoice.id for result in (uploaded, *scanned.registrations))
    assert (config.root_dir / invoice.relative_path).read_bytes() == raw
    assert staged.read_bytes() == dropped.read_bytes() == raw
    assert len(list(config.originals_dir.iterdir())) == (invoice.source == 'upload')
    assert [event.invoice_id for event in events] == [invoice.id]


def test_upload_keeps_unique_names_and_does_not_replace_registered_path(ledger, tmp_path):
    config, _ = ledger
    intake = service(ledger)
    staged = tmp_path / 'invoice.jpg'
    staged.write_bytes(png(fmt='JPEG'))
    first = intake.ingest(staged, 'upload')
    renamed = staged.rename(tmp_path / 'different.jpeg')
    assert intake.ingest(renamed, 'upload').invoice.relative_path == first.invoice.relative_path
    staged.write_bytes(png('blue', 'JPEG'))
    second = intake.ingest(staged, 'upload')
    assert first.invoice.original_name == second.invoice.original_name == 'invoice.jpg'
    assert first.invoice.relative_path.name == 'invoice.jpg'
    assert first.invoice.relative_path != second.invoice.relative_path
    assert re.fullmatch(r'invoice-\d{8}-\d{6}(?:-\d+)?\.jpg', second.invoice.relative_path.name)
    assert (config.root_dir / first.invoice.relative_path).read_bytes() == renamed.read_bytes()


@pytest.mark.parametrize(('name', 'payload', 'limit'), [
    ('fake.pdf', b'%PDF-1.4 broken', 1024),
    ('fake.jpg', png(), 1024),
    ('short.png', png()[:25], 1024),
    ('big.png', png(), 16),
    ('invoice.exe', png(), 1024),
])
def test_rejects_invalid_upload_without_copy_or_record(ledger, tmp_path, name, payload, limit):
    config, repo = ledger
    source = tmp_path / name
    source.write_bytes(payload)
    with pytest.raises(ValueError):
        service(ledger, max_bytes=limit).ingest(source, 'upload')
    assert source.read_bytes() == payload
    assert not repo.list()
    assert not list(config.originals_dir.iterdir())


def test_external_path_must_be_inside_root_and_not_a_link(ledger, tmp_path):
    config, repo = ledger
    intake = service(ledger)
    other = tmp_path / 'root-other'
    other.mkdir()
    outside = other / 'outside.png'
    outside.write_bytes(png())
    for path in (outside, '../root-other/outside.png'):
        with pytest.raises(ValueError):
            intake.ingest(path, 'external')
    link = config.root_dir / 'linked-directory'
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(link), str(other)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError):
        intake.ingest(link / outside.name, 'external')
    assert not intake.rescan().registrations
    assert not repo.list()


def test_upload_rejects_reparse_destination(ledger, tmp_path):
    config, repo = ledger
    outside = tmp_path / 'outside'
    outside.mkdir()
    staged = tmp_path / 'staged.png'
    staged.write_bytes(png())
    config.originals_dir.rmdir()
    if os.name == 'nt':
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(config.originals_dir), str(outside)],
                       check=True, capture_output=True)
    else:
        config.originals_dir.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        service(ledger).ingest(staged, 'upload')
    assert not list(outside.iterdir())
    assert not repo.list()


def test_scan_excludes_generated_sample_and_temporary_files(ledger):
    config, repo = ledger
    (config.root_dir / 'nested' / 'temp').mkdir(parents=True)
    dropped = config.originals_dir / 'invoice.pdf'
    dropped.write_bytes(pdf('real invoice'))
    for folder, name in [(config.root_dir, '发票打印样例.pdf'),
                         (config.root_dir / 'nested', '发票打印样例.pdf'),
                         (config.data_dir, 'data.pdf'),
                         (config.batches_dir, 'generated.pdf'),
                         (config.root_dir / 'nested' / 'temp', 'temporary.pdf')]:
        (folder / name).write_bytes(pdf(name.encode('ascii', 'ignore').decode()))
    intake = service(ledger, settle_seconds=0)
    intake.rescan()
    [invoice] = repo.list()
    assert invoice.relative_path == dropped.relative_to(config.root_dir)


def test_monitor_waits_for_unchanged_file_and_restart_recovers(ledger):
    from invoice_manager.ingest import DirectoryMonitor

    config, repo = ledger
    now = [1.0]
    events = []
    ready = Event()

    def notify(event):
        events.append(event)
        ready.set()

    partial = config.root_dir / 'copy.pdf'
    content = pdf('invoice copied slowly')
    monitor = DirectoryMonitor(service(ledger, on_change=notify, settle_seconds=1,
                                       clock=lambda: now[0]))
    partial.write_bytes(content[:30])
    monitor.rescan()
    now[0] += 0.75
    partial.write_bytes(content)
    monitor.rescan()
    now[0] += 0.5
    monitor.rescan()
    assert not repo.list()
    now[0] += 0.5
    monitor.rescan()
    assert [item.original_name for item in repo.list()] == ['copy.pdf']
    assert monitor.health.last_scan_at is not None
    (config.root_dir / 'offline.png').write_bytes(png())
    restarted = DirectoryMonitor(service(ledger, on_change=notify, settle_seconds=0),
                                 poll_interval=0.01)
    ready.clear()
    restarted.start()
    try:
        assert ready.wait(5)
        assert restarted.health.running
    finally:
        restarted.stop()
    assert not restarted.health.running
    assert {row.original_name for row in repo.list()} == {'copy.pdf', 'offline.png'}
    assert len(events) == 2


def test_rescan_reports_missing_original_without_removing_ledger_row(ledger):
    from invoice_manager.ingest import DirectoryMonitor

    config, repo = ledger
    intake = service(ledger, settle_seconds=0)
    original = config.root_dir / 'invoice.png'
    original.write_bytes(png())
    invoice = intake.ingest(original, 'external').invoice
    original.unlink()
    monitor = DirectoryMonitor(intake)
    scan = monitor.rescan()
    assert [issue.relative_path for issue in scan.issues] == [invoice.relative_path]
    assert monitor.health.issue_count == 1
    assert repo.list() == [invoice]


def test_text_candidates_require_confirmation_and_same_number_only_warns(ledger):
    config, repo = ledger
    intake = service(ledger, settle_seconds=0)
    lines = ('Invoice Number: 12345678', 'Issue Date: 2026-11-29',
             'Seller: Example Company', 'Total with Tax: 123.45')
    first, second = (config.root_dir / name for name in ('first.pdf', 'second.pdf'))
    first.write_bytes(pdf(*lines))
    second.write_bytes(pdf(*lines, 'different content'))
    first_result = intake.ingest(first, 'external')
    second_result = intake.ingest(second, 'external')
    a, b = first_result.invoice, second_result.invoice
    assert a.id != b.id
    assert a.state == b.state == InvoiceState.PENDING_REVIEW
    assert a.metadata == InvoiceMetadata('12345678', '2026-11-29', 'Example Company',
                                         12345, recognition_source='pdf_text')
    assert second_result.possible_duplicate_ids == (a.id,)
    with pytest.raises(ValueError):
        intake.confirm_metadata(a.id, InvoiceMetadata(invoice_number='12345678'))
    assert repo.get(a.id).state == InvoiceState.PENDING_REVIEW
    assert intake.confirm_metadata(a.id, a.metadata).state == InvoiceState.REIMBURSABLE
    assert repo.get(b.id).state == InvoiceState.PENDING_REVIEW


def test_ambiguous_or_unreadable_fields_are_left_empty(ledger):
    config, _ = ledger
    source = config.root_dir / 'ambiguous.pdf'
    source.write_bytes(pdf('Invoice Number: 12345678', 'Invoice Number: 87654321',
                           'Issue Date: 2026-02-30', 'Total with Tax: 123.456'))
    assert service(ledger, settle_seconds=0).ingest(source, 'external').invoice.metadata == InvoiceMetadata()


def test_upload_is_classified_into_a_seller_folder(ledger, tmp_path):
    config, _ = ledger
    (config.data_dir / "分类规则.json").write_text('{"Example": "brand"}', encoding="utf-8")
    staged = tmp_path / "classified.pdf"
    staged.write_bytes(pdf("Seller: Example Company"))
    result = service(ledger, settle_seconds=0).ingest(staged, "upload")
    assert result.invoice.relative_path.parts[0] == "brand"
    assert (config.root_dir / result.invoice.relative_path).is_file()


def test_upload_without_matching_rule_uses_seller_folder(ledger, tmp_path):
    config, _ = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    staged = tmp_path / "plain.pdf"
    staged.write_bytes(pdf("Seller: Plain Ltd"))
    result = service(ledger, settle_seconds=0).ingest(staged, "upload")
    assert result.invoice.relative_path.parts[0] == "Plain Ltd"


def test_upload_keeps_the_original_filename(ledger, tmp_path):
    config, _ = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    staged = tmp_path / "my invoice.pdf"
    staged.write_bytes(pdf("Seller: Name Ltd"))
    result = service(ledger, settle_seconds=0).ingest(staged, "upload")
    assert result.invoice.relative_path.name == "my invoice.pdf"
    assert (config.root_dir / result.invoice.relative_path).is_file()


def test_upload_stamps_a_colliding_filename(ledger, tmp_path):
    config, _ = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    first = tmp_path / "first" / "invoice.pdf"
    second = tmp_path / "second" / "invoice.pdf"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(pdf("Seller: Same Ltd"))
    second.write_bytes(pdf("Seller: Same Ltd", "different content"))
    intake = service(ledger, settle_seconds=0)
    first_invoice = intake.ingest(first, "upload").invoice
    second_invoice = intake.ingest(second, "upload").invoice
    assert first_invoice.relative_path.name == "invoice.pdf"
    assert re.fullmatch(r"invoice-\d{8}-\d{6}(?:-\d+)?\.pdf", second_invoice.relative_path.name)
    assert second_invoice.relative_path.parent == first_invoice.relative_path.parent


def test_rescan_follows_a_moved_original(ledger):
    config, repo = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    source = config.root_dir / "invoice.pdf"
    source.write_bytes(pdf("Seller: Moved Ltd"))
    intake = service(ledger, settle_seconds=0)
    intake.rescan()
    invoice = repo.list()[0]
    target = config.root_dir / "苹果礼品卡" / "invoice.pdf"
    target.parent.mkdir()
    source.replace(target)
    scan = intake.rescan()
    assert not scan.issues
    assert repo.get(invoice.id).relative_path == target.relative_to(config.root_dir)
    assert (config.root_dir / repo.get(invoice.id).relative_path).is_file()


def test_reupload_restores_a_missing_original(ledger, tmp_path):
    config, _ = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    intake = service(ledger, settle_seconds=0)
    staged = tmp_path / "restore.pdf"
    staged.write_bytes(pdf("Seller: Restore Ltd"))
    first = intake.ingest(staged, "upload").invoice
    (config.root_dir / first.relative_path).unlink()
    again = tmp_path / "restore-again.pdf"
    again.write_bytes(pdf("Seller: Restore Ltd"))
    restored = intake.ingest(again, "upload")
    assert restored.created is False
    path = config.root_dir / restored.invoice.relative_path
    assert path.is_file()
    assert path.read_bytes() == again.read_bytes()


def test_relocate_updates_ledger_path_for_a_moved_original(ledger, tmp_path):
    config, repo = ledger
    (config.data_dir / "分类规则.json").write_text("{}", encoding="utf-8")
    staged = tmp_path / "moved.pdf"
    staged.write_bytes(pdf("Seller: Move Ltd"))
    invoice = service(ledger, settle_seconds=0).ingest(staged, "upload").invoice
    original = config.root_dir / invoice.relative_path
    target = config.root_dir / "brand" / original.name
    target.parent.mkdir()
    original.replace(target)
    updated = repo.relocate(invoice.id, target.relative_to(config.root_dir))
    assert updated.relative_path == target.relative_to(config.root_dir)
    assert repo.get(invoice.id).relative_path == target.relative_to(config.root_dir)
