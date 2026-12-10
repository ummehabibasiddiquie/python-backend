# One Word SOP document per task. Converted to HTML for the Tracker sidebar.
# Live copy = approved only. Uploads land in draft until a checker role approves.

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime
from html import escape
from io import BytesIO

import time

import requests
from cloudinary.utils import api_sign_request
from flask import Blueprint, request

from config import (
    CLOUDINARY_API_KEY,
    CLOUDINARY_API_SECRET,
    CLOUDINARY_CLOUD_NAME,
    get_db_connection,
)
from utils.cloudinary_utils import FOLDER_TASK_SOP, upload_to_cloudinary
from utils.docx_to_html import convert_docx_to_html
from utils.email_utils import send_email, sop_email_allowed
from utils.response import api_response
from utils.roster_helpers import get_role_context, now_str
from utils.time_ist import IST, now_ist, today_str

task_sop_bp = Blueprint("task_sop", __name__)
# Keep in sync with TaskSopEditor.jsx MAX_SOP_FILE_MB.
# Hostinger Nginx must be >= this (client_max_body_size 30M;) or uploads fail with 413.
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
SOP_CHECKER_ROLES = {
    "admin",
    "super admin",
    "project manager",
    "assistant manager",
    "qa",
}
SOP_MAIL_ROLES = (
    "admin",
    "super admin",
    "project manager",
    "assistant manager",
    "qa",
)
SOP_MAIL_ROLE_IDS = (1, 2, 3, 4, 5)


def save_sop_image(data: bytes, content_type: str | None) -> str:
    """Upload a screenshot from the Word SOP to Cloudinary and return its URL."""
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
        f"{FOLDER_TASK_SOP}/images",
        display_name=stem,
        resource_type="image",
    )
    return url


def _require_user(data: dict):
    logged_in_user_id = data.get("logged_in_user_id")
    if not logged_in_user_id:
        return None, api_response(400, "logged_in_user_id is required")
    try:
        return int(logged_in_user_id), None
    except (TypeError, ValueError):
        return None, api_response(400, "logged_in_user_id is required")


def _can_manage(role_name: str, role_id) -> bool:
    name = (role_name or "").strip().lower()
    try:
        if int(role_id) in (1, 2, 3, 4, 5):
            return True
    except (TypeError, ValueError):
        pass
    return name in SOP_CHECKER_ROLES


def _checker_emails(cursor, exclude_user_id=None) -> list[str]:
    role_placeholders = ",".join(["%s"] * len(SOP_MAIL_ROLES))
    id_placeholders = ",".join(["%s"] * len(SOP_MAIL_ROLE_IDS))
    params = list(SOP_MAIL_ROLES) + list(SOP_MAIL_ROLE_IDS)
    exclude_sql = ""
    if exclude_user_id is not None:
        exclude_sql = " AND u.user_id <> %s"
        params.append(int(exclude_user_id))
    cursor.execute(
        f"""
        SELECT DISTINCT u.user_id, u.user_email
        FROM tfs_user u
        JOIN user_role r ON r.role_id = u.role_id
        WHERE u.is_active=1 AND u.is_delete=1
          AND u.user_email IS NOT NULL AND TRIM(u.user_email) != ''
          AND (
            LOWER(TRIM(r.role_name)) IN ({role_placeholders})
            OR u.role_id IN ({id_placeholders})
          )
          {exclude_sql}
        """,
        tuple(params),
    )
    emails = []
    seen = set()
    for row in cursor.fetchall() or []:
        email = (row.get("user_email") or "").strip()
        key = email.lower()
        if email and key not in seen:
            seen.add(key)
            emails.append(email)
    return emails


def _notify_draft_ready(cursor, task_id: int, uploaded_by: int, kind: str) -> dict:
    if not sop_email_allowed():
        print("[task_sop] draft notify skipped (local / DISABLE_SOP_EMAIL)", flush=True)
        return {"email_sent": False, "email_count": 0, "skipped": True}
    cursor.execute(
        """
        SELECT t.task_name, p.project_name, u.user_name
        FROM task t
        JOIN project p ON p.project_id = t.project_id
        LEFT JOIN tfs_user u ON u.user_id = %s
        WHERE t.task_id=%s
        """,
        (int(uploaded_by), int(task_id)),
    )
    info = cursor.fetchone() or {}
    project_name = escape(info.get("project_name") or "Project")
    task_name = escape(info.get("task_name") or f"Task {task_id}")
    who = escape(info.get("user_name") or "A checker")
    action = "updated" if kind == "updated" else "added"
    subject = f"Task SOP {action} — please approve: {project_name} / {task_name}"
    html = f"""
    <p>A task SOP was <strong>{action}</strong> and is waiting for approval.</p>
    <p>
      <strong>Project:</strong> {project_name}<br/>
      <strong>Task:</strong> {task_name}<br/>
      <strong>Added / updated by:</strong> {who}<br/>
      <strong>Date:</strong> {now_str()}
    </p>
    <p>Open HRMS → <strong>Manage → Projects &amp; Targets</strong>, open the task (yellow <strong>Waiting for approval</strong> badge), then Approve SOP. The person who added the draft cannot approve it.</p>
    """
    emails = _checker_emails(cursor, exclude_user_id=uploaded_by)
    if not emails:
        print("[task_sop] no AM/PM/Admin/Super Admin/QA emails to notify", flush=True)
        return {"email_sent": False, "email_count": 0}
    try:
        send_email(emails, subject, html)
        print(f"[task_sop] draft notify emailed {len(emails)} checkers", flush=True)
        return {"email_sent": True, "email_count": len(emails)}
    except Exception as mail_err:
        print(f"[task_sop] draft notify email failed: {mail_err}", flush=True)
        return {"email_sent": False, "email_count": 0}


