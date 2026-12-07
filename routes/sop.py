# routes/sop.py
# Organization SOP library: one Word document per SOP, shown as HTML.

from __future__ import annotations

import os
import re
import uuid
from io import BytesIO

import requests
from flask import Blueprint, request

from config import get_db_connection
from utils.cloudinary_utils import FOLDER_SOP, upload_to_cloudinary
from utils.docx_to_html import convert_docx_to_html
from utils.response import api_response
from utils.roster_helpers import get_role_context, now_str

sop_bp = Blueprint("sop", __name__)
MAX_SOP_FILE_MB = 25
MAX_FILE_BYTES = MAX_SOP_FILE_MB * 1024 * 1024
MAX_SOP_HTML_BYTES = 12 * 1024 * 1024
SOP_FILE_TOO_LARGE_MSG = (
    f"SOP Word file is too large. Maximum allowed size is {MAX_SOP_FILE_MB} MB. "
    "Compress or remove large screenshots and try again."
)
SOP_HTML_TOO_LARGE_MSG = (
    f"This SOP has too much content after conversion (over {MAX_SOP_HTML_BYTES // (1024 * 1024)} MB HTML). "
    "Reduce image size or count in the Word file and try again."
)
BLOCKED_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".js", ".html", ".htm",
    ".php", ".sh", ".ps1", ".vbs",
}


def _require_user(data: dict):
    logged_in_user_id = data.get("logged_in_user_id")
    if not logged_in_user_id:
        return None, api_response(400, "logged_in_user_id is required")
    try:
        return int(logged_in_user_id), None
    except (TypeError, ValueError):
        return None, api_response(400, "logged_in_user_id is required")


def _can_manage(role_name: str, role_id) -> bool:
    """Admin, Super Admin and Project Manager may add or edit. Everyone else can view."""
    name = (role_name or "").strip().lower()
    try:
        if int(role_id) in (1, 2, 3):
            return True
    except (TypeError, ValueError):
        pass
    return name in ("admin", "super admin", "project manager", "operations")


def save_org_sop_image(data: bytes, content_type: str | None) -> str:
    """Upload a screenshot from an organization SOP Word file and return its URL."""
    ct = (content_type or "").lower()
    ext = "png"
    if "jpeg" in ct or "jpg" in ct:
        ext = "jpg"
    elif "gif" in ct:
        ext = "gif"
    elif "webp" in ct:
        ext = "webp"
    stem = f"img_{uuid.uuid4().hex[:16]}"
    url, _public_id = upload_to_cloudinary(
        BytesIO(data),
        f"{FOLDER_SOP}/images",
        display_name=stem,
        resource_type="image",
    )
    return url


def _ensure_tables(cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sop_topic (
            sop_topic_id INT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(200) NOT NULL,
            description TEXT NULL,
            file_url VARCHAR(1000) NULL,
            file_name VARCHAR(255) NULL,
            html_body MEDIUMTEXT NULL,
            sort_order INT NOT NULL DEFAULT 0,
            created_by INT NULL,
            is_delete TINYINT NOT NULL DEFAULT 1,
            created_at DATETIME NULL,
            updated_at DATETIME NULL
        )
        """
    )
    cursor.execute("SHOW COLUMNS FROM sop_topic")
    have = set()
    for row in cursor.fetchall():
        field = row.get("Field") if isinstance(row, dict) else row[0]
        if field:
            have.add(str(field).lower())
    for name, ddl in (
        ("file_url", "VARCHAR(1000) NULL"),
        ("file_name", "VARCHAR(255) NULL"),
        ("html_body", "MEDIUMTEXT NULL"),
    ):
        if name.lower() in have:
            continue
        try:
            cursor.execute(f"ALTER TABLE sop_topic ADD COLUMN {name} {ddl}")
        except Exception as alter_err:
            if "duplicate" not in str(alter_err).lower():
                raise
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS sop_item (
            sop_item_id INT AUTO_INCREMENT PRIMARY KEY,
            sop_topic_id INT NOT NULL,
            title VARCHAR(250) NOT NULL,
            item_type VARCHAR(10) NOT NULL,
            link_url VARCHAR(1000) NULL,
            file_url VARCHAR(1000) NULL,
            file_name VARCHAR(255) NULL,
            sort_order INT NOT NULL DEFAULT 0,
            created_by INT NULL,
            is_delete TINYINT NOT NULL DEFAULT 1,
            created_at DATETIME NULL,
            updated_at DATETIME NULL,
            INDEX idx_sop_item_topic (sop_topic_id)
        )
        """
    )


