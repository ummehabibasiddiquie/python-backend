from __future__ import annotations

from flask import Blueprint, request

from config import get_db_connection
from utils.response import api_response
from utils.roster_helpers import get_role_context, reject_if_operations, reject_if_read_only
from utils.rework_clock import (
    clear_rework_session,
    ensure_rework_clock_session_table,
    ensure_rework_history_clock_columns,
    persist_history_clock,
    reject_if_production_clock_blocks_rework,
    rework_session_row,
    serialize_rework_session,
)
from utils.tracker_clock import clock_elapsed
from utils.time_ist import now_ist

rework_clock_bp = Blueprint("rework_clock", __name__)


def _user_id(data):
    raw = data.get("logged_in_user_id") or data.get("user_id")
    if not raw:
        return None, api_response(400, "logged_in_user_id is required")
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, api_response(400, "logged_in_user_id is required")


def _norm_type(raw) -> str | None:
    t = str(raw or "").strip().lower()
    if t in ("rework", "correction"):
        return t
    return None


def _load_open_history(cursor, work_type: str, qc_record_id: int, history_id=None):
    if work_type == "rework":
        if history_id:
            cursor.execute(
                """
                SELECT qc_rework_id AS history_id, qc_record_id, rework_file_path AS file_path
                FROM qc_rework_history
                WHERE qc_rework_id=%s AND qc_record_id=%s
                """,
                (int(history_id), int(qc_record_id)),
            )
        else:
            cursor.execute(
                """
                SELECT qc_rework_id AS history_id, qc_record_id, rework_file_path AS file_path
                FROM qc_rework_history
                WHERE qc_record_id=%s AND (rework_file_path IS NULL OR TRIM(rework_file_path)='')
                ORDER BY rework_count DESC
                LIMIT 1
                """,
                (int(qc_record_id),),
            )
    else:
        if history_id:
            cursor.execute(
                """
                SELECT qc_correction_id AS history_id, qc_record_id, correction_file_path AS file_path
                FROM qc_correction_history
                WHERE qc_correction_id=%s AND qc_record_id=%s
                """,
                (int(history_id), int(qc_record_id)),
            )
        else:
            cursor.execute(
                """
                SELECT qc_correction_id AS history_id, qc_record_id, correction_file_path AS file_path
                FROM qc_correction_history
                WHERE qc_record_id=%s AND (correction_file_path IS NULL OR TRIM(correction_file_path)='')
                ORDER BY correction_count DESC
                LIMIT 1
                """,
                (int(qc_record_id),),
            )
    return cursor.fetchone()


def _qc_owned_by_agent(cursor, qc_record_id: int, user_id: int):
    cursor.execute(
        """
        SELECT qr.id AS qc_record_id, qr.project_id, qr.task_id, qr.agent_id,
               twt.user_id AS tracker_user_id
        FROM qc_records qr
        LEFT JOIN task_work_tracker twt ON twt.tracker_id = qr.tracker_id
        WHERE qr.id=%s
        """,
        (int(qc_record_id),),
    )
    row = cursor.fetchone()
    if not row:
        return None, api_response(404, "QC record not found")
    owner = row.get("agent_id") or row.get("tracker_user_id")
    try:
        if owner is not None and int(owner) != int(user_id):
            return None, api_response(403, "This QC record does not belong to you")
    except (TypeError, ValueError):
        pass
    return row, None


@rework_clock_bp.route("/status", methods=["POST"])
def rework_clock_status():
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ensure_rework_clock_session_table(cursor)
        ensure_rework_history_clock_columns(cursor)
        conn.commit()
        return api_response(
            200,
            "Rework clock session",
            {"session": serialize_rework_session(rework_session_row(cursor, user_id), cursor)},
        )
    except Exception as exc:
        return api_response(500, f"Failed to load rework clock session: {exc}")
    finally:
        cursor.close()
        conn.close()