def _user_email(cursor, user_id) -> str:
    if not user_id:
        return ""
    cursor.execute(
        """
        SELECT user_email FROM tfs_user
        WHERE user_id=%s AND is_active=1 AND is_delete=1
          AND user_email IS NOT NULL AND TRIM(user_email) != ''
        LIMIT 1
        """,
        (int(user_id),),
    )
    row = cursor.fetchone() or {}
    return (row.get("user_email") or "").strip()


def _notify_approved(cursor, task_id: int, approved_by: int, maker_id) -> dict:
    if not sop_email_allowed():
        print("[task_sop] approval notify skipped (local / DISABLE_SOP_EMAIL)", flush=True)
        return {"email_sent": False, "email_count": 0, "skipped": True}
    cursor.execute(
        """
        SELECT t.task_name, p.project_name, a.user_name AS approver_name
        FROM task t
        JOIN project p ON p.project_id = t.project_id
        LEFT JOIN tfs_user a ON a.user_id = %s
        WHERE t.task_id=%s
        """,
        (int(approved_by), int(task_id)),
    )
    info = cursor.fetchone() or {}
    project_name = escape(info.get("project_name") or "Project")
    task_name = escape(info.get("task_name") or f"Task {task_id}")
    who = escape(info.get("approver_name") or "A checker")
    subject = f"Task SOP approved: {project_name} / {task_name}"
    html = f"""
    <p>A task SOP has been <strong>approved</strong> and is now live for agents.</p>
    <p>
      <strong>Project:</strong> {project_name}<br/>
      <strong>Task:</strong> {task_name}<br/>
      <strong>Approved by:</strong> {who}<br/>
      <strong>Date:</strong> {now_str()}
    </p>
    <p>Agents will see this SOP in Tracker. No further action is needed unless you want to replace it with a new draft.</p>
    """
    emails = _checker_emails(cursor, exclude_user_id=None)
    seen = {e.lower() for e in emails}
    for extra_id in (approved_by, maker_id):
        extra = _user_email(cursor, extra_id)
        if extra and extra.lower() not in seen:
            emails.append(extra)
            seen.add(extra.lower())
    if not emails:
        print("[task_sop] no emails for approval notify", flush=True)
        return {"email_sent": False, "email_count": 0}
    try:
        send_email(emails, subject, html)
        print(f"[task_sop] approval notify emailed {len(emails)} people", flush=True)
        return {"email_sent": True, "email_count": len(emails)}
    except Exception as mail_err:
        print(f"[task_sop] approval notify email failed: {mail_err}", flush=True)
        return {"email_sent": False, "email_count": 0}


