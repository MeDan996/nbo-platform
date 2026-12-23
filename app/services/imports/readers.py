"""Turn an uploaded file into numbered pages the model can read.

A PDF page is its picture plus its text; scans and photos become a PDF. The other
formats have no pages, so they are cut into blocks when they are uploaded, and the
blocks are then treated the same way.
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from pathlib import PurePath

import pymupdf

from app.services.imports.documents import BLOCK_CHARS, Document, as_png, read_canvas, read_word

MAX_PAGES = 200
READ_DPI = 130     # the page as the model sees it
SHOW_DPI = 110     # the page as a reviewer sees it
FIGURE_DPI = 200
MAX_SIDE = 2000    # pixels; a photo can claim to be metres wide

KINDS = {
    ".pdf": "pdf", ".docx": "docx", ".csv": "csv", ".tsv": "csv", ".xlsx": "xlsx", ".json": "json",
    ".zip": "canvas", ".imscc": "canvas",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".tif": "image", ".tiff": "image",
}


class UnreadableFile(Exception):
    """`reason` is one of: type, broken, locked, empty, too_long."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Page:
    number: int
    text: str
    image: bytes | None = None  # PNG
    pictures: tuple[int, ...] = ()  # the numbered pictures a block mentions
    clean: bool = True  # starts with a question, so none runs over from before


def kind_of(filename: str) -> str:
    kind = KINDS.get(PurePath(filename).suffix.lower())
    if kind is None:
        raise UnreadableFile("type")
    return kind


def count_pages(data: bytes) -> int:
    """How many pages a PDF has. Raises UnreadableFile if it cannot be used."""
    with _open_pdf(data) as doc:
        return checked(len(doc))


def checked(count: int) -> int:
    if count == 0:
        raise UnreadableFile("empty")
    if count > MAX_PAGES:
        raise UnreadableFile("too_long")
    return count


def read_blocks(kind: str, data: bytes) -> Document:
    """A file without pages, cut into blocks."""
    try:
        if kind == "docx":
            document = read_word(data)
        elif kind == "canvas":
            document = read_canvas(data)
        else:
            document = Document([{"text": text, "clean": True} for text in _blocks(kind, data)])
    except Exception as exc:  # each format fails in its own way; all mean the same here
        raise UnreadableFile("broken") from exc
    checked(len(document.blocks))
    return document


def pages_of(data: bytes, first: int, last: int, images: bool = True) -> list[Page]:
    """Pages of a PDF, counted from 1. Pages past the end are left out."""
    with _open_pdf(data) as doc:
        return [
            Page(n, _marked_text(doc[n - 1]), _render(doc[n - 1], READ_DPI).tobytes("png") if images else None)
            for n in range(first, min(last, len(doc)) + 1)
        ]


def blocks_of(blocks: list[dict], first: int, last: int) -> list[Page]:
    return [
        Page(n, blocks[n - 1]["text"], clean=blocks[n - 1]["clean"],
             pictures=tuple(dict.fromkeys(int(p) for p in re.findall(r"\[picture (\d+)\]", blocks[n - 1]["text"]))))
        for n in range(first, min(last, len(blocks)) + 1)
    ]


def photos_to_pdf(photos: list[bytes]) -> bytes:
    """Scans and photos as one PDF, a page for each picture."""
    out = pymupdf.open()
    for photo in photos:
        try:
            with pymupdf.open(stream=photo) as doc:
                if doc.is_pdf:
                    raise ValueError("not a picture")
                for source in doc:
                    pix = _render(source, 144, max_side=2600)
                    # An A4-sized page, so that sizes mean the same as in other PDFs.
                    scale = 842 / max(pix.width, pix.height)
                    page = out.new_page(width=pix.width * scale, height=pix.height * scale)
                    page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=88))
        except Exception as exc:
            raise UnreadableFile("broken") from exc
    return out.tobytes()


# --------------------------------------------------------------------------- #
# PDF
# --------------------------------------------------------------------------- #
def _open_pdf(data: bytes) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # pymupdf raises several unrelated types
        raise UnreadableFile("broken") from exc
    if doc.needs_pass:
        doc.close()
        raise UnreadableFile("locked")
    return doc


def _scale(page: pymupdf.Page, dpi: int, max_side: int) -> float:
    return min(dpi / 72, max_side / max(page.rect.width, page.rect.height))


def _render(page: pymupdf.Page, dpi: int, max_side: int = MAX_SIDE) -> pymupdf.Pixmap:
    scale = _scale(page, dpi, max_side)
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)


def _highlights(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, tuple]]:
    """Coloured bars behind text, as a highlighter pen leaves them."""
    found = []
    for drawing in page.get_drawings():
        fill, rect = drawing.get("fill"), drawing["rect"]
        # Bright and coloured (not grey), and about one line of text high.
        if fill and len(fill) == 3 and max(fill) > 0.75 and max(fill) - min(fill) > 0.35 and 6 < rect.height < 30:
            found.append((rect, fill))
    for annot in page.annots(types=[pymupdf.PDF_ANNOT_HIGHLIGHT]):
        found.append((annot.rect, (annot.colors or {}).get("stroke") or (1, 1, 0)))
    return found


