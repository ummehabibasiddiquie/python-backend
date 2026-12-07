# Policy PDF → Word .docx with heading styles the HTML viewer understands.
# Keeps Document Information + Revision History, then a clean Contents index,
# then the real sections (Introduction onward).

from __future__ import annotations

import re
from io import BytesIO

import pymupdf
from docx import Document
from docx.enum.text import WD_PARAGRAPH_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

_SKIP_LINE = re.compile(
    r"^(TFS-Internal|Page\s+\d+\s+of\s+\d+|CIN\s*#.*|T:\s*\+91.*|"
    r"Transform Solutions \(P\) Limited,?)$",
    re.IGNORECASE,
)
_COVER_NOISE = re.compile(
    r"^(Process Document|TFS-PRD[- ].*|Version\s*>\s*|Version\s+\d|"
    r"TFS-PR-RECRUITMENT|Revision Date)$",
    re.IGNORECASE,
)
_TOC_DOTS = re.compile(r"[.\u2026]{3,}")
_TOC_PAGE = re.compile(r"\s+\d+\s*$")
_NUMBERED = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+(.+)$")
_META_LABELS = {
    "document title",
    "current version",
    "effective date",
    "status",
    "document owner",
    "document classification",
    "classification",
}
_SECTION_TITLES = {
    "contents": "Contents",
    "content": "Contents",
    "index": "Contents",
    "table of contents": "Contents",
    "document information": "Document Information",
    "revision history": "Revision History",
}
_HEADER_Y = 72
_FOOTER_Y = 748
BRAND = RGBColor(0x1E, 0x3A, 0x8A)


def _clean(value) -> str:
    text = "" if value is None else str(value)
    return re.sub(r"\s+", " ", text.replace("\n", " ")).strip()


def _inside(bbox, region, pad=3) -> bool:
    x0, y0, x1, y1 = bbox
    rx0, ry0, rx1, ry1 = region
    return x0 >= rx0 - pad and y0 >= ry0 - pad and x1 <= rx1 + pad and y1 <= ry1 + pad


def _banner_table(rows) -> bool:
    blob = " ".join(_clean(cell) for row in rows for cell in row).lower()
    return "version>" in blob or "revision date" in blob


def _set_cell_shading(cell, color_hex: str) -> None:
    shading = OxmlElement("w:shd")
    shading.set(qn("w:fill"), color_hex)
    shading.set(qn("w:val"), "clear")
    cell._tc.get_or_add_tcPr().append(shading)