def _ensure_table(cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS task_sop (
            task_sop_id INT AUTO_INCREMENT PRIMARY KEY,
            task_id INT NOT NULL,
            title VARCHAR(250) NOT NULL,
            original_file_url VARCHAR(1000) NULL,
            original_file_name VARCHAR(255) NULL,
            html_body MEDIUMTEXT NULL,
            created_by INT NULL,
            updated_by INT NULL,
            is_delete TINYINT NOT NULL DEFAULT 1,
            created_at DATETIME NULL,
            updated_at DATETIME NULL,
            INDEX idx_task_sop_task (task_id)
        )
        """
    )
    cursor.execute("SHOW COLUMNS FROM task_sop")
    have = set()
    for row in cursor.fetchall():
        field = row.get("Field") if isinstance(row, dict) else row[0]
        if field:
            have.add(str(field).lower())
    for name, ddl in (
        ("draft_html_body", "MEDIUMTEXT NULL"),
        ("draft_file_url", "VARCHAR(1000) NULL"),
        ("draft_file_name", "VARCHAR(255) NULL"),
        ("draft_change_note", "VARCHAR(500) NULL"),
        ("draft_updated_by", "INT NULL"),
        ("draft_updated_at", "DATETIME NULL"),
        ("approved_by", "INT NULL"),
        ("approved_at", "DATETIME NULL"),
        ("change_note", "VARCHAR(500) NULL"),
    ):
        if name.lower() in have:
            continue
        try:
            cursor.execute(f"ALTER TABLE task_sop ADD COLUMN {name} {ddl}")
        except Exception as alter_err:
            if "duplicate" not in str(alter_err).lower():
                raise
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS task_sop_history (
            history_id INT AUTO_INCREMENT PRIMARY KEY,
            task_id INT NOT NULL,
            task_sop_id INT NULL,
            version_no INT NOT NULL DEFAULT 1,
            title VARCHAR(250) NULL,
            original_file_url VARCHAR(1000) NULL,
            original_file_name VARCHAR(255) NULL,
            html_body MEDIUMTEXT NULL,
            change_note VARCHAR(500) NULL,
            added_by INT NULL,
            added_at DATETIME NULL,
            approved_by INT NULL,
            approved_at DATETIME NULL,
            archived_by INT NULL,
            archived_at DATETIME NULL,
            INDEX idx_task_sop_history_task (task_id, version_no)
        )
        """
    )
    for tbl in ("task_sop", "task_sop_history"):
        for col_sql in (
            f"ALTER TABLE {tbl} ADD COLUMN added_by INT NULL",
            f"ALTER TABLE {tbl} ADD COLUMN added_at DATETIME NULL",
        ):
            try:
                cursor.execute(col_sql)
            except Exception as alter_err:
                if "duplicate" not in str(alter_err).lower():
                    raise
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS task_sop_ack (
            ack_id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            task_id INT NOT NULL,
            ack_key VARCHAR(120) NOT NULL,
            acked_at DATETIME NULL,
            UNIQUE KEY uq_task_sop_ack (user_id, task_id, ack_key)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS task_sop_feedback (
            feedback_id INT AUTO_INCREMENT PRIMARY KEY,
            task_id INT NOT NULL,
            feedback_date DATE NOT NULL,
            feedback_text TEXT NOT NULL,
            created_by INT NULL,
            created_at DATETIME NULL,
            is_delete TINYINT(1) NOT NULL DEFAULT 1,
            INDEX idx_task_sop_feedback_task (task_id, feedback_date, feedback_id)
        )
        """
    )
    today = today_str()
    cursor.execute(
        """
        UPDATE task_sop
        SET approved_at = COALESCE(approved_at, updated_at, created_at),
            approved_by = COALESCE(approved_by, updated_by, created_by)
        WHERE is_delete=1
          AND approved_at IS NULL
          AND html_body IS NOT NULL
          AND TRIM(html_body) <> ''
          AND (draft_html_body IS NULL OR TRIM(draft_html_body) = '')
          AND created_at IS NOT NULL
          AND DATE(created_at) < %s
        """,
        (today,),
    )
    cursor.execute(
        """
        UPDATE task_sop
        SET draft_html_body = COALESCE(NULLIF(TRIM(draft_html_body), ''), html_body),
            draft_file_url = COALESCE(draft_file_url, original_file_url),
            draft_file_name = COALESCE(draft_file_name, original_file_name),
            draft_change_note = COALESCE(NULLIF(draft_change_note, ''), NULLIF(change_note, ''), 'Initial SOP'),
            draft_updated_at = COALESCE(draft_updated_at, updated_at, created_at),
            draft_updated_by = COALESCE(draft_updated_by, updated_by, created_by),
            html_body = NULL,
            original_file_url = NULL,
            original_file_name = NULL
        WHERE is_delete=1
          AND approved_at IS NULL
          AND (
            (html_body IS NOT NULL AND TRIM(html_body) <> '')
            OR original_file_url IS NOT NULL
          )
        """
    )


def _as_ist(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=IST) if val.tzinfo is None else val.astimezone(IST)
    text = str(val).strip()
    for fmt, size in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(text[:size], fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _within_7_days(val) -> bool:
    dt = _as_ist(val)
    if not dt:
        return False
    days = (now_ist().date() - dt.date()).days
    return 0 <= days <= 7


def _fmt_notice_date(val) -> str:
    dt = _as_ist(val)
    if not dt:
        return ""
    return dt.strftime("%d %b %Y")


def _acked(cursor, user_id: int, task_id: int, ack_key: str) -> bool:
    cursor.execute(
        """
        SELECT ack_id FROM task_sop_ack
        WHERE user_id=%s AND task_id=%s AND ack_key=%s
        LIMIT 1
        """,
        (int(user_id), int(task_id), str(ack_key)[:120]),
    )
    return bool(cursor.fetchone())


def _load_feedback_for_task(cursor, task_id: int) -> list:
    cursor.execute(
        """
        SELECT f.feedback_id, f.task_id, f.feedback_date, f.feedback_text,
               f.created_by, f.created_at, u.user_name AS created_by_name
        FROM task_sop_feedback f
        LEFT JOIN tfs_user u ON u.user_id = f.created_by
        WHERE f.task_id=%s AND f.is_delete=1
        ORDER BY f.feedback_date DESC, f.feedback_id DESC
        """,
        (int(task_id),),
    )
    items = []
    for r in cursor.fetchall() or []:
        row = dict(r)
        fdate = row.get("feedback_date")
        if hasattr(fdate, "strftime"):
            row["feedback_date"] = fdate.strftime("%Y-%m-%d")
            row["feedback_date_label"] = fdate.strftime("%d %b %Y")
        else:
            s = str(fdate or "")[:10]
            row["feedback_date"] = s
            row["feedback_date_label"] = _fmt_notice_date(s) or s
        cat = row.get("created_at")
        if isinstance(cat, datetime):
            row["created_at"] = cat.strftime("%Y-%m-%d %H:%M:%S")
        items.append(row)
    return items


def _notice_for(cursor, user_id: int, sop, feedback=None):
    feedback = feedback or []
    items = []
    ack_keys = []
    if sop:
        task_id = sop["task_id"]
        if sop.get("has_draft"):
            is_new = not sop.get("has_approved")
            when = sop.get("draft_updated_at") or sop.get("created_at")
            key = f"draft:{when or sop['task_sop_id']}"
            items.append({
                "kind": "new" if is_new else "updated",
                "date": _fmt_notice_date(when),
            })
            ack_keys.append(key)
        live_at = sop.get("approved_at") or sop.get("created_at")
        if sop.get("has_approved") and _within_7_days(live_at) and not sop.get("has_draft"):
            approved_dt = _as_ist(sop.get("approved_at"))
            created_dt = _as_ist(sop.get("created_at"))
            is_update = bool(
                approved_dt
                and created_dt
                and abs((approved_dt - created_dt).total_seconds()) > 60
            )
            key = f"live:{live_at or sop['task_sop_id']}"
            items.append({
                "kind": "updated" if is_update else "new",
                "date": _fmt_notice_date(live_at),
            })
            ack_keys.append(key)

    latest_feedback = None
    if feedback:
        newest = feedback[0]
        if _within_7_days(newest.get("feedback_date")) or _within_7_days(newest.get("created_at")):
            latest_feedback = newest
            ack_keys.append(f"feedback:{newest.get('feedback_id')}")

    if not items and not latest_feedback:
        return None
    return {
        "show": True,
        "ack_keys": ack_keys,
        "items": items,
        "latest_feedback": latest_feedback,
        "feedback_count": len(feedback),
    }


def _fetch_sop_row(cursor, task_id: int):
    cursor.execute(
        """
        SELECT task_sop_id, task_id, title, original_file_url, original_file_name,
               html_body, created_by, updated_by, created_at, updated_at,
               draft_html_body, draft_file_url, draft_file_name, draft_change_note,
               draft_updated_by, draft_updated_at, approved_by, approved_at, change_note
        FROM task_sop
        WHERE task_id=%s AND is_delete=1
        ORDER BY task_sop_id DESC
        LIMIT 1
        """,
        (int(task_id),),
    )
    return cursor.fetchone()


def _move_unapproved_live_to_draft(cursor, row):
    """SOPs never approved must not look live. Copy live file into draft if needed."""
    if not row or row.get("approved_at"):
        return False
    live_html = (row.get("html_body") or "").strip()
    live_url = row.get("original_file_url")
    if not live_html and not live_url:
        return False
    draft_html = (row.get("draft_html_body") or "").strip()
    draft_url = row.get("draft_file_url")
    if not draft_html and not draft_url:
        cursor.execute(
            """
            UPDATE task_sop
            SET draft_html_body=html_body,
                draft_file_url=original_file_url,
                draft_file_name=original_file_name,
                draft_change_note=COALESCE(NULLIF(draft_change_note, ''), NULLIF(change_note, ''), 'Initial SOP'),
                draft_updated_at=COALESCE(draft_updated_at, updated_at, created_at),
                draft_updated_by=COALESCE(draft_updated_by, updated_by, created_by),
                html_body=NULL,
                original_file_url=NULL,
                original_file_name=NULL
            WHERE task_sop_id=%s
            """,
            (row["task_sop_id"],),
        )
        return True
    cursor.execute(
        """
        UPDATE task_sop
        SET html_body=NULL, original_file_url=NULL, original_file_name=NULL
        WHERE task_sop_id=%s
        """,
        (row["task_sop_id"],),
    )
    return True


def _draft_maker_id(row):
    if not row:
        return None
    for key in ("draft_updated_by", "created_by"):
        try:
            if row.get(key) is not None:
                return int(row[key])
        except (TypeError, ValueError):
            continue
    return None


def _archive_live_sop(cursor, row, archived_by, archived_at) -> None:
    """Keep the previous approved Word/HTML when a new draft is approved. No UI."""
    if not row:
        return
    has_live = bool(
        row.get("approved_at")
        and ((row.get("html_body") or "").strip() or row.get("original_file_url"))
    )
    if not has_live:
        return
    cursor.execute(
        "SELECT COALESCE(MAX(version_no), 0) AS n FROM task_sop_history WHERE task_id=%s",
        (int(row["task_id"]),),
    )
    next_no = int((cursor.fetchone() or {}).get("n") or 0) + 1
    cursor.execute(
        """
        INSERT INTO task_sop_history
        (task_id, task_sop_id, version_no, title, original_file_url, original_file_name,
         html_body, change_note, added_by, added_at, approved_by, approved_at, archived_by, archived_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            int(row["task_id"]),
            row.get("task_sop_id"),
            next_no,
            (row.get("title") or "")[:250],
            row.get("original_file_url"),
            row.get("original_file_name"),
            row.get("html_body"),
            row.get("change_note"),
            row.get("added_by") or row.get("created_by"),
            row.get("added_at") or row.get("created_at"),
            row.get("approved_by"),
            row.get("approved_at"),
            archived_by,
            archived_at,
        ),
    )


