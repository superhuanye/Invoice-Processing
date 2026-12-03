from io import BytesIO

import pymupdf
from openpyxl import load_workbook
from fastapi.testclient import TestClient

from invoice_manager.api import create_app


def make_pdf(text="Invoice Number: 00001234\nIssue Date: 2026-12-01\nSeller: Example Ltd\nTotal with Tax: 12.34", pages=1):
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page()
        page.insert_text((40, 50), text)
    data = doc.tobytes()
    doc.close()
    return data


def configured_client(tmp_path, pages=1):
    root = tmp_path / "Invoices"
    root.mkdir()
    (root / "first.pdf").write_bytes(make_pdf("Invoice Number: 00001234\nIssue Date: 2026-12-01\nSeller: First Ltd\nTotal with Tax: 12.34", pages=pages))
    config_path = tmp_path / "app-config.json"
    client = TestClient(create_app(config_path))
    headers = auth_headers(client)
    preview = client.post("/api/setup/preview", headers=headers, json={"root_dir": str(root)})
    assert preview.status_code == 200
    assert len(preview.json()["candidates"]) == 1
    confirmed = client.post("/api/setup/confirm", headers=headers, json={"preview_id": preview.json()["preview_id"]})
    assert confirmed.status_code == 200
    return client, root


def auth_headers(client):
    token = client.get("/api/session-token").json()["token"]
    return {"X-Invoice-Token": token, "Origin": "http://testserver", "X-Requested-With": "InvoiceManager"}


