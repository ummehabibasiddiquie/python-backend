from __future__ import annotations

from utils.response import api_response
from utils.time_ist import now_ist
from utils.tracker_clock import (
    clock_elapsed,
    ensure_clock_session_table,
    format_duration_label,
    session_row as production_session_row,
)

REWORK_CLOCK_SESSION_SQL = """
CREATE TABLE IF NOT EXISTS rework_clock_session (
    user_id INT NOT NULL PRIMARY KEY,
    work_type VARCHAR(16) NOT NULL,
    qc_record_id INT NOT NULL,
    history_id INT NOT NULL,
    project_id INT NULL,
    task_id INT NULL,
    clock_in_at DATETIME NOT NULL,
    clock_out_at DATETIME NULL,
    worked_hours DECIMAL(10,2) NULL,
    worked_minutes INT NULL,
    updated_at DATETIME NULL
)
"""

_session_ready = False
_history_columns_ready = False


def _column_exists(cursor, table: str, column: str) -> bool:
    cursor.execute(f"SHOW COLUMNS FROM {table} LIKE %s", (column,))
    return bool(cursor.fetchone())


def ensure_rework_clock_session_table(cursor) -> None:
    global _session_ready
    cursor.execute(REWORK_CLOCK_SESSION_SQL)
    if _session_ready:
        return
    if not _column_exists(cursor, "rework_clock_session", "worked_minutes"):
        cursor.execute(
            "ALTER TABLE rework_clock_session ADD COLUMN worked_minutes INT NULL AFTER worked_hours"
        )
    _session_ready = True


def ensure_rework_history_clock_columns(cursor) -> None:
    """Persist completed rework/correction clock time on the history cycle rows."""
    global _history_columns_ready
    if _history_columns_ready:
        return
    for table in ("qc_rework_history", "qc_correction_history"):
        if not _column_exists(cursor, table, "clock_in_at"):
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN clock_in_at DATETIME NULL")
        if not _column_exists(cursor, table, "clock_out_at"):
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN clock_out_at DATETIME NULL")
        if not _column_exists(cursor, table, "worked_hours"):
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN worked_hours DECIMAL(10,2) NULL")
        if not _column_exists(cursor, table, "worked_minutes"):
            cursor.execute(
                f"ALTER TABLE {table} ADD COLUMN worked_minutes INT NULL AFTER worked_hours"
            )
    _history_columns_ready = True


def rework_session_row(cursor, user_id: int):
    ensure_rework_clock_session_table(cursor)
    cursor.execute(
        """
        SELECT user_id, work_type, qc_record_id, history_id, project_id, task_id,
               clock_in_at, clock_out_at, worked_hours, worked_minutes
        FROM rework_clock_session
        WHERE user_id=%s
        """,
        (int(user_id),),
    )
    return cursor.fetchone()


def is_rework_clocked_in(cursor, user_id: int) -> bool:
    row = rework_session_row(cursor, user_id)
    return bool(row and row.get("clock_in_at") and not row.get("clock_out_at"))


def is_production_clocked_in(cursor, user_id: int) -> bool:
    ensure_clock_session_table(cursor)
    row = production_session_row(cursor, user_id)
    return bool(row and row.get("clock_in_at") and not row.get("clock_out_at"))


def reject_if_production_clock_blocks_rework(cursor, user_id: int):
    if is_production_clocked_in(cursor, user_id):
        return api_response(
            403,
            "Clock out of your production tracker session before starting rework or correction",
        )
    return None


def reject_if_rework_clock_blocks_production(cursor, user_id: int):
    if is_rework_clocked_in(cursor, user_id):
        return api_response(
            403,
            "Clock out of your rework/correction session before clocking in on Tracker",
        )
    return None


def serialize_rework_session(row, cursor=None) -> dict | None:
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

    work_type = (row.get("work_type") or "rework").strip().lower()
    return {
        "user_id": row.get("user_id"),
        "work_type": work_type,
        "qc_record_id": row.get("qc_record_id"),
        "history_id": row.get("history_id"),
        "project_id": row.get("project_id"),
        "project_name": project_name,
        "task_id": row.get("task_id"),
        "task_name": task_name,
        "clock_in_at": fmt(row.get("clock_in_at")),
        "clock_out_at": fmt(row.get("clock_out_at")),
        "worked_hours": float(worked_hours) if worked_hours is not None else None,
        "worked_minutes": int(worked_minutes) if worked_minutes is not None else None,
        "duration_label": duration_label,
        "server_now": now_ist().strftime("%Y-%m-%d %H:%M:%S"),
        "is_clocked_in": bool(row.get("clock_in_at") and not row.get("clock_out_at")),
        "is_clocked_out": bool(row.get("clock_out_at")),
        "kind": work_type,
        "label": "Rework" if work_type == "rework" else "Correction",
    }


def persist_history_clock(cursor, work_type: str, history_id: int, elapsed: dict, clock_in_at, clock_out_at):
    ensure_rework_history_clock_columns(cursor)
    table = "qc_rework_history" if work_type == "rework" else "qc_correction_history"
    id_col = "qc_rework_id" if work_type == "rework" else "qc_correction_id"
    cursor.execute(
        f"""
        UPDATE {table}
        SET clock_in_at=%s, clock_out_at=%s, worked_hours=%s, worked_minutes=%s
        WHERE {id_col}=%s
        """,
        (
            clock_in_at,
            clock_out_at,
            elapsed["worked_hours"],
            elapsed["worked_minutes"],
            int(history_id),
        ),
    )


def clear_rework_session(cursor, user_id: int):
    cursor.execute("DELETE FROM rework_clock_session WHERE user_id=%s", (int(user_id),))