def _can_approve_draft(row, viewer_id) -> bool:
    maker = _draft_maker_id(row)
    if maker is None or viewer_id is None:
        return True
    try:
        return int(maker) != int(viewer_id)
    except (TypeError, ValueError):
        return True


def _load_for_task(cursor, task_id: int, viewer_id=None):
    row = _fetch_sop_row(cursor, int(task_id))
    if _move_unapproved_live_to_draft(cursor, row):
        row = _fetch_sop_row(cursor, int(task_id))
    return _serialize_sop(row, viewer_id)


def _serialize_sop(row, viewer_id=None):
    if not row:
        return None
    out = dict(row)
    out["has_approved"] = bool(
        row.get("approved_at")
        and ((row.get("html_body") or "").strip() or row.get("original_file_url"))
    )
    out["has_draft"] = bool((row.get("draft_html_body") or "").strip() or row.get("draft_file_url"))
    out["can_approve"] = bool(out["has_draft"] and _can_approve_draft(row, viewer_id))
    return out


def _clean_part(value: str) -> str:
    value = re.sub(r"\s+", "_", str(value or ""))
    value = re.sub(r"[^A-Za-z0-9_]", "", value)
    return (value or "NA")[:40]


def _safe_stem(filename: str) -> str:
    base = os.path.splitext(os.path.basename(filename or "sop"))[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:60]
    return f"{stem or 'task_sop'}_{uuid.uuid4().hex[:8]}"


def build_task_sop_filename(project_code: str, task_name: str, user_name: str = "") -> str:
    """Task SOP Cloudinary name: Task_ProjCode_SOP_26-Nov-2026.docx (no username)."""
    now = now_ist().replace(tzinfo=None)
    date_part = now.strftime("%d-%b-%Y")
    return (
        f"{_clean_part(task_name)}_"
        f"{_clean_part(project_code)}_"
        f"SOP_{date_part}.docx"
    )


def _task_upload_context(cursor, task_id: int, user_id: int) -> dict:
    cursor.execute(
        """
        SELECT t.task_name, p.project_name, p.project_code, u.user_name
        FROM task t
        LEFT JOIN project p ON p.project_id = t.project_id
        LEFT JOIN tfs_user u ON u.user_id = %s
        WHERE t.task_id = %s
        """,
        (int(user_id), int(task_id)),
    )
    row = cursor.fetchone() or {}
    return {
        "task_name": row.get("task_name") or "Task",
        "project_name": row.get("project_name") or "Project",
        "project_code": row.get("project_code") or row.get("project_name") or "PRJ",
        "user_name": row.get("user_name") or f"user{user_id}",
    }


def _download_docx(url: str) -> bytes:
    resp = requests.get(url, timeout=60)
    if resp.status_code >= 400:
        raise ValueError(f"Could not download SOP file from Cloudinary (HTTP {resp.status_code})")
    raw = resp.content or b""
    if not raw:
        raise ValueError("Downloaded SOP file is empty")
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(SOP_FILE_TOO_LARGE_MSG)
    return raw