def _load_library(cursor) -> list:
    cursor.execute(
        """
        SELECT sop_topic_id, title, description, file_url, file_name, html_body,
               sort_order, created_by, created_at, updated_at
        FROM sop_topic
        WHERE is_delete=1
        ORDER BY sort_order ASC, sop_topic_id ASC
        """
    )
    return cursor.fetchall() or []


def _guess_doc_ext(file_name: str | None, file_url: str | None) -> str:
    ext = os.path.splitext(file_name or "")[1].lower()
    if ext in (".pdf", ".docx"):
        return ext
    url = (file_url or "").split("?", 1)[0].lower()
    if url.endswith(".pdf"):
        return ".pdf"
    if url.endswith(".docx"):
        return ".docx"
    return ""


def _migrate_legacy_item_files(cursor, conn) -> int:
    """
    Old ORG SOPs stored PDFs/Word under sop_item. New UI needs html_body on sop_topic.
    For each topic still missing HTML, take the first PDF/Word item, convert, and save.
    """
    cursor.execute(
        """
        SELECT sop_topic_id, title
        FROM sop_topic
        WHERE is_delete=1
          AND (html_body IS NULL OR TRIM(html_body) = '')
        ORDER BY sort_order ASC, sop_topic_id ASC
        """
    )
    topics = cursor.fetchall() or []
    migrated = 0
    for topic in topics:
        topic_id = int(topic["sop_topic_id"])
        cursor.execute(
            """
            SELECT file_url, file_name, title
            FROM sop_item
            WHERE sop_topic_id=%s
              AND is_delete=1
              AND item_type='file'
              AND file_url IS NOT NULL
              AND TRIM(file_url) <> ''
            ORDER BY sort_order ASC, sop_item_id ASC
            """,
            (topic_id,),
        )
        chosen = None
        chosen_ext = ""
        for item in cursor.fetchall() or []:
            ext = _guess_doc_ext(item.get("file_name"), item.get("file_url"))
            if ext in (".pdf", ".docx"):
                chosen = item
                chosen_ext = ext
                break
        if not chosen:
            continue
        try:
            resp = requests.get(chosen["file_url"], timeout=120)
            resp.raise_for_status()
            raw = resp.content
            if not raw:
                continue
            if len(raw) > MAX_FILE_BYTES:
                continue
            title_hint = (
                str(topic.get("title") or chosen.get("title") or "sop").strip() or "sop"
            )
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", title_hint).strip("_")[:60] or "sop"
            if chosen_ext == ".pdf":
                from utils.pdf_to_docx import pdf_bytes_to_docx

                raw = pdf_bytes_to_docx(raw, title=title_hint)
            html_body = convert_docx_to_html(raw, save_image=save_org_sop_image)
            if len((html_body or "").encode("utf-8")) > MAX_SOP_HTML_BYTES:
                continue
            display_name = f"{stem}_{uuid.uuid4().hex[:8]}.docx"
            file_url, _public_id = upload_to_cloudinary(
                BytesIO(raw),
                FOLDER_SOP,
                display_name=display_name,
                resource_type="raw",
            )
            cursor.execute(
                """
                UPDATE sop_topic
                SET file_url=%s, file_name=%s, html_body=%s, updated_at=%s
                WHERE sop_topic_id=%s AND is_delete=1
                """,
                (file_url, f"{stem}.docx"[:255], html_body, now_str(), topic_id),
            )
            conn.commit()
            migrated += 1
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            continue
    return migrated


def _read_docx(upload):
    """Validate a Word or PDF upload. PDFs are converted and the Word file is what gets saved."""
    if not upload or not upload.filename:
        return None, None, api_response(400, "Upload a Word document (.docx) or a PDF")
    ext = os.path.splitext(upload.filename)[1].lower()
    if ext not in (".docx", ".pdf"):
        return None, None, api_response(400, "Upload a Word document (.docx) or a PDF")
    raw = upload.read()
    if not raw:
        return None, None, api_response(400, "The file is empty")
    if len(raw) > MAX_FILE_BYTES:
        return None, None, api_response(413, SOP_FILE_TOO_LARGE_MSG)
    stem = os.path.splitext(os.path.basename(upload.filename))[0][:240] or "sop"
    if ext == ".pdf":
        try:
            from utils.pdf_to_docx import pdf_bytes_to_docx
        except ImportError as import_err:
            return None, None, api_response(
                500,
                f"PDF conversion is not installed on the server ({import_err}). "
                "Install python-docx and pymupdf, or upload a .docx instead.",
            )
        try:
            raw = pdf_bytes_to_docx(raw, title=stem.replace("_", " ").strip() or None)
        except Exception as conv_err:
            return None, None, api_response(400, f"Could not convert this PDF to Word: {conv_err}")
    stored_name = f"{stem}.docx"[:255]
    return raw, stored_name, None


