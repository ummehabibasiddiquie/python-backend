from datetime import timedelta

from flask import Blueprint, current_app, make_response, request

from config import get_db_connection
from utils.response import api_response
from utils.roster_helpers import get_role_context, reject_if_operations, reject_if_read_only
from utils.tracker_clock import (
    DAY_TARGET_HOURS,
    DAY_TARGET_MINUTES,
    clock_elapsed,
    ensure_clock_session_table,
    ensure_tracker_clock_columns,
    format_duration_label,
    serialize_session,
    session_row,
)
from utils.rework_clock import (
    ensure_rework_clock_session_table,
    ensure_rework_history_clock_columns,
    reject_if_rework_clock_blocks_production,
    rework_session_row,
    serialize_rework_session,
)
from utils.time_ist import now_ist, today_str as ist_today_str

tracker_clock_bp = Blueprint("tracker_clock", __name__)


def _cors_preflight():
    resp = make_response("", 204)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


@tracker_clock_bp.after_request
def _clock_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return response


def _user_id(data):
    raw = data.get("logged_in_user_id") or data.get("user_id")
    if not raw:
        return None, api_response(400, "logged_in_user_id is required")
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, api_response(400, "logged_in_user_id is required")


@tracker_clock_bp.route("/status", methods=["POST"])
def clock_status():
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ensure_clock_session_table(cursor)
        today = now_ist().strftime("%Y-%m-%d")

        def _fmt_stamp(stamp):
            if not stamp:
                return None
            if hasattr(stamp, "strftime"):
                return stamp.strftime("%Y-%m-%d %H:%M:%S")
            return str(stamp)[:19]

        cursor.execute(
            """
            SELECT date_time, updated_date
            FROM task_work_tracker
            WHERE user_id=%s AND is_active=1
              AND tracker_file IS NOT NULL AND TRIM(tracker_file) <> ''
              AND project_id NOT IN (7, 8)
              AND DATE(COALESCE(updated_date, date_time)) = %s
            """,
            (user_id, today),
        )
        file_at = []
        for row in cursor.fetchall() or []:
            stamp = _fmt_stamp(row.get("updated_date") or row.get("date_time"))
            if stamp:
                file_at.append(stamp)

        # All today's tracker submits (with or without file) — used for hourly production reminders.
        cursor.execute(
            """
            SELECT date_time, updated_date
            FROM task_work_tracker
            WHERE user_id=%s AND is_active=1
              AND DATE(COALESCE(updated_date, date_time)) = %s
            """,
            (user_id, today),
        )
        production_at = []
        for row in cursor.fetchall() or []:
            stamp = _fmt_stamp(row.get("updated_date") or row.get("date_time"))
            if stamp:
                production_at.append(stamp)

        conn.commit()
        return api_response(200, "Clock session", {
            "session": serialize_session(session_row(cursor, user_id), cursor),
            "file_at": file_at,
            "production_at": production_at,
        })
    except Exception as exc:
        return api_response(500, f"Failed to load clock session: {exc}")
    finally:
        cursor.close()
        conn.close()


