import re

from fastapi.testclient import TestClient

from invoice_manager.api import create_app


def test_home_page_has_accessible_workflow_and_local_assets(tmp_path):
    client = TestClient(create_app(tmp_path / "config.json"))
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "<title>电子发票台账</title>" in html
    assert "<th>备注</th>" in html
    assert 'id="save-metadata"' in html
    assert 'id="meta-total"' in html
    assert '<th class="number">总计</th>' in html
    for selector in ("setup-panel", "setup-preview", "confirm-setup", "invoice-list", "refresh-status", "scan-now", "batch-preview", "generate-batch", "batch-pdf", "confirm-batch"):
        assert f'id="{selector}"' in html
    for label in ("预览文件", "确认全部并初始化", "搜索", "预览批次", "生成 PDF", "打开所选批次 PDF", "确认已报销"):
        assert label in html
    assert "/static/app.js" in html and "/static/app.css" in html
    script = client.get("/static/app.js").text
    css = client.get("/static/app.css").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert 'id="pending-batch-detail"' in html
    assert "new Option((x.invoice_numbers" not in script
    assert re.search(r"x\.id\.slice\(\s*0,\s*8\s*\)", script)
    assert not re.search(r"position:\s*sticky", css)
    assert ".pending-batch-detail" in css
    assert 'class="invoice-notes"' in script
    assert "item.notes" in script
    assert ".invoice-notes" in css
    assert "保存备注" in script
    assert "total_cents" in script
    assert "reveal-action" in script
    assert "文件缺失" in script
    assert "/reveal" in script
    assert "登记原件" in script
    assert "确认报销" in script