@sop_bp.route("/list", methods=["POST"])
def list_sops():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        _ensure_tables(cursor)
        conn.commit()
        # Promote legacy PDF/Word files from sop_item onto topics that still need HTML.
        _migrate_legacy_item_files(cursor, conn)
        topics = _load_library(cursor)
        return api_response(200, "SOP library loaded", {
            "topics": topics,
            "can_manage": _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")),
        })
    except Exception as exc:
        return api_response(500, f"Failed to load SOPs: {exc}")
    finally:
        cursor.close()
        conn.close()


@sop_bp.route("/topic/save", methods=["POST"])
def save_topic():
    if request.content_type and "multipart/form-data" in request.content_type:
        data = request.form
        upload = request.files.get("file")
    else:
        data = request.get_json(silent=True) or {}
        upload = None

    user_id, err = _require_user(data)
    if err:
        return err

    title = str(data.get("title") or "").strip()
    if not title:
        return api_response(400, "SOP title is required")
    if len(title) > 200:
        return api_response(400, "SOP title is too long")
    topic_id = data.get("sop_topic_id") or None
    if topic_id in ("", "undefined", "null"):
        topic_id = None

    file_url = None
    file_name = None
    html_body = None
    if upload and upload.filename:
        raw, file_name, file_err = _read_docx(upload)
        if file_err:
            return file_err
        try:
            html_body = convert_docx_to_html(raw, save_image=save_org_sop_image)
        except Exception as conv_err:
            return api_response(400, f"Could not convert this Word document to HTML: {conv_err}")
        if len((html_body or "").encode("utf-8")) > MAX_SOP_HTML_BYTES:
            return api_response(413, SOP_HTML_TOO_LARGE_MSG)
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.splitext(file_name)[0]).strip("_")[:60] or "sop"
        display_name = f"{stem}_{uuid.uuid4().hex[:8]}.docx"
        file_url, _public_id = upload_to_cloudinary(
            BytesIO(raw),
            FOLDER_SOP,
            display_name=display_name,
            resource_type="raw",
        )
    elif not topic_id:
        return api_response(400, "Upload a Word document (.docx) or a PDF")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit SOPs")
        _ensure_tables(cursor)
        now = now_str()
        if topic_id:
            cursor.execute(
                "SELECT sop_topic_id FROM sop_topic WHERE sop_topic_id=%s AND is_delete=1",
                (int(topic_id),),
            )
            if not cursor.fetchone():
                return api_response(404, "SOP not found")
            if html_body is not None:
                cursor.execute(
                    """
                    UPDATE sop_topic
                    SET title=%s, file_url=%s, file_name=%s, html_body=%s, updated_at=%s
                    WHERE sop_topic_id=%s AND is_delete=1
                    """,
                    (title, file_url, file_name, html_body, now, int(topic_id)),
                )
            else:
                cursor.execute(
                    """
                    UPDATE sop_topic
                    SET title=%s, updated_at=%s
                    WHERE sop_topic_id=%s AND is_delete=1
                    """,
                    (title, now, int(topic_id)),
                )
        else:
            cursor.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order FROM sop_topic")
            next_order = (cursor.fetchone() or {}).get("next_order") or 1
            cursor.execute(
                """
                INSERT INTO sop_topic (
                    title, file_url, file_name, html_body, sort_order, created_by,
                    is_delete, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s)
                """,
                (title, file_url, file_name, html_body, next_order, user_id, now, now),
            )
        conn.commit()
        return api_response(200, "SOP saved", {"topics": _load_library(cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to save SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@sop_bp.route("/topic/delete", methods=["POST"])
def delete_topic():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    topic_id = data.get("sop_topic_id")
    if not topic_id:
        return api_response(400, "sop_topic_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit SOPs")
        _ensure_tables(cursor)
        now = now_str()
        cursor.execute(
            "UPDATE sop_topic SET is_delete=0, updated_at=%s WHERE sop_topic_id=%s AND is_delete=1",
            (now, int(topic_id)),
        )
        cursor.execute(
            "UPDATE sop_item SET is_delete=0, updated_at=%s WHERE sop_topic_id=%s AND is_delete=1",
            (now, int(topic_id)),
        )
        conn.commit()
        return api_response(200, "Topic removed", {"topics": _load_library(cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to remove topic: {exc}")
    finally:
        cursor.close()
        conn.close()


def _safe_stem(filename: str) -> str:
    base = os.path.splitext(os.path.basename(filename or "sop"))[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:60]
    return f"{stem or 'sop'}_{uuid.uuid4().hex[:8]}"


@sop_bp.route("/item/save", methods=["POST"])
def save_item():
    if request.content_type and "multipart/form-data" in request.content_type:
        data = request.form
        upload = request.files.get("file")
    else:
        data = request.get_json(silent=True) or {}
        upload = None

    user_id, err = _require_user(data)
    if err:
        return err

    title = str(data.get("title") or "").strip()
    topic_id = data.get("sop_topic_id")
    item_type = str(data.get("item_type") or "").strip().lower()
    if not title:
        return api_response(400, "Title is required")
    if len(title) > 250:
        return api_response(400, "Title is too long")
    if not topic_id:
        return api_response(400, "Choose a topic")
    if item_type not in ("link", "file"):
        return api_response(400, "Choose a link or a file")

    link_url = str(data.get("link_url") or "").strip()
    if item_type == "link":
        if not link_url:
            return api_response(400, "Link is required")
        if not re.match(r"^https?://", link_url, re.I):
            return api_response(400, "Link must start with http:// or https://")
        upload = None

    file_url = None
    file_name = None
    if item_type == "file":
        if not upload or not upload.filename:
            return api_response(400, "Choose a file to upload")
        ext = os.path.splitext(upload.filename)[1].lower()
        if ext in BLOCKED_EXTENSIONS:
            return api_response(400, "This file type is not allowed")
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
        if size <= 0:
            return api_response(400, "The file is empty")
        if size > MAX_FILE_BYTES:
            return api_response(400, "File is larger than 25 MB")
        file_name = os.path.basename(upload.filename)[:255]
        # Keep the extension on the stored file so Word, PowerPoint, and PDF open it.
        display_name = f"{_safe_stem(upload.filename)}{ext}" if ext else _safe_stem(upload.filename)
        file_url, _public_id = upload_to_cloudinary(
            upload,
            FOLDER_SOP,
            display_name=display_name,
            resource_type="raw",
        )

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit SOPs")
        _ensure_tables(cursor)
        cursor.execute(
            "SELECT sop_topic_id FROM sop_topic WHERE sop_topic_id=%s AND is_delete=1",
            (int(topic_id),),
        )
        if not cursor.fetchone():
            return api_response(404, "Topic not found")
        now = now_str()
        cursor.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order FROM sop_item WHERE sop_topic_id=%s",
            (int(topic_id),),
        )
        next_order = (cursor.fetchone() or {}).get("next_order") or 1
        cursor.execute(
            """
            INSERT INTO sop_item (
                sop_topic_id, title, item_type, link_url, file_url, file_name,
                sort_order, created_by, is_delete, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
            """,
            (
                int(topic_id),
                title,
                item_type,
                link_url if item_type == "link" else None,
                file_url,
                file_name,
                next_order,
                user_id,
                now,
                now,
            ),
        )
        conn.commit()
        return api_response(200, "SOP saved", {"topics": _load_library(cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to save SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@sop_bp.route("/item/delete", methods=["POST"])
def delete_item():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    item_id = data.get("sop_item_id")
    if not item_id:
        return api_response(400, "sop_item_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit SOPs")
        _ensure_tables(cursor)
        now = now_str()
        cursor.execute(
            "UPDATE sop_item SET is_delete=0, updated_at=%s WHERE sop_item_id=%s AND is_delete=1",
            (now, int(item_id)),
        )
        if cursor.rowcount == 0:
            return api_response(404, "SOP not found")
        conn.commit()
        return api_response(200, "SOP removed", {"topics": _load_library(cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to remove SOP: {exc}")
    finally:
        cursor.close()
        conn.close()
