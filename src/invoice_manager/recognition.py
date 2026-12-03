'''Validate invoice content and extract unconfirmed text candidates.'''
from datetime import date
from io import BytesIO
import re
from unicodedata import normalize

from PIL import Image
from pypdf import PdfReader

from .models import InvoiceMetadata

FORMATS = {
    '.pdf': ('application/pdf', b'%PDF-', None),
    '.jpg': ('image/jpeg', bytes.fromhex('ffd8ff'), 'JPEG'),
    '.jpeg': ('image/jpeg', bytes.fromhex('ffd8ff'), 'JPEG'),
    '.png': ('image/png', bytes.fromhex('89504e470d0a1a0a'), 'PNG'),
}


def _unique(values):
    values = set(values)
    return next(iter(values)) if len(values) == 1 else None


def _candidates(text):
    text = normalize('NFKC', text)
    flags = re.IGNORECASE | re.MULTILINE
    number = _unique(re.findall(
        r'(?:发票号码|发票代码及号码|invoice +(?:number|no[.]?))[ :]+([A-Z0-9-]{6,30})(?![A-Z0-9-])',
        text, flags,
    ))
    dates = set()
    for y, m, d in re.findall(
        r'(?:开票日期|issue +date)[ :]+([0-9]{4})[-/年]([0-9]{1,2})[-/月]([0-9]{1,2})日?(?![0-9])',
        text, flags,
    ):
        try:
            dates.add(date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            dates.add(None)
    seller = _unique(value.strip() for value in re.findall(
        r'^ *(?:销售方(?:名称)?|seller) *: *(.+)$', text, flags,
    ) if value.strip())
    amounts = re.findall(
        r'(?:价税合计(?: *[(]小写[)])?|total +with +tax) *:? *(?:[¥$] *)?'
        r'(-?(?:[0-9]{1,3}(?:,[0-9]{3}){1,3}|[0-9]{1,12})[.][0-9]{2})(?![0-9.,])',
        text, flags,
    )
    amount = _unique(int(value.replace(',', '').replace('.', '')) for value in amounts)
    issue_date = _unique(dates)
    found = any(value is not None for value in (number, issue_date, seller, amount))
    return InvoiceMetadata(number, issue_date, seller, amount,
                           recognition_source='pdf_text' if found else None)


def inspect_content(suffix, payload):
    mime, signature, image_format = FORMATS[suffix]
    if not payload.startswith(signature):
        raise ValueError('File signature does not match its extension')
    if image_format:
        try:
            with Image.open(BytesIO(payload), formats=[image_format]) as image:
                image.verify()
            with Image.open(BytesIO(payload), formats=[image_format]) as image:
                if image.width * image.height > 25_000_000:
                    raise ValueError('Invoice image dimensions are too large')
                image.load()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
            raise ValueError('Cannot read invoice image') from error
        return mime, InvoiceMetadata()

    try:
        reader = PdfReader(BytesIO(payload), strict=True)
        if reader.is_encrypted or not reader.pages:
            raise ValueError('PDF is encrypted or has no pages')
        for page in reader.pages:
            page.get_contents()
    except Exception as error:
        raise ValueError('Cannot read invoice PDF') from error
    # A multi-page file could contain more than one invoice; do not guess.
    if len(reader.pages) != 1:
        return mime, InvoiceMetadata()
    try:
        return mime, _candidates(reader.pages[0].extract_text() or '')
    except Exception:
        return mime, InvoiceMetadata()
