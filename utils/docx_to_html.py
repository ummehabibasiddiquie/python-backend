# Word .docx → sanitized HTML for the agent Tracker sidebar.

from __future__ import annotations

import base64
import html as html_lib
import re
from io import BytesIO

import bleach
import mammoth

ALLOWED_TAGS = [
    "p", "br", "div", "span", "figure",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li",
    "table", "thead", "tbody", "tr", "th", "td",
    "strong", "b", "em", "i", "u", "s", "sub", "sup",
    "a", "blockquote", "hr", "pre", "img",
]
ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "td": ["colspan", "rowspan", "class"],
    "th": ["colspan", "rowspan", "class"],
    "table": ["class"],
    "thead": ["class"],
    "tbody": ["class"],
    "tr": ["class"],
    "img": ["src", "alt", "title", "width", "height"],
    "p": ["class"],
    "div": ["class"],
    "span": ["class"],
    "figure": ["class"],
    "blockquote": ["class"],
    "ol": ["class"],
    "ul": ["class"],
    "li": ["class"],
    "h1": ["class", "id"],
    "h2": ["class", "id"],
    "h3": ["class", "id"],
}

STYLE_MAP = """
p[style-name='Title'] => h1:fresh
p[style-name='Subtitle'] => p.sop-lead:fresh
p[style-name='Heading 1'] => h1:fresh
p[style-name='Heading 2'] => h2:fresh
p[style-name='Heading 3'] => h3:fresh
p[style-name='Heading 4'] => h4:fresh
p[style-name='heading 1'] => h1:fresh
p[style-name='heading 2'] => h2:fresh
p[style-name='heading 3'] => h3:fresh
p[style-name='List Number'] => ol > li:fresh
p[style-name='List Bullet'] => ul > li:fresh
p[style-name='Caption'] => p.sop-caption:fresh
p[style-name='Quote'] => blockquote:fresh
p[style-name='Intense Quote'] => blockquote.sop-callout:fresh
r[style-name='Strong'] => strong
"""


def _data_uri(data: bytes, content_type: str) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


# Require "Note:" / "Check:" style labels. Plain "Check the hours..." in a table
# must stay normal text, not a yellow callout.
_CALLOUT_RE = re.compile(
    r"<p>(?:\s*<strong>)?\s*(Note|Tip|Warning|Important|Check)\s*(?:</strong>)?\s*[:\-–]\s*(.*?)</p>",
    re.IGNORECASE | re.DOTALL,
)


_HEADER_HINTS = (
    "date of revision",
    "version no",
    "description of change",
    "created",
    "reviewed",
    "approved",
    "document title",
    "current version",
    "process step",
    "activity details",
    "terminology",
    "abbreviation",
    "definition",
    "responsibility",
    "remarks",
    "no. of pay",
    "leaves earned",
    "sequence of warning",
    "number of days",
)


