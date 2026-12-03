import asyncio
import os
from pathlib import Path
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from invoice_manager import api
from invoice_manager.config import AppConfig
from invoice_manager.ingest import DirectoryMonitor, InvoiceIngestor, MAX_FILE_BYTES
from test_api import auth_headers, make_pdf
from test_runtime_lock import try_lock


def setup_preview(client, root):
    result = client.post('/api/setup/preview', headers=auth_headers(client), json={'root_dir': str(root)})
    assert result.status_code == 200, result.text
    return {'preview_id': result.json()['preview_id']}


def setup_confirm(client, payload):
    return client.post('/api/setup/confirm', headers=auth_headers(client), json=payload)


@pytest.fixture
def active(tmp_path):
    config_path = tmp_path / 'config.json'
    old = AppConfig(tmp_path / 'old')
    old.root_dir.mkdir()
    (old.root_dir / 'first.pdf').write_bytes(make_pdf())
    with TestClient(api.create_app(config_path)) as client:
        assert setup_confirm(client, setup_preview(client, old.root_dir)).status_code == 200
        yield client, old, config_path


def assert_active(client, config, config_path):
    health = client.get('/api/health').json()
    assert health['root_dir'] == str(config.root_dir)
    assert health['monitor_running'] is True
    assert AppConfig.load(config_path) == config
    assert try_lock(config).returncode == 11