def _marked_text(page: pymupdf.Page) -> str:
    """The page's text, with highlighted words between [[ and ]].

    Many papers mark the right answer with a highlighter. The PDF says exactly
    which words that covers, which is safer than judging it from the picture.
    """
    bars = [rect for rect, _ in _highlights(page)]
    lines: dict[tuple, list[tuple[bool, str]]] = {}
    for x0, y0, x1, y1, word, block, line, _ in page.get_text("words", sort=False):
        middle = pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2)
        lines.setdefault((block, line), []).append((any(middle in bar for bar in bars), word))
    out = []
    for words in lines.values():
        text, inside = "", False
        for marked, word in words:
            if inside and not marked:
                text += "]]"
            text += " " if text else ""
            if marked and not inside:
                text += "[["
            text, inside = text + word, marked
        out.append(text + ("]]" if inside else ""))
    return "\n".join(out)


def page_picture(data: bytes, number: int) -> bytes:
    with _open_pdf(data) as doc:
        return _render(doc[number - 1], SHOW_DPI).tobytes("png")


def snap_box(data: bytes, number: int, box: list[float]) -> list[float]:
    """Improve the model's rough box around a figure.

    Boxes are [left, top, right, bottom] in thousandths of the page. Any picture
    in the PDF that lies mostly inside the box is taken whole, so a box that is
    slightly off does not cut the figure.
    """
    with _open_pdf(data) as doc:
        page = doc[number - 1]
        area = _to_rect(page, box)
        for info in page.get_image_info():
            image = pymupdf.Rect(info["bbox"]) & page.rect
            if image.is_empty or image.get_area() > 0.7 * page.rect.get_area():
                continue  # a scan is one picture as large as the page
            if abs((image & area).get_area()) > 0.5 * image.get_area():
                area |= image
        w, h = page.rect.width, page.rect.height
        return [round(v, 1) for v in (
            1000 * area.x0 / w, 1000 * area.y0 / h, 1000 * area.x1 / w, 1000 * area.y1 / h)]


def _to_rect(page: pymupdf.Page, box: list[float]) -> pymupdf.Rect:
    w, h = page.rect.width / 1000, page.rect.height / 1000
    x0, x1 = sorted(min(max(v, 0), 1000) for v in (box[0], box[2]))
    y0, y1 = sorted(min(max(v, 0), 1000) for v in (box[1], box[3]))
    # Never empty: a picture has to have some size.
    return pymupdf.Rect(x0 * w, y0 * h, max(x1, x0 + 10) * w, max(y1, y0 + 10) * h) & page.rect


def crop_figure(data: bytes, number: int, box: list[float]) -> tuple[bytes, int, int]:
    """The figure as (PNG, width, height), without highlighter marks, which
    would show students the answer."""
    with _open_pdf(data) as doc:
        page = doc[number - 1]
        scale = _scale(page, FIGURE_DPI, max_side=3000)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=_to_rect(page, box), alpha=False)
        for rect, fill in _highlights(page):
            colour = tuple(round(255 * c) for c in fill)
            area = pymupdf.IRect(rect * pymupdf.Matrix(scale, scale)) & pix.irect
            for y in range(area.y0, area.y1):
                for x in range(area.x0, area.x1):
                    at = (x - pix.x, y - pix.y)
                    if all(abs(a - b) < 40 for a, b in zip(pix.pixel(*at), colour)):
                        pix.set_pixel(*at, (255, 255, 255))
        return pix.tobytes("png"), pix.width, pix.height


# --------------------------------------------------------------------------- #
# Tables and JSON
# --------------------------------------------------------------------------- #
def _blocks(kind: str, data: bytes) -> list[str]:
    if kind == "csv":
        return _table_blocks("", list(csv.reader(io.StringIO(_decode(data)), _dialect(data))))
    if kind == "xlsx":
        return _workbook_blocks(data)
    return _json_blocks(json.loads(_decode(data)))


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):  # Excel in Russian saves CSV as cp1251
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _dialect(data: bytes):
    try:
        return csv.Sniffer().sniff(_decode(data)[:5000], delimiters=",;\t|")
    except csv.Error:
        return csv.excel


def _table_blocks(title: str, rows: list[list]) -> list[str]:
    """Blocks of rows, each starting with the table's first row (its headings)."""
    lines = [
        json.dumps(["" if c is None else str(c) for c in row], ensure_ascii=False)
        for row in rows if any(c not in (None, "") for c in row)
    ]
    if not lines:
        return []
    head = f"{title}First row: {lines[0]}\n"
    return [head + "\n".join(part) for part in _chunks(lines)]


def _workbook_blocks(data: bytes) -> list[str]:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        return [
            block for sheet in book.worksheets
            for block in _table_blocks(f"Sheet: {sheet.title}\n", [list(r) for r in sheet.iter_rows(values_only=True)])
        ]
    finally:
        book.close()


def _json_blocks(value) -> list[str]:
    """The entries of the longest list in the document, a few to a block, each
    block starting with whatever surrounds that list (a title, a year ...)."""
    around, entries = "", value
    if isinstance(value, dict):
        lists = {k: v for k, v in value.items() if isinstance(v, list) and v}
        key = max(lists, key=lambda k: len(json.dumps(lists[k])), default=None)
        if key is None:
            return [json.dumps(value, ensure_ascii=False, indent=1)] if value else []
        entries = lists[key]
        rest = {k: v for k, v in value.items() if k != key}
        around = f"Document: {json.dumps(rest, ensure_ascii=False)[:3000]}\n"
    if not isinstance(entries, list):
        entries = [entries]
    return [around + "\n".join(part) for part in _chunks([json.dumps(e, ensure_ascii=False) for e in entries])]


def _chunks(lines: list[str]) -> list[list[str]]:
    parts: list[list[str]] = []
    size = BLOCK_CHARS
    for line in lines:
        if size + len(line) > BLOCK_CHARS:
            parts.append([])
            size = 0
        parts[-1].append(line)
        size += len(line)
    return parts