def _normalize_rows(raw_rows):
    rows = []
    width = max((len(row) for row in raw_rows), default=0)
    for raw in raw_rows:
        cells = [_clean(cell) for cell in raw] + [""] * (width - len(raw))
        if not any(cells):
            continue
        filled = [cell for cell in cells if cell]
        # Join wrapped header/value fragments into the previous row.
        short_tail = (
            rows
            and len(filled) <= max(1, width // 2)
            and all(len(cell) < 28 for cell in filled)
            and not any(cell.lower() in _META_LABELS for cell in filled)
        )
        if short_tail:
            previous = rows[-1]
            for index, cell in enumerate(cells):
                if cell:
                    previous[index] = f"{previous[index]} {cell}".strip()
            continue
        rows.append(cells)
    return [row for row in rows if any(row)]


def _is_meta_table(rows) -> bool:
    if not rows:
        return False
    labels = {_clean(row[0]).lower() for row in rows if row and row[0]}
    return len(labels & _META_LABELS) >= 2


def _is_revision_table(rows) -> bool:
    if not rows:
        return False
    header = " ".join(_clean(cell).lower() for cell in rows[0])
    return "version" in header and ("revision" in header or "approved" in header or "description" in header)


def _add_meta_table(doc, rows) -> None:
    pairs = []
    for row in rows:
        if len(row) < 2:
            continue
        label, value = _clean(row[0]), _clean(row[1])
        if not label and not value:
            continue
        if label.lower() in {"", "document"} and value.lower().startswith("classification"):
            continue
        if label.lower() in {"document", "classification"} and value.lower() in {"classification", "tfs-internal", ""}:
            # Rebuild classification from fragments when PDF splits the label.
            if value.lower() == "tfs-internal" or label.lower() == "classification":
                pairs.append(("Document classification", value or "TFS-Internal"))
            continue
        if not value and label.lower() not in _META_LABELS:
            continue
        pairs.append((label, value))
    # Deduplicate while preserving order.
    seen = set()
    clean_pairs = []
    for label, value in pairs:
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        clean_pairs.append((label, value))
    if not clean_pairs:
        return
    table = doc.add_table(rows=len(clean_pairs), cols=2)
    table.style = "Table Grid"
    for index, (label, value) in enumerate(clean_pairs):
        left, right = table.rows[index].cells
        left.text = label
        right.text = value
        _set_cell_shading(left, "DBEAFE")
        for run in left.paragraphs[0].runs:
            run.bold = True
    doc.add_paragraph()


def _is_flow_table(rows) -> bool:
    if not rows:
        return False
    width = max(len(row) for row in rows)
    if width > 1:
        return False
    labels = [_clean(row[0]).lower() for row in rows if row and row[0]]
    if len(labels) < 3:
        return False
    return "start" in labels or "end" in labels or any("flow" in label for label in labels[:1])


def _add_flow_steps(doc, rows) -> None:
    steps = []
    for row in rows:
        text = _clean(row[0] if row else "")
        if not text or text.lower() in {"flow chart", "flowchart"}:
            continue
        steps.append(text)
    if not steps:
        return
    heading = doc.add_heading("Flow Chart", level=2)
    for run in heading.runs:
        run.font.color.rgb = BRAND
    for step in steps:
        doc.add_paragraph(step, style="List Number")


def _add_table(doc, rows) -> None:
    if not rows:
        return
    if _is_meta_table(rows):
        _add_meta_table(doc, rows)
        return
    if _is_flow_table(rows):
        _add_flow_steps(doc, rows)
        return
    width = max(len(row) for row in rows)
    if width <= 1 and len(rows) >= 3:
        for row in rows:
            text = row[0]
            if text:
                doc.add_paragraph(text, style="List Number")
        return
    # Collapse broken revision header rows into one header.
    if _is_revision_table(rows) and len(rows) >= 2:
        first = rows[0]
        second = rows[1]
        if any(not cell for cell in first) or "no." in " ".join(second).lower() or "updated by" in " ".join(second).lower():
            merged = []
            for index in range(width):
                a = first[index] if index < len(first) else ""
                b = second[index] if index < len(second) else ""
                merged.append(_clean(f"{a} {b}"))
            rows = [merged] + rows[2:]
    table = doc.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    for r_index, row in enumerate(rows):
        for c_index in range(width):
            cell = table.rows[r_index].cells[c_index]
            cell.text = row[c_index] if c_index < len(row) else ""
            if r_index == 0:
                _set_cell_shading(cell, "DBEAFE")
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        run.bold = True
    doc.add_paragraph()


def _clean_toc_entry(text: str) -> str:
    text = _TOC_DOTS.sub(" ", text)
    text = _TOC_PAGE.sub("", text)
    return _clean(text)


def _is_toc_line(text: str) -> bool:
    return bool(_TOC_DOTS.search(text))


def _heading_level(text: str, size: float) -> int | None:
    lowered = text.lower().strip().rstrip(":")
    if lowered in _SECTION_TITLES:
        return 1 if _SECTION_TITLES[lowered] == "Contents" else 2
    if lowered.startswith("roles and responsibilities"):
        return 2
    numbered = _NUMBERED.match(text)
    if numbered and len(text) < 110 and size >= 11:
        return 2
    if size >= 15 and len(text) < 90:
        return 1
    if size >= 12.4 and len(text) < 90:
        return 2
    return None


def _looks_like_cover_page(texts: list[str]) -> bool:
    joined = " ".join(texts).lower()
    if any(token in joined for token in ("introduction", "document information", "revision history", "contents")):
        return False
    hits = sum(1 for token in ("process document", "version", "tfs-prd", "transform solutions") if token in joined)
    return hits >= 2 and len(" ".join(texts)) < 500


def _should_merge(paragraph, text: str, gap: float, last_size, size: float) -> bool:
    if paragraph is None:
        return False
    if abs((last_size or size) - size) >= 1.5:
        return False
    prev = (paragraph.text or "").rstrip()
    if gap < 10 and prev and not prev.endswith((".", ":", ";", "?", "!")):
        return True
    if gap < 8:
        return True
    if gap < 14 and text and text[:1].islower():
        return True
    return False


def pdf_bytes_to_docx(payload: bytes, title: str | None = None) -> bytes:
    """Return a .docx built from the PDF text, headings, and tables."""
    if not payload:
        raise ValueError("This PDF is empty")
    source = pymupdf.open(stream=payload, filetype="pdf")
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    for section in doc.sections:
        section.left_margin = section.right_margin = Inches(0.75)
        section.top_margin = section.bottom_margin = Inches(0.7)

    display_title = (title or "").strip()
    if display_title:
        heading = doc.add_heading(display_title, level=0)
        heading.alignment = WD_PARAGRAPH_ALIGNMENT.LEFT
        for run in heading.runs:
            run.font.color.rgb = BRAND

    wrote = False
    in_contents = False
    for page_index, page in enumerate(source):
        content_tables = []
        try:
            found = page.find_tables().tables
        except Exception:
            found = []
        for table in found:
            rows = _normalize_rows(table.extract() or [])
            if not rows or _banner_table(rows):
                continue
            content_tables.append((table.bbox, rows))

        lines = []
        for block in page.get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                text = _clean("".join(span.get("text") or "" for span in line.get("spans") or []))
                if not text or _SKIP_LINE.match(text):
                    continue
                x0, y0, x1, y1 = line["bbox"]
                if y1 < _HEADER_Y or y0 > _FOOTER_Y:
                    continue
                if any(_inside((x0, y0, x1, y1), region) for region, _rows in content_tables):
                    continue
                size = max((span.get("size") or 0) for span in line["spans"])
                lines.append((y0, size, text))

        page_texts = [text for _y, _size, text in lines]
        if page_index == 0 and _looks_like_cover_page(page_texts):
            if not display_title:
                for text in page_texts:
                    if len(text) > 8 and not _COVER_NOISE.match(text) and "version" not in text.lower():
                        heading = doc.add_heading(text, level=0)
                        for run in heading.runs:
                            run.font.color.rgb = BRAND
                        wrote = True
                        break
            continue

        lines.sort(key=lambda item: item[0])
        events = [("text", y, size, text) for y, size, text in lines]
        events.extend(("table", region[1], 0, rows) for region, rows in content_tables)
        events.sort(key=lambda item: item[1])

        paragraph = None
        last_y = None
        last_size = None
        for kind, y, size, payload_item in events:
            if kind == "table":
                in_contents = False
                paragraph = None
                last_y = None
                _add_table(doc, payload_item)
                wrote = True
                continue

            text = payload_item
            if _COVER_NOISE.match(text):
                continue

            level = _heading_level(text, size)
            if level is not None:
                lowered = text.lower().strip().rstrip(":")
                nice = _SECTION_TITLES.get(lowered, text)
                in_contents = nice == "Contents"
                heading = doc.add_heading(nice, level=1 if nice == "Contents" else min(level, 2))
                for run in heading.runs:
                    run.font.color.rgb = BRAND
                paragraph = None
                last_y = y
                last_size = size
                wrote = True
                continue

            if in_contents or _is_toc_line(text):
                entry = _clean_toc_entry(text)
                if entry and entry.lower() not in {"contents", "content", "index"}:
                    doc.add_paragraph(entry, style="List Bullet")
                    wrote = True
                paragraph = None
                last_y = y
                last_size = size
                continue

            if _should_merge(paragraph, text, 99 if last_y is None else y - last_y, last_size, size):
                paragraph.add_run(" " + text)
            else:
                paragraph = doc.add_paragraph(text)
                wrote = True
            last_y = y
            last_size = size

    source.close()
    if not wrote:
        raise ValueError("This PDF has no readable text")
    out = BytesIO()
    doc.save(out)
    return out.getvalue()
