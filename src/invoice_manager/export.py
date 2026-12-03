"""Risk-aware local ledger exports."""
from __future__ import annotations

import csv
from io import BytesIO, StringIO

from openpyxl import Workbook


def _total(meta):
    if meta.amount_cents is None:
        return ""
    return meta.amount_cents + (meta.tax_cents or 0)


def _safe_text(value):
    if value is None:
        return ""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def export_csv(rows) -> bytes:
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(["票号", "开票日期", "销售方", "金额（分）", "税额（分）", "总计（分）", "状态", "原始文件名", "来源", "导入时间", "备注"])
    for row in rows:
        meta = row.metadata
        writer.writerow([_safe_text(meta.invoice_number), _safe_text(meta.issue_date), _safe_text(meta.seller),
                         meta.amount_cents if meta.amount_cents is not None else "",
                         meta.tax_cents if meta.tax_cents is not None else "", _total(meta), row.state.value,
                         _safe_text(row.original_name), row.source, row.imported_at, _safe_text(meta.notes)])
    return buffer.getvalue().encode("utf-8-sig")


def export_xlsx(rows) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "电子发票台账"
    sheet.append(["票号", "开票日期", "销售方", "金额（分）", "税额（分）", "总计（分）", "状态", "原始文件名", "来源", "导入时间", "备注"])
    for row in rows:
        meta = row.metadata
        values = [_safe_text(meta.invoice_number), _safe_text(meta.issue_date), _safe_text(meta.seller),
                  meta.amount_cents, meta.tax_cents, _total(meta), row.state.value, _safe_text(row.original_name), row.source,
                  row.imported_at, _safe_text(meta.notes)]
        sheet.append(values)
        sheet.cell(sheet.max_row, 1).number_format = "@"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
