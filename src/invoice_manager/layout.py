"""Create upright landscape A4 contact sheets without rasterizing PDF invoices."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import io
import os
from pathlib import Path
import tempfile

import pymupdf
from PIL import Image, ImageOps

_MM = 72 / 25.4
_PAGE_WIDTH, _PAGE_HEIGHT = 297 * _MM, 210 * _MM
_MARGIN, _GUTTER = 10 * _MM, 6 * _MM
_CELL_WIDTH = (_PAGE_WIDTH - 2 * _MARGIN - _GUTTER) / 2
_CELL_HEIGHT = (_PAGE_HEIGHT - 2 * _MARGIN - _GUTTER) / 2


class MultiPageChoiceRequired(ValueError):
    """A multi-page source needs an explicit include-all or cancel decision."""

    def __init__(self, path: Path, page_count: int) -> None:
        self.path, self.page_count = path, page_count
        super().__init__(f'{path.name} has {page_count} pages; explicitly choose all pages or cancel the batch')


class BatchCancelled(ValueError):
    """The caller explicitly cancelled the batch after reviewing page choices."""


class PageRotationChoiceRequired(ValueError):
    """A source has vertical glyph directions that one rotation cannot align."""

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(
            f'{path.name}: opposing vertical glyph directions cannot be normalized together; '
            'provide an explicit page_rotations choice'
        )


def _item_path(item: object, source_root: Path | None) -> Path:
    is_ledger_relative = False
    path = item if isinstance(item, (str, os.PathLike)) else getattr(item, 'path', None)
    if path is None:
        path = getattr(item, 'source_path', None)
    if path is None:
        path = getattr(item, 'relative_path', None)
        is_ledger_relative = path is not None
    if path is None:
        raise TypeError('Each layout item must be a file path or expose its source path')
    path = Path(path)
    if not path.is_absolute() and source_root is not None:
        path = source_root / path
    elif not path.is_absolute() and is_ledger_relative:
        raise ValueError('Task 2 invoice relative_path requires source_root')
    return path


def _mapped_value(values: Mapping[object, object] | None, path: Path) -> object | None:
    if values is None:
        return None
    for key, value in values.items():
        try:
            if Path(key).resolve() == path.resolve():
                return value
        except (TypeError, OSError):
            continue
    return None


def _choice_for(choices: Mapping[object, str] | None, path: Path) -> str | None:
    value = _mapped_value(choices, path)
    return value if isinstance(value, str) else None


def _rotation_for(rotations: Mapping[object, int] | None, path: Path) -> int | None:
    value = _mapped_value(rotations, path)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value not in {0, 90, 180, 270}:
        raise ValueError(f'{path.name}: clockwise rotation must be 0, 90, 180, or 270 degrees')
    return value


def _cell(index: int) -> pymupdf.Rect:
    row, column = divmod(index, 2)
    left = _MARGIN + column * (_CELL_WIDTH + _GUTTER)
    top = _MARGIN + row * (_CELL_HEIGHT + _GUTTER)
    return pymupdf.Rect(left, top, left + _CELL_WIDTH, top + _CELL_HEIGHT)


def _open_pdf(path: Path) -> pymupdf.Document:
    try:
        from pypdf import PdfReader

        with path.open('rb') as stream:
            reader = PdfReader(stream, strict=True)
            if reader.is_encrypted:
                raise ValueError('encrypted PDF cannot be opened')
            if not reader.pages:
                raise ValueError('PDF has no pages')
            for page in reader.pages:
                page.get_contents()
        document = pymupdf.open(path)
        if document.is_encrypted:
            document.close()
            raise ValueError('encrypted PDF cannot be opened')
        if not document.page_count:
            document.close()
            raise ValueError('PDF has no pages')
        if any(page.rect.is_infinite or page.rect.is_empty for page in document):
            document.close()
            raise ValueError('PDF has an invalid page boundary')
        return document
    except Exception as error:
        if path.name in str(error):
            raise ValueError(str(error)) from error
        detail = 'encrypted' if 'encrypt' in str(error).casefold() else 'corrupt'
        raise ValueError(f'{path.name}: {detail} PDF ({error})') from error


def _readable_text_rotation(page: pymupdf.Page, path: Path) -> int:
    """Choose a PyMuPDF rotation that makes one-direction vertical text rightward."""
    if page.rect.width >= page.rect.height:
        return 0
    horizontal, vertical_up, vertical_down = 0, 0, 0
    try:
        for block in page.get_text('dict')['blocks']:
            for line in block.get('lines', ()):
                text_length = sum(len(span.get('text', '')) for span in line['spans'])
                dx, dy = line['dir']
                if abs(dx) > abs(dy):
                    horizontal += text_length
                elif abs(dy) > abs(dx):
                    if dy < 0:
                        vertical_up += text_length
                    else:
                        vertical_down += text_length
    except Exception:
        return 0
    vertical = vertical_up + vertical_down
    if vertical <= horizontal:
        return 0
    if vertical_up and vertical_down:
        raise PageRotationChoiceRequired(path)
    # PyMuPDF rotate=270 maps (0,-1) to (1,0); rotate=90 maps (0,1) to (1,0).
    return 270 if vertical_up else 90


def _open_image(path: Path) -> pymupdf.Document:
    try:
        with Image.open(path) as image:
            image.load()
            oriented = ImageOps.exif_transpose(image).convert('RGB')
            stream = io.BytesIO()
            oriented.save(stream, format='PNG')
        document = pymupdf.open()
        page = document.new_page(width=oriented.width, height=oriented.height)
        page.insert_image(page.rect, stream=stream.getvalue())
        return document
    except Exception as error:
        raise ValueError(f'{path.name}: cannot read image ({error})') from error


def render_batch(
    items: Iterable[object], target: str | os.PathLike[str], *,
    page_choices: Mapping[object, str] | None = None,
    page_rotations: Mapping[object, int] | None = None,
    source_root: str | os.PathLike[str] | None = None,
) -> int:
    """Write a four-up A4 landscape PDF and return invoice amount in cents.

    For multi-page sources page_choices must map the source path to 'all' or
    'cancel'. All pages retain file and page order, and amounts count once per
    input invoice. page_rotations maps a source path to a clockwise override
    (0, 90, 180, 270); this wins over auto-detection, including zero. Task 2
    relative_path values resolve against source_root. No output is published
    until all sources pass validation.
    """
    entries = list(items)
    if not entries:
        raise ValueError('At least one invoice is required')
    destination = Path(target)
    if destination.exists():
        raise FileExistsError(f'Output already exists: {destination}')
    destination.parent.mkdir(parents=True, exist_ok=True)

    opened: list[tuple[object, Path, pymupdf.Document, list[int], int | None]] = []
    result: pymupdf.Document | None = None
    temporary: Path | None = None
    try:
        for item in entries:
            path = _item_path(item, Path(source_root) if source_root is not None else None)
            rotation_override = _rotation_for(page_rotations, path)
            suffix = path.suffix.lower()
            if suffix == '.pdf':
                document = _open_pdf(path)
            elif suffix in {'.jpg', '.jpeg', '.png'}:
                document = _open_image(path)
            else:
                raise ValueError(f'{path.name}: unsupported layout input format')
            indexes = list(range(document.page_count))
            if len(indexes) > 1:
                choice = _choice_for(page_choices, path)
                if choice is None:
                    document.close()
                    raise MultiPageChoiceRequired(path, len(indexes))
                if choice == 'cancel':
                    document.close()
                    raise BatchCancelled(f'Batch cancelled by explicit choice for {path.name}')
                if choice != 'all':
                    document.close()
                    raise ValueError(f'{path.name}: page choice must be all or cancel')
            opened.append((item, path, document, indexes, rotation_override))

        ordered_pages = [(path, document, index, rotation_override)
                         for _, path, document, indexes, rotation_override in opened
                         for index in indexes]
        result = pymupdf.open()
        for start in range(0, len(ordered_pages), 4):
            output = result.new_page(width=_PAGE_WIDTH, height=_PAGE_HEIGHT)
            for slot, (path, source, index, rotation_override) in enumerate(
                ordered_pages[start:start + 4]
            ):
                try:
                    page = source[index]
                    rotation = ((360 - rotation_override) % 360 if rotation_override is not None
                                else _readable_text_rotation(page, path))
                    output.show_pdf_page(_cell(slot), source, index, rotate=rotation,
                                         keep_proportion=True, overlay=True)
                except Exception as error:
                    raise ValueError(f'{path.name}: cannot place source page {index + 1} ({error})') from error

        handle, name = tempfile.mkstemp(prefix=f'.{destination.name}.', suffix='.tmp', dir=destination.parent)
        os.close(handle)
        temporary = Path(name)
        result.save(temporary, garbage=4, deflate=True)
        result.close()
        result = None
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise FileExistsError(f'Output already exists: {destination}') from None
        return sum((getattr(item, 'amount_cents', None)
                    if getattr(item, 'amount_cents', None) is not None else
                    getattr(getattr(item, 'metadata', None), 'amount_cents', None) or 0)
                   for item in entries)
    finally:
        if result is not None:
            result.close()
        for _, _, document, _, _ in opened:
            document.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