@task_sop_bp.route("/get", methods=["POST"])
def get_task_sop():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        _ensure_table(cursor)
        conn.commit()
        sop = _load_for_task(cursor, int(task_id), user_id)
        feedback = _load_feedback_for_task(cursor, int(task_id))
        cursor.execute(
            """
            SELECT t.task_id, t.task_name, p.project_name
            FROM task t
            LEFT JOIN project p ON p.project_id = t.project_id
            WHERE t.task_id=%s
            LIMIT 1
            """,
            (int(task_id),),
        )
        task_info = cursor.fetchone() or None
        return api_response(200, "Task SOP loaded", {
            "sop": sop,
            "feedback": feedback,
            "task_info": task_info,
            "notice": _notice_for(cursor, user_id, sop, feedback),
            "can_manage": _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")),
        })
    except Exception as exc:
        return api_response(500, f"Failed to load task SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/cloudinary_sign", methods=["POST"])
def cloudinary_sign_task_sop():
    """
    Signed params so the browser can upload the .docx straight to Cloudinary
    (folder hrms/task_sop). Avoids Vercel 4.5 MB body limit.
    """
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")
    if not (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET):
        return api_response(500, "Cloudinary is not configured on the server")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit task SOPs")
        cursor.execute("SELECT task_id FROM task WHERE task_id=%s", (int(task_id),))
        if not cursor.fetchone():
            return api_response(404, "Task not found")

        meta = _task_upload_context(cursor, int(task_id), int(user_id))
        file_name = build_task_sop_filename(
            meta["project_code"], meta["task_name"], meta["user_name"]
        )
        # public_id is stem without extension; folder is separate
        public_id = os.path.splitext(file_name)[0]
        timestamp = int(time.time())
        params_to_sign = {
            "timestamp": timestamp,
            "folder": FOLDER_TASK_SOP,
            "public_id": public_id,
            "overwrite": 1,
        }
        signature = api_sign_request(params_to_sign, CLOUDINARY_API_SECRET)
        return api_response(200, "Cloudinary upload signature ready", {
            "cloud_name": CLOUDINARY_CLOUD_NAME,
            "api_key": CLOUDINARY_API_KEY,
            "timestamp": timestamp,
            "signature": signature,
            "folder": FOLDER_TASK_SOP,
            "public_id": public_id,
            "file_name": file_name,
            "resource_type": "raw",
            "upload_url": f"https://api.cloudinary.com/v1_1/{CLOUDINARY_CLOUD_NAME}/raw/upload",
        })
    except Exception as exc:
        return api_response(500, f"Failed to create Cloudinary signature: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/save", methods=["POST"])