def test_setup_conflict_precedes_target_initialization(active, tmp_path):
    client, old, config_path = active
    target = AppConfig(tmp_path / 'locked')
    target.data_dir.mkdir(parents=True)  # Existing lock location; no ledger or managed files.
    script = '''from pathlib import Path
import sys
from invoice_manager.config import AppConfig
from invoice_manager.runtime_lock import ledger_lock
with ledger_lock(AppConfig(Path(sys.argv[1]))):
    print("ready", flush=True)
    sys.stdin.readline()
'''
    with subprocess.Popen(
        [sys.executable, '-B', '-c', script, str(target.root_dir)],
        env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        try:
            assert process.stdout.readline().strip() == 'ready'
            before = set(target.root_dir.rglob('*'))
            response = setup_confirm(client, setup_preview(client, target.root_dir))
            assert response.status_code == 409, response.text
            assert set(target.root_dir.rglob('*')) == before
            assert_active(client, old, config_path)
        finally:
            process.communicate('\n', timeout=10)


@pytest.mark.parametrize('operation', ['save', 'ingest', 'rescan'])
def test_setup_change_failure_preserves_active_ledger(active, tmp_path, monkeypatch, operation):
    client, old, config_path = active
    target = AppConfig(tmp_path / 'target')
    target.root_dir.mkdir()
    (target.root_dir / 'second.pdf').write_bytes(make_pdf('candidate'))
    old_bytes = config_path.read_bytes()
    if operation == 'save':
        def fail_save(config, path):
            raise OSError('simulated config save failure')
        monkeypatch.setattr(AppConfig, 'save', fail_save)
    elif operation == 'ingest':
        ingest = InvoiceIngestor.ingest
        def fail_ingest(self, path, *args, **kwargs):
            if path.parent == target.root_dir:
                raise OSError('simulated ingest failure')
            return ingest(self, path, *args, **kwargs)
        monkeypatch.setattr(InvoiceIngestor, 'ingest', fail_ingest)
    else:
        rescan = DirectoryMonitor.rescan
        def fail_rescan(self):
            if self.ingestor.config.root_dir == target.root_dir:
                raise OSError('simulated scan failure')
            return rescan(self)
        monkeypatch.setattr(DirectoryMonitor, 'rescan', fail_rescan)
    assert setup_confirm(client, setup_preview(client, target.root_dir)).status_code == 422
    assert_active(client, old, config_path)
    assert config_path.read_bytes() == old_bytes
    assert try_lock(target).returncode == 0
    assert client.get('/api/invoices').json()['items'][0]['original_name'] == 'first.pdf'


def test_setup_change_holds_both_locks_until_commit(active, tmp_path, monkeypatch):
    client, old, config_path = active
    monitor = client.app.state.invoice_manager['monitor']
    target = AppConfig(tmp_path / 'new-parent' / 'new-ledger')
    save = AppConfig.save
    def check_handoff(config, path):
        assert AppConfig.load(config_path) == old
        assert try_lock(old).returncode == 11
        assert try_lock(target).returncode == 11
        assert monitor.health.running
        save(config, path)
    monkeypatch.setattr(AppConfig, 'save', check_handoff)
    response = setup_confirm(client, setup_preview(client, target.root_dir))
    assert response.status_code == 200, response.text
    assert not monitor.health.running
    assert try_lock(old).returncode == 0
    assert_active(client, target, config_path)
    assert client.get('/api/invoices').json()['items'] == []


def test_setup_same_root_keeps_existing_monitor(active, monkeypatch):
    client, old, config_path = active
    monitor = client.app.state.invoice_manager['monitor']
    def fail_start(self):
        pytest.fail('same-root confirmation must not start another monitor')
    monkeypatch.setattr(DirectoryMonitor, 'start', fail_start)
    assert setup_confirm(client, setup_preview(client, old.root_dir)).status_code == 200
    assert client.app.state.invoice_manager['monitor'] is monitor
    assert_active(client, old, config_path)


def review_invoice(client, invoice_id, amount=1234):
    result = client.patch(f'/api/invoices/{invoice_id}', headers=auth_headers(client), json={
        'invoice_number': '00001234', 'issue_date': '2026-12-01', 'seller': 'Example Ltd',
        'amount_cents': amount,
    })
    assert result.status_code == 200, result.text
    return result.json()['invoice']


def preview_batch(client, ids):
    result = client.post('/api/batches/preview', headers=auth_headers(client), json={'invoice_ids': ids})
    assert result.status_code == 200, result.text
    return result.json()


def generation(client, ids, preview, *, request_id='review_test'):
    body = {'invoice_ids': ids, 'request_id': request_id}
    if preview is not None:
        body['preview_id'] = preview.get('preview_id', 'missing-preview-id')
    return client.post('/api/batches', headers=auth_headers(client), json=body)


@pytest.fixture
def eligible(active):
    client, config, _ = active
    invoice_id = client.get('/api/invoices').json()['items'][0]['id']
    return client, config, review_invoice(client, invoice_id)


def assert_no_batches(client):
    assert client.get('/api/batches').json()['items'] == []


def test_batch_generation_requires_server_preview(eligible):
    client, _, invoice = eligible
    assert generation(client, [invoice['id']], None).status_code in (409, 422)
    assert_no_batches(client)


def test_batch_generation_rejects_stale_metadata(eligible):
    client, _, invoice = eligible
    ids = [invoice['id']]
    preview = preview_batch(client, ids)
    assert preview['total_cents'] == 1234
    review_invoice(client, ids[0], amount=4321)
    assert generation(client, ids, preview).status_code == 409
    assert_no_batches(client)


def test_batch_generation_rejects_expired_preview(eligible, monkeypatch):
    client, _, invoice = eligible
    clock = [1.0]
    monkeypatch.setattr(api, 'monotonic', lambda: clock[0], raising=False)
    ids = [invoice['id']]
    preview = preview_batch(client, ids)
    clock[0] += 3600
    assert generation(client, ids, preview).status_code == 409
    assert_no_batches(client)


def test_batch_generation_uses_preview_only_once(eligible):
    client, _, invoice = eligible
    ids = [invoice['id']]
    preview = preview_batch(client, ids)
    made = generation(client, ids, preview)
    assert made.status_code == 201, made.text
    assert generation(client, ids, preview).status_code == 409
    assert len(client.get('/api/batches').json()['items']) == 1


def test_batch_generation_binds_exact_ordered_ids(eligible):
    client, _, invoice = eligible
    second = client.post('/api/uploads', headers=auth_headers(client), files={
        'file': ('second.pdf', make_pdf('second file'), 'application/pdf'),
    })
    assert second.status_code == 201, second.text
    second_id = review_invoice(client, second.json()['invoice']['id'])['id']
    ids = [invoice['id'], second_id]
    preview = preview_batch(client, ids)
    assert generation(client, ids[::-1], preview).status_code == 409
    assert_no_batches(client)
    assert generation(client, [ids[0], ids[0]], preview).status_code in (409, 422)
    assert_no_batches(client)


def test_batch_checks_registered_source_bytes_twice(eligible):
    client, config, invoice = eligible
    ids = [invoice['id']]
    path = config.root_dir / invoice['relative_path']
    preview = preview_batch(client, ids)
    path.write_bytes(make_pdf('different bytes'))
    rejected_preview = client.post('/api/batches/preview', headers=auth_headers(client), json={'invoice_ids': ids})
    assert rejected_preview.status_code == 409
    assert generation(client, ids, preview).status_code == 409
    assert_no_batches(client)


@pytest.mark.parametrize('header', ['Origin', 'X-Invoice-Token'])
def test_upload_denies_unauthorized_before_form_parse(active, monkeypatch, header):
    client, _, _ = active
    headers = auth_headers(client)
    headers.pop(header)
    calls = observe_form_calls(monkeypatch)
    response = client.post('/api/uploads', headers=headers, files={'file': ('local.pdf', b'body')})
    assert response.status_code == 403
    assert calls == []


def observe_form_calls(monkeypatch):
    original = Request.form
    calls = []

    def parse(request, *args, **kwargs):
        calls.append(request.url.path)
        return original(request, *args, **kwargs)

    monkeypatch.setattr(Request, 'form', parse)
    return calls


@pytest.mark.parametrize('length', ['oversize', None, '12'])
def test_upload_rejects_oversize_before_form_parse(active, monkeypatch, length):
    client, _, _ = active
    calls = observe_form_calls(monkeypatch)
    headers = {**auth_headers(client), 'Content-Type': 'multipart/form-data; boundary=example'}
    cap = MAX_FILE_BYTES + 64 * 1024
    if length is not None:
        headers['Content-Length'] = str(cap + 1) if length == 'oversize' else length
    scope = {
        'type': 'http', 'method': 'POST', 'scheme': 'http', 'path': '/api/uploads',
        'root_path': '', 'query_string': b'', 'headers': [(b'host', b'localhost'), *(
            (key.lower().encode(), value.replace('testserver', 'localhost').encode())
            for key, value in headers.items()
        )], 'client': ('127.0.0.1', 1234), 'server': ('localhost', 80),
    }
    count = 0
    chunk = b'a' * (64 * 1024)
    async def receive():
        nonlocal count
        count += 1
        assert count <= cap // len(chunk) + 1, 'read past the first overflowing chunk'
        return {'type': 'http.request', 'body': chunk, 'more_body': count <= cap // len(chunk)}
    status = []
    async def send(message):
        if message['type'] == 'http.response.start':
            status.append(message['status'])
    asyncio.run(client.app(scope, receive, send))
    assert status == [413]
    assert calls == []
    assert count == (0 if length == 'oversize' else cap // len(chunk) + 1)


def test_upload_still_enforces_exact_file_limit(active):
    client, _, _ = active
    response = client.post('/api/uploads', headers=auth_headers(client), files={
        'file': ('large.pdf', b'x' * (MAX_FILE_BYTES + 1), 'application/pdf'),
    })
    assert response.status_code == 413


def test_testserver_host_only_permitted_from_test_transport(tmp_path):
    app = api.create_app(tmp_path / 'config.json')
    assert TestClient(app).get('/api/session-token').status_code == 200
    async def outside(scope, receive, send):
        return await app({**scope, 'client': ('192.0.2.10', 1234)}, receive, send)
    assert TestClient(outside).get('/api/session-token').status_code == 400
