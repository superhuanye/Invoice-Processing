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

_NUMBER_LABELS = ('发票号码',)
_DATE_LABELS = ('开票日期',)
_NAME_LABELS = ('名称',)
_AMOUNT_LABELS = ('小写',)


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


def _layout_words(payload):
    '''Return positioned words for a single-page PDF, or None when it is not usable.'''
    try:
        import pymupdf

        with pymupdf.open(stream=payload, filetype='pdf') as document:
            if document.page_count != 1 or document.is_encrypted:
                return None
            return [tuple(word) for word in document[0].get_text('words') if word[4].strip()]
    except Exception:
        return None


def _label_indexes(words, needles):
    return [index for index, word in enumerate(words) if any(needle in word[4] for needle in needles)]


def _right_value(words, index, max_gap=30.0, tolerance=9.0):
    '''Join the same-row words to the right of a label, stopping at a wide gap.'''
    left, top, right, bottom = words[index][:4]
    middle = (top + bottom) / 2
    candidates = [word for word in words
                  if word[0] > left + 2 and abs((word[1] + word[3]) / 2 - middle) <= tolerance]
    candidates.sort(key=lambda word: word[0])
    parts, last = [], None
    for word in candidates:
        text = word[4]
        if text.endswith((':', '：')):
            continue
        if not parts:
            if word[0] - right > max_gap:
                break
        elif word[0] - last > max_gap:
            break
        parts.append(text)
        last = word[2]
    return ' '.join(parts).strip() or None


def _cents(text):
    cleaned = re.sub(r'[¥￥, ]', '', text or '')
    match = re.fullmatch(r'(\d+)\.(\d{2})', cleaned)
    return int(match.group(1)) * 100 + int(match.group(2)) if match else None


def _iso_date(text):
    match = (re.search(r'(\d{4})年(\d{1,2})月(\d{1,2})日', text or '')
             or re.search(r'(\d{4})-(\d{2})-(\d{2})', text or ''))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return None


def _candidates_from_layout(words):
    '''Extract candidates from the column layout of standard Chinese e-invoices.'''
    number = None
    hits = _label_indexes(words, _NUMBER_LABELS)
    if hits:
        number = _unique(_right_value(words, index) for index in hits)
        if number and not re.fullmatch(r'[A-Z0-9]{8,30}', number):
            number = None
    issue_date = None
    hits = _label_indexes(words, _DATE_LABELS)
    if hits:
        issue_date = _unique(_iso_date(_right_value(words, index)) for index in hits)
    seller = None
    hits = _label_indexes(words, _NAME_LABELS)
    if len(hits) >= 2:
        seller = _right_value(words, max(hits, key=lambda index: words[index][0]))
    net = tax = None
    heads = [index for index, word in enumerate(words) if word[4] == '合' and word[0] < 200]
    if heads:
        middle = (words[heads[0]][1] + words[heads[0]][3]) / 2
        row = [word for word in words
               if word[0] > 200 and abs((word[1] + word[3]) / 2 - middle) <= 9]
        values = [(_cents(word[4]), word[0]) for word in row if _cents(word[4]) is not None]
        values.sort(key=lambda pair: pair[1])
        if len(values) >= 2:
            net, tax = values[0][0], values[-1][0]
        elif values:
            net = values[0][0]
    total = None
    hits = _label_indexes(words, _AMOUNT_LABELS)
    if hits:
        total = _unique(_cents(_right_value(words, index)) for index in hits)
    if net is None and total is not None:
        net = total - tax if tax is not None else total
    if net is not None and net < 0:
        net = None
    found = any(value is not None for value in (number, issue_date, seller, net))
    return InvoiceMetadata(number, issue_date, seller, net, tax,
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
    words = _layout_words(payload)
    if words:
        candidate = _candidates_from_layout(words)
        if candidate.recognition_source:
            return mime, candidate
    try:
        return mime, _candidates(reader.pages[0].extract_text() or '')
    except Exception:
        return mime, InvoiceMetadata()