def save_task_sop():
    if request.content_type and "multipart/form-data" in request.content_type:
        data = request.form
        upload = request.files.get("file")
    else:
        data = request.get_json(silent=True) or {}
        upload = None

    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")
    change_note = (data.get("change_note") or "").strip()[:500]
    cloudinary_url = (data.get("cloudinary_url") or data.get("file_url") or "").strip()
    cloudinary_name = (data.get("file_name") or data.get("cloudinary_file_name") or "").strip()

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit task SOPs")
        _ensure_table(cursor)
        cursor.execute("SELECT task_id FROM task WHERE task_id=%s", (int(task_id),))
        if not cursor.fetchone():
            return api_response(404, "Task not found")

        existing = _load_for_task(cursor, int(task_id))
        is_update = bool(existing)
        draft_file_url = existing.get("draft_file_url") if existing else None
        draft_file_name = existing.get("draft_file_name") if existing else None
        draft_html = existing.get("draft_html_body") if existing else None
        draft_note = change_note or ""
        if not draft_note:
            return api_response(400, "Please enter what changed in this SOP version")

        meta = _task_upload_context(cursor, int(task_id), int(user_id))
        hrms_name = build_task_sop_filename(
            meta["project_code"], meta["task_name"], meta["user_name"]
        )

        if cloudinary_url:
            # Browser already uploaded to Cloudinary (hrms/task_sop).
            if "res.cloudinary.com" not in cloudinary_url and "cloudinary.com" not in cloudinary_url:
                return api_response(400, "Invalid Cloudinary URL for Task SOP")
            try:
                raw = _download_docx(cloudinary_url)
                draft_html = convert_docx_to_html(raw, save_image=save_sop_image)
            except Exception as conv_err:
                return api_response(400, f"Could not process this Word document: {conv_err}")
            html_len = len((draft_html or "").encode("utf-8"))
            if html_len > MAX_SOP_HTML_BYTES:
                return api_response(413, SOP_HTML_TOO_LARGE_MSG)
            draft_file_url = cloudinary_url
            draft_file_name = (cloudinary_name or hrms_name)[:255]
        elif upload and upload.filename:
            ext = os.path.splitext(upload.filename)[1].lower()
            if ext != ".docx":
                return api_response(400, "Only a Word document (.docx) is allowed")
            raw = upload.read()
            if not raw:
                return api_response(400, "The file is empty")
            if len(raw) > MAX_FILE_BYTES:
                return api_response(413, SOP_FILE_TOO_LARGE_MSG)
            try:
                draft_html = convert_docx_to_html(raw, save_image=save_sop_image)
            except Exception as conv_err:
                return api_response(400, f"Could not convert this Word document to HTML: {conv_err}")
            html_len = len((draft_html or "").encode("utf-8"))
            if html_len > MAX_SOP_HTML_BYTES:
                return api_response(413, SOP_HTML_TOO_LARGE_MSG)
            draft_file_name = hrms_name[:255]
            draft_file_url, _public_id = upload_to_cloudinary(
                BytesIO(raw),
                FOLDER_TASK_SOP,
                display_name=hrms_name,
                resource_type="raw",
            )
        elif not (draft_html or draft_file_url):
            return api_response(400, "Upload a Word document (.docx) to save as draft")

        now = now_str()
        title = (existing or {}).get("title") or os.path.splitext(draft_file_name or "Task SOP")[0][:250]
        if existing:
            cursor.execute(
                """
                UPDATE task_sop
                SET draft_html_body=%s, draft_file_url=%s, draft_file_name=%s,
                    draft_change_note=%s, draft_updated_by=%s, draft_updated_at=%s,
                    updated_by=%s, updated_at=%s
                WHERE task_sop_id=%s AND is_delete=1
                """,
                (
                    draft_html, draft_file_url, draft_file_name, draft_note,
                    user_id, now, user_id, now, existing["task_sop_id"],
                ),
            )
        else:
            cursor.execute(
                """
                INSERT INTO task_sop (
                    task_id, title, original_file_url, original_file_name, html_body,
                    draft_html_body, draft_file_url, draft_file_name, draft_change_note,
                    draft_updated_by, draft_updated_at,
                    created_by, updated_by, is_delete, created_at, updated_at
                ) VALUES (%s,%s,NULL,NULL,NULL,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)
                """,
                (
                    int(task_id), title, draft_html, draft_file_url, draft_file_name,
                    draft_note, user_id, now, user_id, user_id, now, now,
                ),
            )
        conn.commit()
        sop = _load_for_task(cursor, int(task_id), user_id)
        mail = _notify_draft_ready(cursor, int(task_id), user_id, "updated" if is_update else "added")
        return api_response(200, "SOP saved as draft. It is not live until someone approves it.", {
            "sop": sop,
            "can_manage": True,
            "email_sent": mail.get("email_sent"),
            "email_count": mail.get("email_count"),
        })
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to save task SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/approve", methods=["POST"])
def approve_task_sop():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to approve task SOPs")
        _ensure_table(cursor)
        existing = _load_for_task(cursor, int(task_id), user_id)
        if not existing or not existing.get("has_draft"):
            return api_response(400, "There is no draft SOP to approve")
        if not existing.get("can_approve"):
            return api_response(
                403,
                "You cannot approve a SOP you added. Another Assistant Manager, Project Manager, Admin, Super Admin, or QA must approve it.",
            )

        maker_id = existing.get("draft_updated_by") or existing.get("created_by")
        maker_at = existing.get("draft_updated_at") or existing.get("created_at")
        now = now_str()
        _archive_live_sop(cursor, existing, user_id, now)
        title = os.path.splitext(existing.get("draft_file_name") or existing.get("title") or "Task SOP")[0][:250]
        cursor.execute(
            """
            UPDATE task_sop
            SET title=%s,
                html_body=%s,
                original_file_url=%s,
                original_file_name=%s,
                added_by=%s,
                added_at=%s,
                approved_by=%s,
                approved_at=%s,
                change_note=%s,
                draft_html_body=NULL,
                draft_file_url=NULL,
                draft_file_name=NULL,
                draft_change_note=NULL,
                draft_updated_by=NULL,
                draft_updated_at=NULL,
                updated_by=%s,
                updated_at=%s
            WHERE task_sop_id=%s AND is_delete=1
            """,
            (
                title,
                existing.get("draft_html_body"),
                existing.get("draft_file_url"),
                existing.get("draft_file_name"),
                maker_id,
                maker_at,
                user_id,
                now,
                existing.get("draft_change_note") or "Initial SOP",
                user_id,
                now,
                existing["task_sop_id"],
            ),
        )
        conn.commit()
        sop = _load_for_task(cursor, int(task_id), user_id)
        mail = _notify_approved(cursor, int(task_id), user_id, maker_id)
        return api_response(200, "SOP approved. Agents now see this version.", {
            "sop": sop,
            "can_manage": True,
            "email_sent": mail.get("email_sent"),
            "email_count": mail.get("email_count"),
        })
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to approve task SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/ack", methods=["POST"])
def ack_task_sop_notice():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    ack_keys = data.get("ack_keys") or []
    if not task_id:
        return api_response(400, "task_id is required")
    if isinstance(ack_keys, str):
        ack_keys = [ack_keys]
    if not ack_keys:
        return api_response(400, "ack_keys is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        _ensure_table(cursor)
        now = now_str()
        for key in ack_keys:
            cursor.execute(
                """
                INSERT INTO task_sop_ack (user_id, task_id, ack_key, acked_at)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE acked_at=VALUES(acked_at)
                """,
                (user_id, int(task_id), str(key)[:120], now),
            )
        conn.commit()
        return api_response(200, "SOP notice acknowledged")
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to save SOP acknowledgement: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/discard_draft", methods=["POST"])
def discard_draft_sop():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit task SOPs")
        _ensure_table(cursor)
        existing = _load_for_task(cursor, int(task_id))
        if not existing:
            return api_response(404, "Task SOP not found")
        now = now_str()
        if not existing.get("has_approved"):
            cursor.execute(
                "UPDATE task_sop SET is_delete=0, updated_at=%s, updated_by=%s WHERE task_sop_id=%s",
                (now, user_id, existing["task_sop_id"]),
            )
        else:
            cursor.execute(
                """
                UPDATE task_sop
                SET draft_html_body=NULL, draft_file_url=NULL, draft_file_name=NULL,
                    draft_change_note=NULL, draft_updated_by=NULL, draft_updated_at=NULL,
                    updated_by=%s, updated_at=%s
                WHERE task_sop_id=%s AND is_delete=1
                """,
                (user_id, now, existing["task_sop_id"]),
            )
        conn.commit()
        sop = _load_for_task(cursor, int(task_id))
        return api_response(200, "Draft discarded", {"sop": sop, "can_manage": True})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to discard draft: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/project_status", methods=["POST"])
def project_task_sop_status():
    """Per-task SOP flags for a project (added / draft pending)."""
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    project_id = data.get("project_id")
    if not project_id:
        return api_response(400, "project_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        _ensure_table(cursor)
        conn.commit()
        cursor.execute(
            """
            SELECT s.task_id, s.approved_at, s.html_body, s.original_file_url,
                   s.draft_html_body, s.draft_file_url
            FROM task_sop s
            JOIN task t ON t.task_id = s.task_id
            WHERE s.is_delete=1
              AND t.project_id=%s
            """,
            (int(project_id),),
        )
        statuses = []
        for row in cursor.fetchall() or []:
            has_approved = bool(
                row.get("approved_at")
                and ((row.get("html_body") or "").strip() or row.get("original_file_url"))
            )
            has_draft = bool(
                (row.get("draft_html_body") or "").strip() or row.get("draft_file_url")
            )
            if not has_approved and not has_draft:
                continue
            statuses.append(
                {
                    "task_id": row["task_id"],
                    "has_approved": has_approved,
                    "has_draft": has_draft,
                }
            )
        return api_response(200, "Project SOP status", {"statuses": statuses})
    except Exception as exc:
        return api_response(500, f"Failed to load project SOP status: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/pending", methods=["POST"])
def pending_task_sops():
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
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(200, "Pending SOP drafts", {"pending": []})
        _ensure_table(cursor)
        conn.commit()
        project_id = data.get("project_id")
        sql = """
            SELECT s.task_sop_id, s.task_id, s.draft_file_name, s.draft_file_url,
                   s.draft_html_body, s.draft_change_note, s.draft_updated_at, s.approved_at,
                   s.draft_updated_by, s.created_by,
                   t.task_name, t.project_id, p.project_name
            FROM task_sop s
            JOIN task t ON t.task_id = s.task_id
            JOIN project p ON p.project_id = t.project_id
            WHERE s.is_delete=1
              AND (s.draft_file_url IS NOT NULL OR (s.draft_html_body IS NOT NULL AND TRIM(s.draft_html_body) <> ''))
        """
        params = []
        if project_id:
            sql += " AND t.project_id=%s"
            params.append(int(project_id))
        sql += " ORDER BY s.draft_updated_at DESC, s.task_sop_id DESC"
        cursor.execute(sql, tuple(params))
        pending = []
        for row in cursor.fetchall() or []:
            item = dict(row)
            item["can_approve"] = _can_approve_draft(item, user_id)
            pending.append(item)
        return api_response(200, "Pending SOP drafts", {"pending": pending})
    except Exception as exc:
        return api_response(500, f"Failed to load pending SOP drafts: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/history", methods=["POST"])
def task_sop_history():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to view task SOP history")
        _ensure_table(cursor)
        conn.commit()

        cursor.execute(
            """
            SELECT h.history_id, h.task_id, h.task_sop_id, h.version_no, h.title,
                   h.original_file_url, h.original_file_name, h.change_note,
                   h.added_by, h.added_at,
                   h.approved_by, h.approved_at, h.archived_by, h.archived_at,
                   (h.html_body IS NOT NULL AND TRIM(h.html_body) <> '') AS has_html,
                   uadd.user_name AS added_by_name,
                   ua.user_name AS approved_by_name,
                   ur.user_name AS archived_by_name
            FROM task_sop_history h
            LEFT JOIN tfs_user uadd ON uadd.user_id = h.added_by
            LEFT JOIN tfs_user ua ON ua.user_id = h.approved_by
            LEFT JOIN tfs_user ur ON ur.user_id = h.archived_by
            WHERE h.task_id=%s
            ORDER BY h.version_no DESC, h.history_id DESC
            """,
            (int(task_id),),
        )
        rows = []
        for r in cursor.fetchall() or []:
            item = dict(r)
            item["has_html"] = bool(item.get("has_html"))
            for key in ("added_at", "approved_at", "archived_at"):
                val = item.get(key)
                if isinstance(val, datetime):
                    item[key] = val.strftime("%Y-%m-%d %H:%M:%S")
            rows.append(item)

        max_v = max((int(r.get("version_no") or 0) for r in rows), default=0)
        cursor.execute(
            """
            SELECT s.task_sop_id, s.task_id, s.title, s.original_file_url,
                   s.original_file_name, s.change_note,
                   COALESCE(s.added_by, s.created_by) AS added_by,
                   COALESCE(s.added_at, s.created_at) AS added_at,
                   s.approved_by, s.approved_at,
                   (s.html_body IS NOT NULL AND TRIM(s.html_body) <> '') AS has_html,
                   uadd.user_name AS added_by_name,
                   ua.user_name AS approved_by_name
            FROM task_sop s
            LEFT JOIN tfs_user uadd ON uadd.user_id = COALESCE(s.added_by, s.created_by)
            LEFT JOIN tfs_user ua ON ua.user_id = s.approved_by
            WHERE s.task_id=%s AND s.is_delete=1 AND s.approved_at IS NOT NULL
              AND (s.original_file_url IS NOT NULL OR (s.html_body IS NOT NULL AND TRIM(s.html_body) <> ''))
            ORDER BY s.task_sop_id DESC
            LIMIT 1
            """,
            (int(task_id),),
        )
        cur_row = cursor.fetchone()
        current = None
        if cur_row:
            current = dict(cur_row)
            current["version_no"] = max_v + 1
            current["has_html"] = bool(current.get("has_html"))
            for key in ("added_at", "approved_at"):
                val = current.get(key)
                if isinstance(val, datetime):
                    current[key] = val.strftime("%Y-%m-%d %H:%M:%S")

        return api_response(200, "Task SOP history", {"current": current, "history": rows})
    except Exception as exc:
        return api_response(500, f"Failed to load task SOP history: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/history/get", methods=["POST"])
def task_sop_history_get():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    history_id = data.get("history_id")
    if not history_id:
        return api_response(400, "history_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to view task SOP history")
        _ensure_table(cursor)
        conn.commit()

        cursor.execute(
            """
            SELECT h.history_id, h.task_id, h.version_no, h.title,
                   h.original_file_url, h.original_file_name, h.html_body,
                   h.change_note, h.approved_at, h.archived_at,
                   ua.user_name AS approved_by_name
            FROM task_sop_history h
            LEFT JOIN tfs_user ua ON ua.user_id = h.approved_by
            WHERE h.history_id=%s
            LIMIT 1
            """,
            (int(history_id),),
        )
        row = cursor.fetchone()
        if not row:
            return api_response(404, "SOP version not found")
        item = dict(row)
        for key in ("approved_at", "archived_at"):
            val = item.get(key)
            if isinstance(val, datetime):
                item[key] = val.strftime("%Y-%m-%d %H:%M:%S")
        return api_response(200, "Task SOP version", {"version": item})
    except Exception as exc:
        return api_response(500, f"Failed to load SOP version: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/restore", methods=["POST"])
def restore_task_sop_version():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    history_id = data.get("history_id")
    if not history_id:
        return api_response(400, "history_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not ctx.get("user_role_name"):
            return api_response(404, "User not found")
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to restore task SOPs")
        _ensure_table(cursor)

        cursor.execute(
            "SELECT * FROM task_sop_history WHERE history_id=%s LIMIT 1",
            (int(history_id),),
        )
        ver = cursor.fetchone()
        if not ver:
            return api_response(404, "SOP version not found")

        task_id = int(ver["task_id"])
        existing = _fetch_sop_row(cursor, task_id)
        now = now_str()
        version_no = int(ver.get("version_no") or 1)
        note = (data.get("change_note") or "").strip()
        draft_note = (note or f"Restored from v{version_no}")[:500]
        draft_html = ver.get("html_body")
        draft_url = ver.get("original_file_url")
        draft_name = ver.get("original_file_name")
        title = (ver.get("title") or (existing or {}).get("title") or "Task SOP")[:250]

        if existing:
            cursor.execute(
                """
                UPDATE task_sop
                SET draft_html_body=%s, draft_file_url=%s, draft_file_name=%s,
                    draft_change_note=%s, draft_updated_by=%s, draft_updated_at=%s,
                    updated_by=%s, updated_at=%s
                WHERE task_sop_id=%s AND is_delete=1
                """,
                (
                    draft_html, draft_url, draft_name, draft_note,
                    user_id, now, user_id, now, existing["task_sop_id"],
                ),
            )
        else:
            cursor.execute(
                """
                INSERT INTO task_sop (
                    task_id, title, original_file_url, original_file_name, html_body,
                    draft_html_body, draft_file_url, draft_file_name, draft_change_note,
                    draft_updated_by, draft_updated_at,
                    created_by, updated_by, is_delete, created_at, updated_at
                ) VALUES (%s,%s,NULL,NULL,NULL,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)
                """,
                (
                    task_id, title, draft_html, draft_url, draft_name,
                    draft_note, user_id, now, user_id, user_id, now, now,
                ),
            )
        conn.commit()
        sop = _load_for_task(cursor, task_id, user_id)
        mail = _notify_draft_ready(cursor, task_id, user_id, "updated")
        return api_response(
            200,
            f"v{version_no} restored as draft. Another checker must approve it to make it live.",
            {
                "sop": sop,
                "can_manage": True,
                "email_sent": mail.get("email_sent"),
                "email_count": mail.get("email_count"),
            },
        )
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to restore SOP version: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/delete", methods=["POST"])
def delete_task_sop():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to edit task SOPs")
        _ensure_table(cursor)
        now = now_str()
        existing = _fetch_sop_row(cursor, int(task_id))
        if existing:
            _archive_live_sop(cursor, existing, user_id, now)
        cursor.execute(
            "UPDATE task_sop SET is_delete=0, updated_at=%s, updated_by=%s WHERE task_id=%s AND is_delete=1",
            (now, user_id, int(task_id)),
        )
        conn.commit()
        return api_response(200, "Task SOP removed", {"sop": None, "can_manage": True})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to remove task SOP: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/feedback/add", methods=["POST"])
def add_task_sop_feedback():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    task_id = data.get("task_id")
    if not task_id:
        return api_response(400, "task_id is required")
    feedback_text = (data.get("feedback_text") or "").strip()
    if not feedback_text:
        return api_response(400, "Please enter the feedback or update text")
    feedback_date = (data.get("feedback_date") or "").strip() or today_str()
    try:
        datetime.strptime(feedback_date[:10], "%Y-%m-%d")
        feedback_date = feedback_date[:10]
    except ValueError:
        return api_response(400, "feedback_date must be YYYY-MM-DD")
    if feedback_date > today_str():
        return api_response(400, "Future dates are not allowed for updates and feedback")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to add task feedback")
        _ensure_table(cursor)
        now = now_str()
        cursor.execute(
            """
            INSERT INTO task_sop_feedback (task_id, feedback_date, feedback_text, created_by, created_at, is_delete)
            VALUES (%s, %s, %s, %s, %s, 1)
            """,
            (int(task_id), feedback_date, feedback_text, user_id, now),
        )
        conn.commit()
        feedback = _load_feedback_for_task(cursor, int(task_id))
        return api_response(200, "Feedback added", {"feedback": feedback})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to add feedback: {exc}")
    finally:
        cursor.close()
        conn.close()


@task_sop_bp.route("/feedback/delete", methods=["POST"])
def delete_task_sop_feedback():
    data = request.get_json(silent=True) or {}
    user_id, err = _require_user(data)
    if err:
        return err
    feedback_id = data.get("feedback_id")
    if not feedback_id:
        return api_response(400, "feedback_id is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        if not _can_manage(ctx.get("user_role_name"), ctx.get("user_role_id")):
            return api_response(403, "You do not have permission to delete task feedback")
        _ensure_table(cursor)
        cursor.execute(
            "SELECT task_id FROM task_sop_feedback WHERE feedback_id=%s AND is_delete=1 LIMIT 1",
            (int(feedback_id),),
        )
        row = cursor.fetchone()
        if not row:
            return api_response(404, "Feedback entry not found")
        task_id = int(row["task_id"])
        cursor.execute(
            "UPDATE task_sop_feedback SET is_delete=0 WHERE feedback_id=%s",
            (int(feedback_id),),
        )
        conn.commit()
        feedback = _load_feedback_for_task(cursor, task_id)
        return api_response(200, "Feedback removed", {"feedback": feedback})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to delete feedback: {exc}")
    finally:
        cursor.close()
        conn.close()