@tracker_clock_bp.route("/in", methods=["POST"])
def clock_in():
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    try:
        project_id = int(data.get("project_id"))
        task_id = int(data.get("task_id"))
    except (TypeError, ValueError):
        return api_response(400, "Project and task are required before clock-in")
    shift = str(data.get("shift") or "DAY").strip().upper()
    if shift not in ("DAY", "NIGHT"):
        return api_response(400, "Shift must be DAY or NIGHT")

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
        ensure_clock_session_table(cursor)
        rework_block = reject_if_rework_clock_blocks_production(cursor, user_id)
        if rework_block:
            return rework_block
        existing = session_row(cursor, user_id)
        if existing and existing.get("clock_in_at") and not existing.get("clock_out_at"):
            return api_response(400, "You are already clocked in", {"session": serialize_session(existing, cursor)})
        if existing and existing.get("clock_out_at"):
            return api_response(
                400,
                "Clocked-out session is waiting to be submitted. Submit that tracker first.",
                {"session": serialize_session(existing, cursor)},
            )
        cursor.execute("SELECT task_id FROM task WHERE task_id=%s", (task_id,))
        if not cursor.fetchone():
            return api_response(404, "Task not found")
        now = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """
            INSERT INTO tracker_clock_session
            (user_id, project_id, task_id, shift, clock_in_at, clock_out_at, worked_hours, updated_at)
            VALUES (%s,%s,%s,%s,%s,NULL,NULL,%s)
            """,
            (user_id, project_id, task_id, shift, now, now),
        )
        conn.commit()
        return api_response(200, "Clocked in", {"session": serialize_session(session_row(cursor, user_id), cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to clock in: {exc}")
    finally:
        cursor.close()
        conn.close()


@tracker_clock_bp.route("/out", methods=["POST"])
def clock_out():
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ctx = get_role_context(cursor, user_id)
        read_only_err = reject_if_read_only(ctx.get("user_role_name"), ctx.get("user_role_id"))
        if read_only_err:
            return read_only_err
        ensure_clock_session_table(cursor)
        existing = session_row(cursor, user_id)
        if not existing or not existing.get("clock_in_at"):
            return api_response(400, "You are not clocked in")
        if existing.get("clock_out_at"):
            return api_response(200, "Already clocked out", {"session": serialize_session(existing, cursor)})
        now_s = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = clock_elapsed(existing["clock_in_at"], now_s)
        cursor.execute(
            """
            UPDATE tracker_clock_session
            SET clock_out_at=%s, worked_hours=%s, worked_minutes=%s, updated_at=%s
            WHERE user_id=%s
            """,
            (now_s, elapsed["worked_hours"], elapsed["worked_minutes"], now_s, user_id),
        )
        conn.commit()
        return api_response(200, "Clocked out", {"session": serialize_session(session_row(cursor, user_id), cursor)})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to clock out: {exc}")
    finally:
        cursor.close()
        conn.close()


def _duration_payload(total_minutes: int) -> dict:
    mins = max(0, int(total_minutes or 0))
    return {
        "worked_minutes": mins,
        "worked_hours": round(mins / 60.0, 2),
        "duration_label": format_duration_label(mins),
    }


@tracker_clock_bp.route("/utilization", methods=["POST"])
def clock_utilization():
    """Today's (IST) 9h utilization for the logged-in agent, by project/task (hour + minute)."""
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ensure_clock_session_table(cursor)
        ensure_tracker_clock_columns(cursor)
        ensure_rework_clock_session_table(cursor)
        ensure_rework_history_clock_columns(cursor)
        today = ist_today_str()
        cursor.execute(
            """
            SELECT
                twt.project_id,
                p.project_name,
                twt.task_id,
                t.task_name,
                SUM(
                    COALESCE(
                        twt.worked_minutes,
                        ROUND(COALESCE(twt.worked_hours, 0) * 60)
                    )
                ) AS worked_minutes,
                MIN(twt.clock_in_at) AS clock_in_at,
                MAX(twt.clock_out_at) AS clock_out_at
            FROM task_work_tracker twt
            LEFT JOIN project p ON p.project_id = twt.project_id
            LEFT JOIN task t ON t.task_id = twt.task_id
            WHERE twt.user_id = %s
              AND twt.is_active = 1
              AND (twt.worked_minutes IS NOT NULL OR twt.worked_hours IS NOT NULL)
              AND DATE(COALESCE(twt.clock_out_at, twt.updated_date, twt.date_time)) = %s
            GROUP BY twt.project_id, p.project_name, twt.task_id, t.task_name
            ORDER BY worked_minutes DESC, p.project_name, t.task_name
            """,
            (user_id, today),
        )
        rows = []
        used_minutes = 0

        def fmt(val):
            if val is None:
                return None
            if hasattr(val, "strftime"):
                return val.strftime("%Y-%m-%d %H:%M:%S")
            return str(val)[:19]

        for row in cursor.fetchall() or []:
            mins = int(row.get("worked_minutes") or 0)
            used_minutes += mins
            dur = _duration_payload(mins)
            rows.append(
                {
                    "kind": "production",
                    "label": "Production",
                    "project_id": row.get("project_id"),
                    "project_name": row.get("project_name"),
                    "task_id": row.get("task_id"),
                    "task_name": row.get("task_name"),
                    "worked_hours": dur["worked_hours"],
                    "worked_minutes": dur["worked_minutes"],
                    "duration_label": dur["duration_label"],
                    "clock_in_at": fmt(row.get("clock_in_at")),
                    "clock_out_at": fmt(row.get("clock_out_at")),
                    "is_open": False,
                }
            )

        # Completed rework/correction clock time for today (not billable — Today’s hours only).
        cursor.execute(
            """
            SELECT
                'rework' AS kind,
                qr.project_id,
                p.project_name,
                qr.task_id,
                t.task_name,
                rh.worked_minutes,
                rh.worked_hours,
                rh.clock_in_at,
                rh.clock_out_at
            FROM qc_rework_history rh
            JOIN qc_records qr ON qr.id = rh.qc_record_id
            LEFT JOIN task_work_tracker twt ON twt.tracker_id = qr.tracker_id
            LEFT JOIN project p ON p.project_id = qr.project_id
            LEFT JOIN task t ON t.task_id = qr.task_id
            WHERE (qr.agent_id = %s OR twt.user_id = %s)
              AND rh.worked_minutes IS NOT NULL
              AND DATE(COALESCE(rh.clock_out_at, rh.updated_at, rh.created_at)) = %s
            """,
            (user_id, user_id, today),
        )
        for row in cursor.fetchall() or []:
            mins = int(row.get("worked_minutes") or 0)
            if mins <= 0 and row.get("worked_hours") is not None:
                try:
                    mins = int(round(float(row["worked_hours"]) * 60))
                except (TypeError, ValueError):
                    mins = 0
            if mins <= 0:
                continue
            used_minutes += mins
            dur = _duration_payload(mins)
            rows.append(
                {
                    "kind": "rework",
                    "label": "Rework",
                    "project_id": row.get("project_id"),
                    "project_name": row.get("project_name"),
                    "task_id": row.get("task_id"),
                    "task_name": row.get("task_name"),
                    "worked_hours": dur["worked_hours"],
                    "worked_minutes": dur["worked_minutes"],
                    "duration_label": dur["duration_label"],
                    "clock_in_at": fmt(row.get("clock_in_at")),
                    "clock_out_at": fmt(row.get("clock_out_at")),
                    "is_open": False,
                }
            )

        cursor.execute(
            """
            SELECT
                'correction' AS kind,
                qr.project_id,
                p.project_name,
                qr.task_id,
                t.task_name,
                ch.worked_minutes,
                ch.worked_hours,
                ch.clock_in_at,
                ch.clock_out_at
            FROM qc_correction_history ch
            JOIN qc_records qr ON qr.id = ch.qc_record_id
            LEFT JOIN task_work_tracker twt ON twt.tracker_id = qr.tracker_id
            LEFT JOIN project p ON p.project_id = qr.project_id
            LEFT JOIN task t ON t.task_id = qr.task_id
            WHERE (qr.agent_id = %s OR twt.user_id = %s)
              AND ch.worked_minutes IS NOT NULL
              AND DATE(COALESCE(ch.clock_out_at, ch.updated_at, ch.created_at)) = %s
            """,
            (user_id, user_id, today),
        )
        for row in cursor.fetchall() or []:
            mins = int(row.get("worked_minutes") or 0)
            if mins <= 0 and row.get("worked_hours") is not None:
                try:
                    mins = int(round(float(row["worked_hours"]) * 60))
                except (TypeError, ValueError):
                    mins = 0
            if mins <= 0:
                continue
            used_minutes += mins
            dur = _duration_payload(mins)
            rows.append(
                {
                    "kind": "correction",
                    "label": "Correction",
                    "project_id": row.get("project_id"),
                    "project_name": row.get("project_name"),
                    "task_id": row.get("task_id"),
                    "task_name": row.get("task_name"),
                    "worked_hours": dur["worked_hours"],
                    "worked_minutes": dur["worked_minutes"],
                    "duration_label": dur["duration_label"],
                    "clock_in_at": fmt(row.get("clock_in_at")),
                    "clock_out_at": fmt(row.get("clock_out_at")),
                    "is_open": False,
                }
            )

        open_session = None
        session = session_row(cursor, user_id)
        if session and session.get("clock_in_at") and not session.get("clock_out_at"):
            now_s = now_ist().strftime("%Y-%m-%d %H:%M:%S")
            elapsed = clock_elapsed(session["clock_in_at"], now_s)
            proj_name = None
            task_name = None
            try:
                cursor.execute(
                    "SELECT project_name FROM project WHERE project_id=%s",
                    (session.get("project_id"),),
                )
                proj_name = (cursor.fetchone() or {}).get("project_name")
                cursor.execute(
                    "SELECT task_name FROM task WHERE task_id=%s",
                    (session.get("task_id"),),
                )
                task_name = (cursor.fetchone() or {}).get("task_name")
            except Exception:
                pass
            open_session = {
                "kind": "production",
                "label": "Production",
                "project_id": session.get("project_id"),
                "project_name": proj_name,
                "task_id": session.get("task_id"),
                "task_name": task_name,
                "worked_hours": elapsed["worked_hours"],
                "worked_minutes": elapsed["worked_minutes"],
                "duration_label": elapsed["label"],
                "clock_in_at": serialize_session(session).get("clock_in_at"),
                "clock_out_at": None,
                "is_open": True,
            }
            used_minutes += elapsed["worked_minutes"]
            rows.append(open_session)

        rework_open = None
        rework_sess = rework_session_row(cursor, user_id)
        if rework_sess and rework_sess.get("clock_in_at") and not rework_sess.get("clock_out_at"):
            now_s = now_ist().strftime("%Y-%m-%d %H:%M:%S")
            elapsed = clock_elapsed(rework_sess["clock_in_at"], now_s)
            serialized = serialize_rework_session(rework_sess, cursor) or {}
            rework_open = {
                "kind": serialized.get("work_type") or "rework",
                "label": serialized.get("label") or "Rework",
                "project_id": serialized.get("project_id"),
                "project_name": serialized.get("project_name"),
                "task_id": serialized.get("task_id"),
                "task_name": serialized.get("task_name"),
                "worked_hours": elapsed["worked_hours"],
                "worked_minutes": elapsed["worked_minutes"],
                "duration_label": elapsed["label"],
                "clock_in_at": serialized.get("clock_in_at"),
                "clock_out_at": None,
                "is_open": True,
            }
            used_minutes += elapsed["worked_minutes"]
            rows.append(rework_open)
            if open_session is None:
                open_session = rework_open

        remaining_minutes = max(0, DAY_TARGET_MINUTES - used_minutes)
        used = _duration_payload(used_minutes)
        remaining = _duration_payload(remaining_minutes)
        return api_response(
            200,
            "Today utilization",
            {
                "date": today,
                "target_hours": DAY_TARGET_HOURS,
                "target_minutes": DAY_TARGET_MINUTES,
                "used_hours": used["worked_hours"],
                "used_minutes": used["worked_minutes"],
                "used_label": used["duration_label"],
                "remaining_hours": remaining["worked_hours"],
                "remaining_minutes": remaining["worked_minutes"],
                "remaining_label": remaining["duration_label"],
                "rows": rows,
                "open_session": open_session,
                "session": serialize_session(session, cursor) if session else None,
                "rework_session": serialize_rework_session(rework_sess, cursor) if rework_sess else None,
            },
        )
    except Exception as exc:
        return api_response(500, f"Failed to load utilization: {exc}")
    finally:
        cursor.close()
        conn.close()


@tracker_clock_bp.route("/test_elapsed", methods=["POST", "OPTIONS"])
def test_elapsed():
    """Local testing only (Flask debug). Backdates clock_in_at so hours can be tested without waiting."""
    if request.method == "OPTIONS":
        return _cors_preflight()
    if not current_app.debug:
        return api_response(404, "Not found")
    data = request.get_json(silent=True) or {}
    user_id, err = _user_id(data)
    if err:
        return err
    try:
        minutes = float(data.get("minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes <= 0:
        return api_response(400, "minutes is required")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        ensure_clock_session_table(cursor)
        existing = session_row(cursor, user_id)
        if not existing or not existing.get("clock_in_at") or existing.get("clock_out_at"):
            return api_response(400, "Clock in first, then jump the timer")
        start = now_ist() - timedelta(minutes=minutes)
        start_s = start.strftime("%Y-%m-%d %H:%M:%S")
        now_s = now_ist().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """
            UPDATE tracker_clock_session
            SET clock_in_at=%s, updated_at=%s
            WHERE user_id=%s
            """,
            (start_s, now_s, user_id),
        )
        conn.commit()
        return api_response(200, "Timer jumped for testing", {"session": serialize_session(session_row(cursor, user_id))})
    except Exception as exc:
        conn.rollback()
        return api_response(500, f"Failed to jump timer: {exc}")
    finally:
        cursor.close()
        conn.close()

