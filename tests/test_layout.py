"""Synthetic tests for deterministic, upright four-up invoice imposition."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pymupdf
from PIL import Image, ImageDraw
import pytest

from invoice_manager.layout import render_batch


@dataclass(frozen=True)
class Item:
    path: Path
    amount_cents: int | None = 1250


def make_pdf(path: Path, label: str, *, rotation: int = 0, content_rotation: int = 0, size=(220, 320)) -> Path:
    document = pymupdf.open()
    page = document.new_page(width=size[0], height=size[1])
    page.draw_rect(pymupdf.Rect(3, 3, size[0]-3, size[1]-3), color=(1, 0, 0), width=3)
    for row, column in ((0, 0), (0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1), (2, 2), (1, 1)):
        x, y = 170 + column * 5, 250 + row * 5
        page.draw_rect(pymupdf.Rect(x, y, x + 4, y + 4), fill=(0, 0, 0), color=(0, 0, 0))
    text_origin = (size[0] / 2, size[1] / 2) if content_rotation else (22, 38)
    page.insert_text(text_origin, f'TOP {label}', fontsize=15, color=(0, 0, 0), rotate=content_rotation)
    page.draw_line((size[0]/2, 48), (size[0]/2, 83), color=(0, 0, 1), width=3)
    page.draw_line((size[0]/2, 83), (size[0]/2-7, 73), color=(0, 0, 1), width=3)
    page.draw_line((size[0]/2, 83), (size[0]/2+7, 73), color=(0, 0, 1), width=3)
    for x, y, code in ((10, 12, 'TL'), (size[0]-38, 12, 'TR'), (10, size[1]-14, 'BL'), (size[0]-38, size[1]-14, 'BR')):
        page.insert_text((x, y), code, fontsize=8, rotate=content_rotation)
    page.set_rotation(rotation)
    document.save(path)
    document.close()
    return path


def make_image(path: Path, *, orientation: int) -> Path:
    image = Image.new('RGB', (90, 140), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((2, 2, 87, 137), outline='red', width=3)
    draw.text((10, 10), 'TOP EXIF', fill='black')
    draw.polygon(((40, 30), (33, 46), (47, 46)), fill='blue')
    exif = Image.Exif()
    exif[274] = orientation
    image.save(path, format='JPEG', exif=exif)
    return path


def fixture_render(tmp_path: Path, count: int, *, rotate_first: bool = False):
    sources = [make_pdf(tmp_path / f'{index+1}.pdf', f'INV-{index+1}', rotation=90 if rotate_first and index == 0 else 0)
               for index in range(count)]
    target = tmp_path / 'landscape.pdf'
    render_batch([Item(path) for path in sources], target)
    return target


def content_rect(page, label: str):
    return page.search_for(label)[0]


def test_one_invoice_is_upright_centered_and_not_cropped(tmp_path):
    output = fixture_render(tmp_path, 1)
    with pymupdf.open(output) as document:
        page = document[0]
        assert page.rect.width == pytest.approx(841.89, abs=1)
        assert page.rect.height == pytest.approx(595.28, abs=1)
        assert page.rotation == 0
        title = content_rect(page, 'TOP INV-1')
        assert title.y0 < page.rect.height / 2
        border = page.search_for('TL')[0]
        assert border.x0 >= 0 and border.y0 >= 0
        assert border.x1 < page.rect.width / 2
        assert border.y1 < page.rect.height / 2
        corners = [page.search_for(mark)[0] for mark in ('TL', 'TR', 'BL', 'BR')]
        assert corners[1].x0 > corners[0].x0 and corners[1].y0 < corners[0].y0 + 16
        assert corners[2].x0 < corners[0].x0 + 16 and corners[2].y0 > corners[0].y0
        assert corners[3].x0 > corners[0].x0 and corners[3].y0 > corners[0].y0
        assert len(page.get_images(full=True)) == 0


def test_synthetic_qr_vector_modules_survive_without_rasterization(tmp_path):
    source = make_pdf(tmp_path / 'qr.pdf', 'QR')
    target = tmp_path / 'qr-output.pdf'
    render_batch([Item(source)], target)
    with pymupdf.open(target) as document:
        drawings = document[0].get_drawings()
        black_modules = [drawing for drawing in drawings if drawing['fill'] == (0.0, 0.0, 0.0)]
        assert len(black_modules) == 9
        assert len(document[0].get_images(full=True)) == 0


def test_four_invoices_follow_preview_order_in_four_cells(tmp_path):
    output = fixture_render(tmp_path, 4)
    with pymupdf.open(output) as document:
        page = document[0]
        rects = [content_rect(page, f'TOP INV-{index}') for index in range(1, 5)]
        centers = [((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2) for rect in rects]
        assert rects[0].y0 < page.rect.height / 2 and rects[0].x0 < page.rect.width / 2
        assert rects[1].y0 < page.rect.height / 2 and rects[1].x0 > page.rect.width / 2
        assert rects[2].y0 > page.rect.height / 2 and rects[2].x0 < page.rect.width / 2
        assert rects[3].y0 > page.rect.height / 2 and rects[3].x0 > page.rect.width / 2
        assert len(set(centers)) == 4
        assert 'INV-1' in page.get_text() and 'INV-4' in page.get_text()


def test_five_invoices_create_two_pages_and_leave_last_cells_blank(tmp_path):
    output = fixture_render(tmp_path, 5)
    with pymupdf.open(output) as document:
        assert len(document) == 2
        assert 'INV-5' in document[1].get_text()
        assert not any(f'INV-{index}' in document[1].get_text() for index in range(1, 5))
        assert document[1].get_text().count('TOP INV-') == 1


def test_rotated_pdf_page_visual_content_is_normalized_upright(tmp_path):
    output = fixture_render(tmp_path, 1, rotate_first=True)
    with pymupdf.open(output) as document:
        page = document[0]
        title = content_rect(page, 'TOP INV-1')
        assert page.rotation == 0
        assert title.width > 0 and title.y0 < page.rect.height / 2
        lines = [line for block in page.get_text('dict')['blocks'] if 'lines' in block
                 for line in block['lines'] if any('TOP INV-1' in span['text'] for span in line['spans'])]
        assert lines and lines[0]['dir'] == pytest.approx((1, 0))
        assert len(page.get_images(full=True)) == 0


def test_internally_sideways_voucher_text_is_rotated_clockwise_to_readable(tmp_path):
    source = make_pdf(tmp_path / 'sideways.pdf', 'SIDEWAYS', content_rotation=90)
    target = tmp_path / 'normalized.pdf'
    render_batch([Item(source)], target)
    with pymupdf.open(target) as document:
        page = document[0]
        lines = [line for block in page.get_text('dict')['blocks'] if 'lines' in block
                 for line in block['lines'] if any('SIDEWAYS' in span['text'] for span in line['spans'])]
        assert lines and lines[0]['dir'] == pytest.approx((1, 0))
        assert page.rotation == 0
        assert len(page.get_images(full=True)) == 0


def test_positive_vertical_glyphs_rotate_to_rightward_text(tmp_path):
    source = make_pdf(tmp_path / 'vertical-down.pdf', 'VERTICAL-DOWN', content_rotation=270)
    target = tmp_path / 'vertical-down-output.pdf'
    with pymupdf.open(source) as document:
        source_lines = [line for block in document[0].get_text('dict')['blocks'] if 'lines' in block
                        for line in block['lines'] if any('VERTICAL-DOWN' in span['text'] for span in line['spans'])]
        assert source_lines and source_lines[0]['dir'] == pytest.approx((0, 1))
    render_batch([Item(source)], target)
    with pymupdf.open(target) as document:
        lines = [line for block in document[0].get_text('dict')['blocks'] if 'lines' in block
                 for line in block['lines'] if any('VERTICAL-DOWN' in span['text'] for span in line['spans'])]
        assert lines and lines[0]['dir'] == pytest.approx((1, 0))


def test_opposite_vertical_glyph_directions_require_explicit_choice(tmp_path):
    source = tmp_path / 'mixed-directions.pdf'
    doc = pymupdf.open()
    page = doc.new_page(width=220, height=320)
    page.insert_text((80, 100), 'READ-UP', fontsize=12, rotate=90)
    page.insert_text((120, 220), 'READ-DOWN', fontsize=12, rotate=270)
    doc.save(source)
    doc.close()
    target = tmp_path / 'must-not-exist.pdf'
    with pytest.raises(ValueError, match='explicit page_rotations choice'):
        render_batch([Item(source)], target)
    assert not target.exists()


def test_explicit_clockwise_override_preserves_pdf_vectors_and_embedded_image(tmp_path):
    source = tmp_path / 'orientation-choice.pdf'
    raster = make_image(tmp_path / 'embedded.jpg', orientation=1)
    doc = pymupdf.open()
    page = doc.new_page(width=220, height=320)
    page.insert_image(pymupdf.Rect(20, 70, 200, 250), filename=str(raster))
    page.insert_text((50, 50), 'TOP OVERRIDE', fontsize=14)
    doc.save(source)
    doc.close()
    target = tmp_path / 'override-output.pdf'
    render_batch([Item(source)], target, page_rotations={source: 90})
    with pymupdf.open(target) as document:
        page = document[0]
        lines = [line for block in page.get_text('dict')['blocks'] if 'lines' in block
                 for line in block['lines'] if any('OVERRIDE' in span['text'] for span in line['spans'])]
        assert lines and lines[0]['dir'] == pytest.approx((0, 1))
        assert len(page.get_images(full=True)) == 1
        assert 'TOP OVERRIDE' in page.get_text()


def test_explicit_zero_override_disables_text_auto_rotation(tmp_path):
    source = make_pdf(tmp_path / 'keep-orientation.pdf', 'KEEP', content_rotation=90)
    target = tmp_path / 'keep-orientation-output.pdf'
    render_batch([Item(source)], target, page_rotations={source: 0})
    with pymupdf.open(target) as document:
        lines = [line for block in document[0].get_text('dict')['blocks'] if 'lines' in block
                 for line in block['lines'] if any('KEEP' in span['text'] for span in line['spans'])]
        assert lines and lines[0]['dir'] == pytest.approx((0, -1))


def test_explicit_rotation_override_rotates_raster_image_and_preserves_source(tmp_path):
    source = make_image(tmp_path / 'raster.jpg', orientation=1)
    original = source.read_bytes()
    target = tmp_path / 'rotated-raster.pdf'
    render_batch([Item(source)], target, page_rotations={source: 90})
    assert source.read_bytes() == original
    with pymupdf.open(target) as document:
        page = document[0]
        image = page.get_images(full=True)[0]
        image_rect = page.get_image_rects(image[0])[0]
        assert image_rect.width > image_rect.height
        assert len(page.get_images(full=True)) == 1


def test_invalid_rotation_override_is_rejected(tmp_path):
    source = make_pdf(tmp_path / 'bad-rotation.pdf', 'BAD')
    with pytest.raises(ValueError, match='0, 90, 180, or 270'):
        render_batch([Item(source)], tmp_path / 'invalid.pdf', page_rotations={source: 45})


def test_relative_invoice_paths_resolve_from_task_root_interface(tmp_path):
    source_root = tmp_path / 'managed-root'
    (source_root / 'nested').mkdir(parents=True)
    source = make_pdf(source_root / 'nested' / 'invoice.pdf', 'ROOTED')
    target = tmp_path / 'rooted.pdf'
    render_batch([Item(Path('nested/invoice.pdf'))], target, source_root=source_root)
    with pymupdf.open(target) as document:
        assert 'ROOTED' in document[0].get_text()


def test_exif_orientation_is_respected_and_source_bytes_are_unchanged(tmp_path):
    image_path = make_image(tmp_path / 'source.jpg', orientation=6)
    before = image_path.read_bytes()
    target = tmp_path / 'image-layout.pdf'
    render_batch([Item(image_path)], target)
    assert image_path.read_bytes() == before
    with pymupdf.open(target) as document:
        page = document[0]
        assert page.rect.width > page.rect.height
        assert len(page.get_images(full=True)) == 1


def test_multi_page_source_requires_explicit_include_or_cancel_choice(tmp_path):
    source = tmp_path / 'two-pages.pdf'
    doc = pymupdf.open()
    for label in ('PAGE-1', 'PAGE-2'):
        page = doc.new_page(width=160, height=240)
        page.insert_text((20, 35), f'TOP {label}', fontsize=14)
    doc.save(source)
    doc.close()
    target = tmp_path / 'must-not-exist.pdf'
    with pytest.raises(ValueError, match='2 pages'):
        render_batch([Item(source)], target)
    assert not target.exists()


def test_explicit_multi_page_cancel_aborts_without_output(tmp_path):
    source = tmp_path / 'two-pages.pdf'
    doc = pymupdf.open()
    for label in ('PAGE-1', 'PAGE-2'):
        page = doc.new_page(width=160, height=240)
        page.insert_text((20, 35), f'TOP {label}', fontsize=14)
    doc.save(source)
    doc.close()
    target = tmp_path / 'cancelled.pdf'
    with pytest.raises(ValueError, match='cancelled'):
        render_batch([Item(source)], target, page_choices={source: 'cancel'})
    assert not target.exists()


def test_multi_page_include_preserves_page_order_and_amount_counts_once(tmp_path):
    source = tmp_path / 'two-pages.pdf'
    doc = pymupdf.open()
    for label in ('PAGE-1', 'PAGE-2'):
        page = doc.new_page(width=160, height=240)
        page.insert_text((20, 35), f'TOP {label}', fontsize=14)
    doc.save(source)
    doc.close()
    target = tmp_path / 'multi-page.pdf'
    total = render_batch([Item(source, amount_cents=8765)], target, page_choices={source: 'all'})
    assert total == 8765
    with pymupdf.open(target) as output:
        texts = [page.get_text() for page in output]
        assert len(texts) == 1
        assert texts[0].index('PAGE-1') < texts[0].index('PAGE-2')
        assert texts[0].count('TOP PAGE-') == 2


@pytest.mark.parametrize('builder', ['broken', 'encrypted'])
def test_bad_or_encrypted_pdf_names_offending_invoice(tmp_path, builder):
    source = tmp_path / f'{builder}.pdf'
    if builder == 'broken':
        source.write_bytes(b'%PDF-invalid')
    else:
        doc = pymupdf.open()
        doc.new_page()
        doc.save(source, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw='owner', user_pw='secret')
        doc.close()
    target = tmp_path / 'failure.pdf'
    with pytest.raises(ValueError, match=builder):
        render_batch([Item(source)], target)
    assert not target.exists()