def test_setup_upload_review_preview_batch_download_and_confirm(tmp_path):
    client = TestClient(create_app(tmp_path / "config.json"))
    root = tmp_path / "root"
    root.mkdir()
    (root / "initial.pdf").write_bytes(make_pdf())
    headers = auth_headers(client)
    preview = client.post("/api/setup/preview", headers=headers, json={"root_dir": str(root)}).json()
    assert client.get("/api/health").json()["service"] == "invoice-manager"
    assert client.get("/api/invoices").status_code == 409
    assert client.get("/api/invoices?sort=amount_cents").status_code == 409
    assert client.post("/api/setup/confirm", headers=headers, json={"preview_id": preview["preview_id"]}).status_code == 200
    headers = auth_headers(client)
    assert len(client.get("/api/invoices").json()["items"]) == 1
    uploaded = client.post("/api/uploads", headers=headers, files={"file": ("second.pdf", make_pdf("Invoice Number: 00000999\nIssue Date: 2026-12-02\nSeller: Second Ltd\nTotal with Tax: 18.00"), "application/pdf")})
    assert uploaded.status_code == 201
    invoice = uploaded.json()["invoice"]
    assert invoice["state"] == "pending_review"
    assert invoice["original_name"] == "second.pdf"
    assert client.get(f"/api/invoices/{invoice['id']}/file").status_code == 200
    review = client.patch(f"/api/invoices/{invoice['id']}", headers=headers, json={"invoice_number":"00000999","issue_date":"2026-12-01","seller":"Example Ltd","amount_cents":1234,"tax_cents":66,"notes":"=1+1"})
    assert review.status_code == 200
    assert review.json()["invoice"]["state"] == "reimbursable"
    assert review.json()["invoice"]["total_cents"] == 1300
    assert client.get(f"/api/invoices/{invoice['id']}/events").json()["items"]
    assert client.get("/api/invoices?sort=amount_cents").status_code == 200
    assert client.get("/api/invoices?min_cents=not-cents").status_code == 422
    batch_preview = client.post("/api/batches/preview", headers=headers, json={"invoice_ids":[invoice["id"]]}).json()
    batch = client.post("/api/batches", headers=headers, json={"preview_id":batch_preview["preview_id"],"invoice_ids":[invoice["id"]],"request_id":"testbatch_1","page_choices":{},"page_rotations":{}})
    assert batch.status_code == 201, batch.text
    assert batch.json()["total_cents"] == 1300
    pdf = client.get(f"/api/batches/testbatch_1/pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    from pathlib import Path
    output = Path(batch.json()["output_path"])
    validated_pdf = output.read_bytes()
    output.write_bytes(b"replaced artifact")
    assert client.get("/api/batches/testbatch_1/pdf").status_code == 409
    assert client.post("/api/batches/testbatch_1/confirm", headers=headers).status_code == 409
    output.write_bytes(validated_pdf)
    assert client.get(f"/api/invoices/{invoice['id']}").json()["invoice"]["state"] == "pending_reimbursement"
    confirmed = client.post("/api/batches/testbatch_1/confirm", headers=headers)
    assert confirmed.status_code == 200
    assert client.get(f"/api/invoices/{invoice['id']}").json()["invoice"]["state"] == "reimbursed"
    exported = client.get("/api/export?format=csv")
    assert exported.status_code == 200 and b"00000999" in exported.content and b"'=1+1" in exported.content
    workbook = client.get("/api/export?format=xlsx")
    assert workbook.status_code == 200
    sheet = load_workbook(BytesIO(workbook.content), data_only=False).active
    assert sheet["A3"].value == "00000999" and sheet["A3"].data_type == "s" and sheet["A3"].number_format == "@"
    assert sheet["K3"].value == "'=1+1" and sheet["K3"].data_type == "s"
    notes_only = client.patch(f"/api/invoices/{invoice['id']}", headers=headers, json={"notes": "已报销后可修改备注"})
    assert notes_only.status_code == 200
    assert notes_only.json()["invoice"]["notes"] == "已报销后可修改备注"
    assert notes_only.json()["invoice"]["state"] == "reimbursed"
    assert client.patch(f"/api/invoices/{invoice['id']}", headers=headers, json={"seller": "Changed Ltd"}).status_code == 409
    unchanged = client.get(f"/api/invoices/{invoice['id']}").json()["invoice"]
    assert unchanged["seller"] == "Example Ltd"
    assert unchanged["amount_cents"] == 1234
    assert unchanged["notes"] == "已报销后可修改备注"


def test_reveal_opens_the_invoice_folder(tmp_path, monkeypatch):
    from invoice_manager import api as api_module

    client, root = configured_client(tmp_path)
    headers = auth_headers(client)
    invoice = client.get("/api/invoices").json()["items"][0]
    calls = []
    monkeypatch.setattr(api_module, "_reveal_in_explorer", lambda path: calls.append(path))
    response = client.post(f"/api/invoices/{invoice['id']}/reveal", headers=headers, json={})
    assert response.status_code == 200
    assert response.json()["revealed"] == invoice["relative_path"]
    assert calls == [root / invoice["relative_path"]]
    assert client.post(f"/api/invoices/{invoice['id']}/reveal", json={}).status_code == 403


def test_list_reports_a_missing_original(tmp_path):
    client, root = configured_client(tmp_path)
    item = client.get("/api/invoices").json()["items"][0]
    assert item["file_available"] is True
    (root / item["relative_path"]).unlink()
    assert client.get("/api/invoices").json()["items"][0]["file_available"] is False


def test_writes_reject_cross_origin_and_untrusted_host(tmp_path):
    client, _ = configured_client(tmp_path)
    headers = auth_headers(client)
    headers["Origin"] = "http://evil.example"
    assert client.post("/api/scan", headers=headers).status_code == 403
    assert client.post("/api/scan", headers={"Host":"evil.example", **auth_headers(client)}).status_code == 400


def test_batch_requires_explicit_mult_page_include_all_and_rotation(tmp_path):
    client, root = configured_client(tmp_path, pages=2)
    headers = auth_headers(client)
    invoice_id = client.get("/api/invoices").json()["items"][0]["id"]
    client.patch(f"/api/invoices/{invoice_id}", headers=headers, json={"invoice_number":"00001234","issue_date":"2026-12-01","seller":"Example Ltd","amount_cents":1234})
    preview = client.post("/api/batches/preview", headers=headers, json={"invoice_ids":[invoice_id]})
    assert preview.status_code == 200
    assert preview.json()["total_cents"] == 1234
    assert preview.json()["sources"][0]["page_count"] == 2
    rejected = client.post("/api/batches", headers=headers, json={"preview_id":preview.json()["preview_id"],"invoice_ids":[invoice_id],"request_id":"needschoice","page_choices":{},"page_rotations":{}})
    assert rejected.status_code == 422
    preview = client.post("/api/batches/preview", headers=headers, json={"invoice_ids":[invoice_id]})
    made = client.post("/api/batches", headers=headers, json={"preview_id":preview.json()["preview_id"],"invoice_ids":[invoice_id],"request_id":"allpages","page_choices":{invoice_id:"all"},"page_rotations":{invoice_id:90}})
    assert made.status_code == 201, made.text
    assert client.get("/api/batches").json()["items"][0]["state"] == "generated"


def test_second_app_reports_active_ledger_conflict(tmp_path):
    root = tmp_path / "shared-ledger"
    root.mkdir()
    (root / "invoice.pdf").write_bytes(make_pdf())
    config_file = tmp_path / "app-config.json"
    with TestClient(create_app(config_file)) as first:
        headers = auth_headers(first)
        preview = first.post("/api/setup/preview", headers=headers, json={"root_dir": str(root)}).json()
        assert first.post("/api/setup/confirm", headers=headers, json={"preview_id": preview["preview_id"]}).status_code == 200
        with TestClient(create_app(config_file)) as second:
            health = second.get("/api/health").json()
            assert health["service"] == "invoice-manager"
            assert health["error_code"] == "directory_in_use"
            assert health["root_dir"] == str(root)
            assert "另一个应用实例" in health["last_error"]
