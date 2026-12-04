from __future__ import annotations

from datetime import datetime

from utils.response import api_response
from utils.time_ist import now_ist

CLOCK_SESSION_SQL = """
CREATE TABLE IF NOT EXISTS tracker_clock_session (
    user_id INT NOT NULL PRIMARY KEY,
    project_id INT NOT NULL,
    task_id INT NOT NULL,
    shift VARCHAR(16) NOT NULL,
    clock_in_at DATETIME NOT NULL,
    clock_out_at DATETIME NULL,
    worked_hours DECIMAL(10,2) NULL,
    worked_minutes INT NULL,
    updated_at DATETIME NULL
)
"""

_clock_columns_ready = False
_session_columns_ready = False

# Training (7) / Sample (8): still require clock-in, but may clock out / submit without a file.
NOFILE_CLOCK_PROJECT_IDS = (7, 8)
NOFILE_CLOCK_NAMES = frozenset({"training", "sample"})
DAY_TARGET_HOURS = 9
DAY_TARGET_MINUTES = DAY_TARGET_HOURS * 60


def is_nofile_clock_project(project_id=None, project_name=None, cursor=None) -> bool:
    """True for Training/Sample — clock required, file not required to end the session."""
    try:
        if int(project_id) in NOFILE_CLOCK_PROJECT_IDS:
            return True
    except (TypeError, ValueError):
        pass
    name = (project_name or "").strip().lower()
    if not name and cursor and project_id:
        try:
            cursor.execute("SELECT project_name FROM project WHERE project_id=%s", (int(project_id),))
            row = cursor.fetchone() or {}
            name = str(row.get("project_name") or "").strip().lower()
        except Exception:
            name = ""
    return name in NOFILE_CLOCK_NAMES


# Back-compat alias (old name meant "skip clock"; now means no-file clock-out only).
def is_clock_exempt_project(project_id=None, project_name=None, cursor=None) -> bool:
    return is_nofile_clock_project(project_id=project_id, project_name=project_name, cursor=cursor)


def _column_type(cursor, table: str, column: str) -> str | None:
    cursor.execute(f"SHOW COLUMNS FROM {table} LIKE %s", (column,))
    row = cursor.fetchone()
    if not row:
        return None
    if isinstance(row, dict):
        return str(row.get("Type") or "")
    return str(row[1] if len(row) > 1 else "")


def ensure_clock_session_table(cursor) -> None:
    global _session_columns_ready
    cursor.execute(CLOCK_SESSION_SQL)
    if _session_columns_ready:
        return
    wh_type = _column_type(cursor, "tracker_clock_session", "worked_hours")
    if wh_type and "decimal" not in wh_type.lower() and "double" not in wh_type.lower() and "float" not in wh_type.lower():
        cursor.execute(
            "ALTER TABLE tracker_clock_session MODIFY COLUMN worked_hours DECIMAL(10,2) NULL"
        )
    if _column_type(cursor, "tracker_clock_session", "worked_minutes") is None:
        cursor.execute(
            "ALTER TABLE tracker_clock_session ADD COLUMN worked_minutes INT NULL AFTER worked_hours"
        )
    _session_columns_ready = True


def ensure_tracker_clock_columns(cursor) -> None:
    global _clock_columns_ready
    if _clock_columns_ready:
        return
    cursor.execute("SHOW COLUMNS FROM task_work_tracker LIKE 'clock_in_at'")
    if not cursor.fetchone():
        cursor.execute("ALTER TABLE task_work_tracker ADD COLUMN clock_in_at DATETIME NULL")
    cursor.execute("SHOW COLUMNS FROM task_work_tracker LIKE 'clock_out_at'")
    if not cursor.fetchone():
        cursor.execute("ALTER TABLE task_work_tracker ADD COLUMN clock_out_at DATETIME NULL")
    wh_type = _column_type(cursor, "task_work_tracker", "worked_hours")
    if wh_type is None:
        cursor.execute(
            "ALTER TABLE task_work_tracker ADD COLUMN worked_hours DECIMAL(10,2) NULL"
        )
    elif "decimal" not in wh_type.lower() and "double" not in wh_type.lower() and "float" not in wh_type.lower():
        cursor.execute(
            "ALTER TABLE task_work_tracker MODIFY COLUMN worked_hours DECIMAL(10,2) NULL"
        )
    if _column_type(cursor, "task_work_tracker", "worked_minutes") is None:
        cursor.execute(
            "ALTER TABLE task_work_tracker ADD COLUMN worked_minutes INT NULL AFTER worked_hours"
        )
    _clock_columns_ready = True


def _naive(dt) -> datetime:
    if isinstance(dt, datetime):
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    return datetime.strptime(str(dt)[:19], "%Y-%m-%d %H:%M:%S")


def format_duration_label(total_minutes: int) -> str:
    """10m / 1h / 1h 02m."""
    mins = max(0, int(total_minutes or 0))
    hours = mins // 60
    rem = mins % 60
    if hours <= 0:
        return f"{rem}m"
    if rem == 0:
        return f"{hours}h"
    return f"{hours}h {rem:02d}m"


