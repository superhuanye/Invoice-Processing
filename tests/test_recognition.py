import pymupdf

from invoice_manager.recognition import inspect_content


def _invoice_pdf(number="26112000005202659176", date_text="2026年11月30日",
                 buyer="新质数（北京）数据有限公司", seller="北京春田知韵科技有限公司",
                 pretax="¥64.15", tax="¥3.85", total="¥68.00"):
    document = pymupdf.open()
    page = document.new_page(width=900, height=397)

    def put(x, y, text):
        page.insert_text((x, y), text, fontname="china-s", fontsize=9)

    put(438, 40, "发票号码：")
    put(500, 40, number)
    put(438, 57, "开票日期：")
    put(500, 57, date_text)
    put(33, 104, "名称：")
    put(85, 104, buyer)
    put(318, 104, "名称：")
    put(370, 104, seller)
    put(58, 270, "合")
    put(103, 270, "计")
    put(406, 268, pretax)
    put(558, 268, tax)
    put(407, 289, "（小写）")
    put(460, 287, total)
    data = document.tobytes()
    document.close()
    return data


def test_column_layout_candidates_are_extracted():
    _, metadata = inspect_content(".pdf", _invoice_pdf())
    assert metadata.invoice_number == "26112000005202659176"
    assert metadata.issue_date == "2026-11-30"
    assert metadata.seller == "北京春田知韵科技有限公司"
    assert metadata.amount_cents == 6415
    assert metadata.tax_cents == 385
    assert metadata.amount_cents + metadata.tax_cents == 6800
    assert metadata.recognition_source == "pdf_text"


def test_conflicting_column_labels_are_left_empty():
    document = pymupdf.open(stream=_invoice_pdf(), filetype="pdf")
    page = document[0]
    page.insert_text((438, 120), "发票号码：", fontname="china-s", fontsize=9)
    page.insert_text((500, 120), "22222222222222222222", fontname="china-s", fontsize=9)
    changed = document.tobytes()
    document.close()
    _, metadata = inspect_content(".pdf", changed)
    assert metadata.invoice_number is None
    assert metadata.seller == "北京春田知韵科技有限公司"