def _row_text(row_html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", row_html or "")
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def _looks_like_header_row(row_html: str) -> bool:
    """Avoid promoting page-break continuation rows (dates/bullets) into blue headers."""
    text = _row_text(row_html)
    if not text:
        return False
    lower = text.lower()
    if lower.startswith(("•", "-", "*", "o.t.", "the maximum", "a maximum", "remote working")):
        return False
    if re.match(r"^\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b", lower):
        return False
    if re.match(r"^\d+(\.\d+)?\s*$", lower):
        return False
    return any(hint in lower for hint in _HEADER_HINTS)


def _promote_table_header_row(table_html: str) -> str:
    """If Word/mammoth emitted only <td>s, treat the first row as headers when it looks like one."""
    if re.search(r"<th\b", table_html, flags=re.IGNORECASE):
        return table_html
    if re.search(r"<thead\b", table_html, flags=re.IGNORECASE):
        return table_html

    first = re.search(r"<tr\b[^>]*>.*?</tr>", table_html, flags=re.IGNORECASE | re.DOTALL)
    if not first or not _looks_like_header_row(first.group(0)):
        return table_html

    def _first_row_to_th(match):
        row = match.group(0)
        row = re.sub(r"<td\b", "<th", row, flags=re.IGNORECASE)
        row = re.sub(r"</td>", "</th>", row, flags=re.IGNORECASE)
        return f"<thead>{row}</thead><tbody>"

    updated, n = re.subn(
        r"<tr\b[^>]*>.*?</tr>",
        _first_row_to_th,
        table_html,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if n:
        if re.search(r"</tbody>", updated, flags=re.IGNORECASE):
            return updated
        return re.sub(r"</table>", "</tbody></table>", updated, count=1, flags=re.IGNORECASE)
    return table_html


def _wrap_tables(html: str) -> str:
    def _one(match):
        table = match.group(0)
        table = _promote_table_header_row(table)
        if not re.search(r'class=["\'][^"\']*sop-table', table, flags=re.IGNORECASE):
            if re.search(r"<table\b[^>]*class=", table, flags=re.IGNORECASE):
                table = re.sub(
                    r"(<table\b[^>]*class=[\"'])",
                    r'\1sop-table ',
                    table,
                    count=1,
                    flags=re.IGNORECASE,
                )
            else:
                table = re.sub(
                    r"<table\b",
                    '<table class="sop-table"',
                    table,
                    count=1,
                    flags=re.IGNORECASE,
                )
        return f'<div class="sop-table-wrap">{table}</div>'

    return re.sub(
        r"<table\b[^>]*>.*?</table>",
        _one,
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )


_TOC_DOT_LINE = re.compile(
    r"<p>([^<]*?\.{3,}[^<]*?)</p>",
    re.IGNORECASE,
)


def _polish_front_matter(html: str) -> str:
    """Style Document Information / Revision History / Contents / Introduction."""
    # Turn dotted Contents leftovers into clean list items if Word emitted <p>.
    def _toc_paragraphs_to_items(match):
        text = re.sub(r"[.\u2026]{3,}", " ", match.group(1))
        text = re.sub(r"\s+\d+\s*$", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        return f"<li>{html_lib.escape(text)}</li>" if text else ""

    html = re.sub(
        r"(<(?:h1|h2)[^>]*>\s*Contents\s*</(?:h1|h2)>)(.*?)(?=<(?:h1|h2)\b)",
        lambda m: m.group(1) + _TOC_DOT_LINE.sub(_toc_paragraphs_to_items, m.group(2)),
        html,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Wrap consecutive Contents <li> items into one styled TOC list.
    html = re.sub(
        r"(<(?:h1|h2)[^>]*>\s*Contents\s*</(?:h1|h2)>)(\s*(?:<li>.*?</li>\s*)+)",
        lambda m: (
            re.sub(
                r"<(h[12])([^>]*)>",
                r'<\1\2 class="sop-index-title">',
                m.group(1),
                count=1,
                flags=re.IGNORECASE,
            )
            + f'<ul class="sop-toc">{re.sub(r"\s+", " ", m.group(2)).strip()}</ul>'
        ),
        html,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Also style Word bullet lists that already follow Contents.
    html = re.sub(
        r"(<(?:h1|h2)[^>]*>\s*Contents\s*</(?:h1|h2)>)\s*<ul(?![^>]*sop-toc)\b([^>]*)>",
        r'\1<ul class="sop-toc"\2>',
        html,
        count=1,
        flags=re.IGNORECASE,
    )
    html = re.sub(
        r"<(h[12])([^>]*)>(\s*Contents\s*)</\1>",
        r'<\1\2 class="sop-index-title">\3</\1>',
        html,
        count=1,
        flags=re.IGNORECASE,
    )
    for title in ("Document Information", "Revision History"):
        html = re.sub(
            rf"<(h[12])([^>]*)>(\s*{re.escape(title)}\s*)</\1>",
            rf'<\1\2 class="sop-index-title">\3</\1>',
            html,
            count=1,
            flags=re.IGNORECASE,
        )

    # First body paragraph under Introduction becomes a highlighted lead.
    html = re.sub(
        r"(<(?:h1|h2)[^>]*>\s*\d+\.?\s*Introduction\s*</(?:h1|h2)>)\s*<p(?![^>]*class=)([^>]*)>",
        r'\1<p class="sop-intro"\2>',
        html,
        count=1,
        flags=re.IGNORECASE,
    )
    return _add_heading_anchors(html)


def _slugify_heading(text: str) -> str:
    slug = re.sub(r"<[^>]+>", " ", text or "")
    slug = html_lib.unescape(slug).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
    return (slug[:80] or "section")


def _add_heading_anchors(html: str) -> str:
    """Give each heading an id so Contents links can jump to that section."""
    used = set()

    def _one(match):
        tag = match.group(1)
        attrs = match.group(2) or ""
        body = match.group(3) or ""
        text = re.sub(r"<[^>]+>", " ", body)
        text = re.sub(r"\s+", " ", html_lib.unescape(text)).strip()
        lowered = text.lower()
        if lowered in {"contents", "content", "index", "table of contents"}:
            return match.group(0)
        base = _slugify_heading(text)
        unique = base
        n = 2
        while unique in used:
            unique = f"{base}-{n}"
            n += 1
        used.add(unique)
        if re.search(r'\bid\s*=', attrs, flags=re.IGNORECASE):
            attrs = re.sub(r'\bid\s*=\s*["\'][^"\']*["\']', f'id="{unique}"', attrs, count=1, flags=re.IGNORECASE)
        else:
            attrs = f'{attrs} id="{unique}"'
        return f"<{tag}{attrs}>{body}</{tag}>"

    return re.sub(
        r"<(h[12])([^>]*)>(.*?)</\1>",
        _one,
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )


def enhance_sop_html(html: str) -> str:
    """Turn converted Word HTML into a readable step-by-step guide."""
    def _figure(match):
        tag = match.group(1)
        alt_match = re.search(r'\balt="([^"]*)"', tag, flags=re.IGNORECASE)
        alt = html_lib.unescape(alt_match.group(1)).strip() if alt_match else ""
        if not alt or alt.lower() in {"image", "picture", "screenshot"}:
            label = "Screenshot"
        else:
            label = alt
        return (
            f'<figure class="sop-shot">'
            f'<span class="sop-shot-label">{html_lib.escape(label)}</span>{tag}</figure>'
        )

    html = re.sub(r"(<img\b[^>]*>)", _figure, html, flags=re.IGNORECASE)

    def _callout(match):
        kind = match.group(1).strip().lower()
        body = (match.group(2) or "").strip()
        label = match.group(1).strip().title()
        return (
            f'<p class="sop-callout sop-{kind}">'
            f"<strong>{label}</strong> {body}</p>"
        )

    # Do not turn process-step wording inside tables into callouts.
    parts = re.split(r"(<table\b.*?</table>)", html, flags=re.IGNORECASE | re.DOTALL)
    for index, part in enumerate(parts):
        if part.lower().startswith("<table"):
            continue
        parts[index] = _CALLOUT_RE.sub(_callout, part)
    html = "".join(parts)
    html = re.sub(r"<ol\b(?![^>]*class=)", '<ol class="sop-steps"', html, flags=re.IGNORECASE)
    html = _wrap_tables(html)
    html = _polish_front_matter(html)
    return html


def convert_docx_to_html(file_obj, save_image=None) -> str:
    """Return sanitized HTML. Raises ValueError if the document cannot be converted.

    save_image(data: bytes, content_type: str) -> str is optional and should
    return a URL. Screenshots fall back to inline data URIs if it is missing
    or fails.
    """
    if isinstance(file_obj, (bytes, bytearray)):
        payload = bytes(file_obj)
    else:
        if hasattr(file_obj, "seek"):
            try:
                file_obj.seek(0)
            except Exception:
                pass
        payload = file_obj.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
    if not payload:
        raise ValueError("This Word document has no readable text")
    docx_buf = BytesIO(payload)

    def convert_image(image):
        opened = image.open()
        if hasattr(opened, "__enter__"):
            with opened as image_bytes:
                data = image_bytes.read()
        elif hasattr(opened, "read"):
            data = opened.read()
        else:
            data = opened
        content_type = getattr(image, "content_type", None) or "image/png"
        src = None
        if save_image:
            try:
                src = save_image(data, content_type)
            except Exception:
                src = None
        if not src:
            src = _data_uri(data, content_type)
        alt = (getattr(image, "alt_text", None) or "").strip()
        payload = {"src": src}
        if alt:
            payload["alt"] = alt
        return payload

    kwargs = {"style_map": STYLE_MAP}
    img_element = getattr(getattr(mammoth, "images", None), "img_element", None)
    if callable(img_element):
        kwargs["convert_image"] = img_element(convert_image)

    try:
        result = mammoth.convert_to_html(docx_buf, **kwargs)
    except TypeError:
        docx_buf.seek(0)
        result = mammoth.convert_to_html(docx_buf, style_map=STYLE_MAP)
    html = (result.value or "").strip()
    if not html:
        raise ValueError("This Word document has no readable text")
    cleaned = bleach.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=["http", "https", "mailto", "data"],
        strip=True,
    )
    return bleach.linkify(enhance_sop_html(cleaned), parse_email=False)