@rework_clock_bp.route("/in", methods=["POST"])
def rework_clock_in():
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    work_type = _norm_type(data.get("type") or data.get("work_type"))
    if not work_type:
        return api_response(400, "type must be rework or correction")
    try:
        qc_record_id = int(data.get("qc_record_id") or data.get("qcId"))
    except (TypeError, ValueError):
        return api_response(400, "qc_record_id is required")
    history_id = data.get("history_id") or data.get("qc_rework_id") or data.get("qc_correction_id")
    try:
        history_id = int(history_id) if history_id not in (None, "") else None
    except (TypeError, ValueError):
        return api_response(400, "history_id is invalid")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        read_only_err = reject_if_read_only(ctx.get("user_role_name"), ctx.get("user_role_id"))
        if read_only_err:
            return read_only_err
        ops_err = reject_if_operations(ctx.get("user_role_name"), ctx.get("user_role_id"))
        if ops_err:
            return ops_err

        block = reject_if_production_clock_blocks_rework(cursor, user_id)
        if block:
            return block

        ensure_rework_clock_session_table(cursor)
        existing = rework_session_row(cursor, user_id)
        if existing and existing.get("clock_in_at") and not existing.get("clock_out_at"):
            return api_response(
                400,
                "You are already clocked in on a rework/correction session",
                {"session": serialize_rework_session(existing, cursor)},
            )

        qc_row, qc_err = _qc_owned_by_agent(cursor, qc_record_id, user_id)
        if qc_err:
            return qc_err

        hist = _load_open_history(cursor, work_type, qc_record_id, history_id)
        if not hist:
            return api_response(400, f"No open {work_type} cycle found to clock in on")
        if hist.get("file_path"):
            return api_response(400, f"This {work_type} cycle already has an uploaded file")

        now = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """
            INSERT INTO rework_clock_session
            (user_id, work_type, qc_record_id, history_id, project_id, task_id,
             clock_in_at, clock_out_at, worked_hours, worked_minutes, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,NULL,NULL,NULL,%s)
            ON DUPLICATE KEY UPDATE
              work_type=VALUES(work_type),
              qc_record_id=VALUES(qc_record_id),
              history_id=VALUES(history_id),
              project_id=VALUES(project_id),
              task_id=VALUES(task_id),
              clock_in_at=VALUES(clock_in_at),
              clock_out_at=NULL,
              worked_hours=NULL,
              worked_minutes=NULL,
              updated_at=VALUES(updated_at)
            """,
            (
                user_id,
                work_type,
                qc_record_id,
                int(hist["history_id"]),
                qc_row.get("project_id"),
                qc_row.get("task_id"),
                now,
                now,
            ),
        )
        conn.commit()
        return api_response(
            200,
            f"Clocked in for {work_type}",
            {"session": serialize_rework_session(rework_session_row(cursor, user_id), cursor)},
        )
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to clock in for rework: {exc}")
    finally:
        cursor.close()
        conn.close()


@rework_clock_bp.route("/complete", methods=["POST"])
def rework_clock_complete():
    """Clock out after successful rework/correction file upload and persist minutes on the cycle."""
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ensure_rework_clock_session_table(cursor)
        ensure_rework_history_clock_columns(cursor)
        existing = rework_session_row(cursor, user_id)
        if not existing or not existing.get("clock_in_at"):
            return api_response(400, "You are not clocked in on a rework/correction session")

        work_type = (existing.get("work_type") or "rework").strip().lower()
        history_id = int(existing["history_id"])
        now_s = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = clock_elapsed(existing["clock_in_at"], now_s)
        persist_history_clock(
            cursor,
            work_type,
            history_id,
            elapsed,
            existing["clock_in_at"],
            now_s,
        )
        clear_rework_session(cursor, user_id)
        conn.commit()
        return api_response(
            200,
            f"{work_type.title()} session completed",
            {
                "worked_minutes": elapsed["worked_minutes"],
                "worked_hours": elapsed["worked_hours"],
                "duration_label": elapsed["label"],
                "work_type": work_type,
                "history_id": history_id,
                "session": None,
            },
        )
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to complete rework clock: {exc}")
    finally:
        cursor.close()
        conn.close()


@rework_clock_bp.route("/cancel", methods=["POST"])
def rework_clock_cancel():
    """Agents cannot cancel — clock-out only after corrected file upload (/complete)."""
    return api_response(
        403,
        "Clock out only after uploading the corrected file. End session without upload is not allowed.",
    )