def round_seconds_to_worked_minutes(total_seconds: int) -> int:
    """
    Partial-minute rounding (nearest minute, +1 only when over 30s):
    - 0 seconds → 0m
    - 1–30 seconds (under 1 minute) → 1m
    - 1–30 seconds past a whole minute → keep that minute (1h 12m 10s → 1h 12m)
    - 31–59 seconds past a whole minute → +1m (1h 12m 35s → 1h 13m)
    - exact whole minutes stay as-is
    """
    secs = max(0, int(total_seconds or 0))
    if secs <= 0:
        return 0
    whole = secs // 60
    rem = secs % 60
    if rem == 0:
        return whole
    if rem <= 30:
        return 1 if whole == 0 else whole
    return whole + 1


def clock_elapsed(clock_in_at, clock_out_at) -> dict:
    """Clock duration with 1–30s → +1m, >30s → +2m partial-minute rounding."""
    start = _naive(clock_in_at)
    end = _naive(clock_out_at)
    total_seconds = max(0, int((end - start).total_seconds()))
    total_minutes = round_seconds_to_worked_minutes(total_seconds)
    hours = total_minutes // 60
    minutes = total_minutes % 60
    hours_decimal = round(total_minutes / 60.0, 2)
    return {
        "worked_minutes": total_minutes,
        "worked_hours": hours_decimal,
        "hours": hours,
        "minutes": minutes,
        "label": format_duration_label(total_minutes),
    }


def nearest_worked_hours(clock_in_at, clock_out_at) -> float:
    """Decimal hours from exact minutes (kept name for existing call sites)."""
    return clock_elapsed(clock_in_at, clock_out_at)["worked_hours"]


def session_row(cursor, user_id: int):
    ensure_clock_session_table(cursor)
    cursor.execute(
        """
        SELECT user_id, project_id, task_id, shift, clock_in_at, clock_out_at,
               worked_hours, worked_minutes
        FROM tracker_clock_session
        WHERE user_id=%s
        """,
        (int(user_id),),
    )
    return cursor.fetchone()


def reject_if_clock_locked(cursor, user_id) -> tuple | None:
    """Block edit/delete of other trackers while clocked in. Submit (/tracker/add) clocks out itself."""
    if not user_id:
        return None
    try:
        from flask import request
        path = (request.path or "").replace("\\", "/").rstrip("/")
        if path.endswith("/tracker/add") or path.endswith("/add"):
            return None
    except Exception:
        pass
    row = session_row(cursor, int(user_id))
    if row and row.get("clock_in_at") and not row.get("clock_out_at"):
        return api_response(403, "Clock out of your current tracker session before doing anything else on Tracker")
    try:
        from utils.rework_clock import is_rework_clocked_in
        if is_rework_clocked_in(cursor, int(user_id)):
            return api_response(
                403,
                "Clock out of your rework/correction session before doing anything else on Tracker",
            )
    except Exception:
        pass
    return None


def serialize_session(row, cursor=None) -> dict | None:
    if not row:
        return None

    def fmt(val):
        if val is None:
            return None
        if hasattr(val, "strftime"):
            return val.strftime("%Y-%m-%d %H:%M:%S")
        return str(val)[:19]

    project_name = None
    task_name = None
    if cursor is not None:
        try:
            if row.get("project_id"):
                cursor.execute(
                    "SELECT project_name FROM project WHERE project_id=%s",
                    (row.get("project_id"),),
                )
                project_name = (cursor.fetchone() or {}).get("project_name")
            if row.get("task_id"):
                cursor.execute(
                    "SELECT task_name FROM task WHERE task_id=%s",
                    (row.get("task_id"),),
                )
                task_name = (cursor.fetchone() or {}).get("task_name")
        except Exception:
            pass

    worked_minutes = row.get("worked_minutes")
    worked_hours = row.get("worked_hours")
    try:
        if worked_minutes is None and worked_hours is not None:
            worked_minutes = int(round(float(worked_hours) * 60))
        if worked_hours is None and worked_minutes is not None:
            worked_hours = round(int(worked_minutes) / 60.0, 2)
    except (TypeError, ValueError):
        pass

    duration_label = None
    if worked_minutes is not None:
        try:
            duration_label = format_duration_label(int(worked_minutes))
        except (TypeError, ValueError):
            duration_label = None

    return {
        "user_id": row.get("user_id"),
        "project_id": row.get("project_id"),
        "project_name": project_name,
        "task_id": row.get("task_id"),
        "task_name": task_name,
        "shift": row.get("shift"),
        "clock_in_at": fmt(row.get("clock_in_at")),
        "clock_out_at": fmt(row.get("clock_out_at")),
        "worked_hours": float(worked_hours) if worked_hours is not None else None,
        "worked_minutes": int(worked_minutes) if worked_minutes is not None else None,
        "duration_label": duration_label,
        "server_now": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
        "is_clocked_in": bool(row.get("clock_in_at") and not row.get("clock_out_at")),
        "is_clocked_out": bool(row.get("clock_out_at")),
    }
