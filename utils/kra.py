"""
Monthly agent KRA.

The sheet is calculated from billable hours, QC scores, roster, and tracker counts.
Weekly-goal warnings (verbal / email / letter) auto-fill for information only and
do not reduce Reporting / Adherence points. Daily notes can be added when needed.
Active from SEP2026. For the current month, days are shown only through today (IST).
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from utils.qc_auto_score import AUTO_QC_DAYS_SQL
from utils.roster_helpers import (
    FULL_DAY_HOURS,
    daily_hours_for_tenure,
    parse_month_year,
    roster_day_status_label,
)
from utils.roster_metrics import apply_active_leaves_to_days, recalculate_metrics_from_days_and_leaves
from utils.time_ist import now_ist, now_str

# KRA starts from this calendar month (MonYYYY). Earlier months are not available.
KRA_GO_LIVE_MONTH = "SEP2026"
# Weekly-goal verbal/email/letter counts in the Excel sheet start from this month.
KRA_WARNINGS_START_MONTH = "NOV2026"

PRODUCTIVITY_HOURS = 9
QUALITY_MIN = 98
TRACKER_MIN = 7
TRACKER_MIN_HALF_DAY = 4

WEIGHT_PRODUCTIVITY = 33
WEIGHT_QUALITY = 33
WEIGHT_SCHEDULE = 10
WEIGHT_REPORTING = 14
WEIGHT_TIMELINESS = 10

# Up to 3 non-compliance days keeps the full 14%.
# The workbook says "3 to 6"; 3 is already covered by "up to 3", so the next band starts at 4.
REPORTING_FULL_MAX = 3
REPORTING_PARTIAL_MAX = 6
REPORTING_FULL_SCORE = 14
REPORTING_PARTIAL_SCORE = 7

LEAVE_ROSTER = "LEAVE (ROSTER)"
LEAVE_UNROSTERED = "LEAVE (UNROSTERED)"
HALF_DAY_ROSTER = "HALF DAY (ROSTER)"
HALF_DAY_UNROSTER = "HALF DAY (UNROSTERED)"
HALF_LEAVE_ATTENDANCE = (HALF_DAY_ROSTER, HALF_DAY_UNROSTER)

# Productivity and Quality: both leave types are excluded.
WORKING_ATTENDANCE = ("PRESENT", "HALF DAY", "ABSENT", "WFH", "UNROSTERED")
# Half-day roster/unrostered leave is still scored, but only as half a day.
SCORED_ATTENDANCE = WORKING_ATTENDANCE + HALF_LEAVE_ATTENDANCE
# Present / schedule column: unrostered leave still counts; roster leave does not.
SCHEDULE_WORKING_ATTENDANCE = WORKING_ATTENDANCE + (LEAVE_UNROSTERED,)
PRESENT_ATTENDANCE = ("PRESENT", "HALF DAY", "WFH")
TRACKER_ATTENDANCE = ("PRESENT", "HALF DAY", "WFH", "UNROSTERED") + HALF_LEAVE_ATTENDANCE
NON_WORKING_CALENDAR = ("", "—", "WEEK OFF", "HOLIDAY")
BLANK_ATTENDANCE = NON_WORKING_CALENDAR + (LEAVE_ROSTER, LEAVE_UNROSTERED, "LEAVE")

ROSTER_TO_KRA = {
    "Week Off": "WEEK OFF",
    "Holiday": "HOLIDAY",
    "Leave": LEAVE_ROSTER,
    "Half Day": "HALF DAY",
    "Working": "PRESENT",
}

FORMULAS = {
    "productivity_day": "YES if billable hours meet the daily target on a working day (Present, Half Day, Absent, WFH, Unrostered, Half Day Roster, Half Day Unrostered). Half-day leave uses the half-day hour target and counts as 0.5. Hours on Holiday, Leave (Roster), Leave (Unrostered), or Week Off are extra and stay blank.",
    "quality_day": "YES if QC score is 98 or above on a working day. NO if a working-day score is below 98. Half Day Roster and Half Day Unrostered count as 0.5. Holiday, both full leave types, and Week Off stay blank even if a score exists (extra work).",
    "productivity_score": "(No. of YES days / Total working days) × 33. Working days exclude both full leave types. Half Day Roster and Half Day Unrostered each count as 0.5.",
    "quality_score": "(No. of days with QC score ≥ 98 / Total working days) × 33. Working days exclude both full leave types. Half-day leave counts as 0.5.",
    "schedule_score": "(Present days / last Total Working Days) × 10. That last total drops only roster leave: full roster leave removes 1, half day roster removes 0.5. Unrostered leave, full or half, is not removed.",
    "working_days": "Productivity and Quality total working days drop every leave: roster and unrostered, full day (remove 1) and half day (remove 0.5). The last Total Working Days drops roster leave only.",
    "present_days": "Present, Half Day, and WFH count as 1. Half Day Roster and Half Day Unrostered count as 0.5.",
    "reporting": "Count Present, WFH, and Unrostered days with fewer than 7 trackers, and Half Day with fewer than 4 trackers. Half Day Roster and Half Day Unrostered with fewer than 4 trackers count as 0.5. Weekly-goal warnings (verbal / email / letter) are shown for information only and do not reduce Reporting points. 0–3 instances = 14%, 4–6 = 7%, more than 6 = 0%.",
    "timeliness": "Not filled by HRMS. Weight 10% always counts in total weightage. Earned stays blank until typed in the Excel KRA Score sheet (0–10).",
}


def parse_tenure(value) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        t = float(str(value).strip())
        if t <= 0:
            return 1.0
        if t > 1.0:
            return 1.0
        return t
    except (TypeError, ValueError):
        return None


def resolve_effective_tenure(raw_tenure, roster_rows=None, goal_row=None) -> tuple[float, float, float]:
    """
    Returns (effective_tenure, full_day_hours, half_day_hours).
    1. Checks raw_tenure from tfs_user (e.g. '0.75', '.75', '0.5').
    2. Fallback: Checks working_hours on full working days from roster_day.
    3. Fallback: Checks monthly_target / working_days from user_monthly_tracker.
    4. Default: tenure = 1.0 (9.0h full day, 4.5h half day).
    Tenure > 1 is capped at 1.0.
    """
    eff = parse_tenure(raw_tenure)
    if eff is not None:
        full = round(9.0 * eff, 3)
        half = round(full / 2.0, 3)
        return eff, full, half

    # Fallback to roster_day working_hours for full working days
    if roster_rows:
        for row in (roster_rows.values() if isinstance(roster_rows, dict) else roster_rows):
            if row.get("day_type") == "Working" and (row.get("working_type") or "Full").strip() == "Full":
                wh = _num(row.get("working_hours"))
                if wh is not None and 0 < wh <= 9.0:
                    eff = round(wh / 9.0, 2)
                    full = round(wh, 3)
                    half = round(full / 2.0, 3)
                    return eff, full, half

    # Fallback to user_monthly_tracker (monthly_target / working_days)
    if goal_row:
        mt = _num(goal_row.get("monthly_target"))
        wd = _num(goal_row.get("working_days"))
        if mt and wd and mt > 0 and wd > 0:
            daily_full = round(mt / wd, 2)
            if 0 < daily_full <= 9.0:
                eff = round(daily_full / 9.0, 2)
                full = round(daily_full, 3)
                half = round(full / 2.0, 3)
                return eff, full, half

    return 1.0, 9.0, 4.5


def daily_productivity_targets(user_tenure) -> tuple[float, float, float]:
    return resolve_effective_tenure(user_tenure)


def ensure_kra_note_table(cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS kra_day_note (
            kra_day_note_id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            work_date DATE NOT NULL,
            note VARCHAR(500) NULL,
            updated_by INT NULL,
            updated_date DATETIME NULL,
            UNIQUE KEY uq_kra_day_note (user_id, work_date)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


def ensure_kra_month_input_table(cursor) -> None:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS kra_month_input (
            kra_month_input_id INT AUTO_INCREMENT PRIMARY KEY,
            user_id INT NOT NULL,
            month_year VARCHAR(12) NOT NULL,
            verbal_warnings INT NOT NULL DEFAULT 0,
            email_warnings INT NOT NULL DEFAULT 0,
            letter_warnings INT NOT NULL DEFAULT 0,
            timeliness_percent DECIMAL(5,2) NULL,
            warnings_overridden TINYINT NOT NULL DEFAULT 0,
            updated_by INT NULL,
            updated_date DATETIME NULL,
            UNIQUE KEY uq_kra_month_input (user_id, month_year)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    cursor.execute("SHOW COLUMNS FROM kra_month_input LIKE 'warnings_overridden'")
    if not cursor.fetchone():
        cursor.execute(
            "ALTER TABLE kra_month_input "
            "ADD COLUMN warnings_overridden TINYINT NOT NULL DEFAULT 0"
        )


def _num(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date_key(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def normalize_attendance(status: str) -> str:
    value = (status or "").strip()
    if not value:
        return ""
    upper = value.upper()
    if upper == "LEAVE":
        return LEAVE_ROSTER
    return upper


def roster_attendance(day_type, working_type, is_half_day, is_rostered=1) -> str:
    label = roster_day_status_label(day_type, working_type, is_half_day)
    rostered = int(is_rostered if is_rostered is not None else 1) != 0
    # Half-day leave cuts 0.5. A half working day stays HALF DAY.
    if label == "Half Day Leave":
        return HALF_DAY_ROSTER if rostered else HALF_DAY_UNROSTER
    status = normalize_attendance(ROSTER_TO_KRA.get(label, ""))
    # Leave already on the roster is always Leave (Roster). Unrostered is only when marked 0.
    if status == LEAVE_ROSTER and not rostered:
        return LEAVE_UNROSTERED
    return status


def _half_leave(attendance: str) -> bool:
    return normalize_attendance(attendance) in HALF_LEAVE_ATTENDANCE


def working_units(attendance: str) -> float:
    status = normalize_attendance(attendance)
    if _half_leave(status):
        return 0.5
    return 1.0 if status in WORKING_ATTENDANCE else 0.0


def present_units(attendance: str) -> float:
    status = normalize_attendance(attendance)
    if _half_leave(status):
        return 0.5
    return 1.0 if status in PRESENT_ATTENDANCE else 0.0


def schedule_units(attendance: str) -> float:
    status = normalize_attendance(attendance)
    if status == HALF_DAY_ROSTER:
        return 0.5
    if status == HALF_DAY_UNROSTER:
        return 1.0
    return 1.0 if status in SCHEDULE_WORKING_ATTENDANCE else 0.0


def productivity_flag(attendance: str, billable_hours, required_hours: float = PRODUCTIVITY_HOURS) -> str | None:
    if normalize_attendance(attendance) not in SCORED_ATTENDANCE:
        return None
    hours = _num(billable_hours)
    compare = hours if hours is not None else 0
    return "YES" if compare >= required_hours else "NO"


def quality_flag(qc_score, attendance: str | None = None) -> str | None:
    if attendance and normalize_attendance(attendance) not in SCORED_ATTENDANCE:
        return None
    score = _num(qc_score)
    if score is None:
        return None
    return "YES" if score >= QUALITY_MIN else "NO"


def is_working_day(attendance: str) -> bool:
    return normalize_attendance(attendance) in WORKING_ATTENDANCE


def is_schedule_working_day(attendance: str) -> bool:
    return normalize_attendance(attendance) in SCHEDULE_WORKING_ATTENDANCE


def is_present_day(attendance: str) -> bool:
    return normalize_attendance(attendance) in PRESENT_ATTENDANCE


def is_low_tracker_day(attendance: str, tracker_count) -> bool:
    attendance = normalize_attendance(attendance)
    if attendance not in TRACKER_ATTENDANCE:
        return False
    count = int(_num(tracker_count) or 0)
    limit = TRACKER_MIN_HALF_DAY if attendance == "HALF DAY" or _half_leave(attendance) else TRACKER_MIN
    return count < limit


def reporting_score(low_tracker_days: float, verbal: int = 0, email: int = 0, letter: int = 0) -> dict:
    # Warnings stay visible on the KRA sheet for info only — they must not reduce Reporting points.
    _ = (verbal, email, letter)
    instances = float(low_tracker_days or 0)
    if instances <= REPORTING_FULL_MAX:
        earned = REPORTING_FULL_SCORE
        band = f"0–{REPORTING_FULL_MAX} instances = {REPORTING_FULL_SCORE}%"
    elif instances <= REPORTING_PARTIAL_MAX:
        earned = REPORTING_PARTIAL_SCORE
        band = f"4–{REPORTING_PARTIAL_MAX} instances = {REPORTING_PARTIAL_SCORE}%"
    else:
        earned = 0
        band = f"more than {REPORTING_PARTIAL_MAX} instances = 0%"
    return {
        "low_tracker_days": int(low_tracker_days or 0),
        "warning_instances": 0,
        "instances": instances,
        "earned": earned,
        "band": band,
    }


def _week_mondays(start: date, end: date) -> list[date]:
    day = start - timedelta(days=start.weekday())
    mondays = []
    while day <= end:
        mondays.append(day)
        day += timedelta(days=7)
    return mondays


def _week_goal_hours(days: list[dict], leaves: list[dict], tenure) -> float:
    if not days:
        return 0.0
    merged = apply_active_leaves_to_days(days, leaves)
    hours = float(recalculate_metrics_from_days_and_leaves(merged, leaves)["monthly_target_hours"] or 0)
    if not any((d.get("day_type") or "") == "Working" for d in days):
        hours = hours * daily_hours_for_tenure(tenure) / FULL_DAY_HOURS
    return round(hours, 2)


def auto_warning_counts(
    cursor,
    user_id: int,
    tenure,
    month_start: date,
    month_end: date,
    as_of: date | None = None,
) -> dict:
    """Verbal / email / letter points from completed weeks that start in this month.

    Prior weeks are used only to measure the consecutive streak.
    The current week is ignored until Sunday.
    """
    as_of = as_of or month_end
    look_from = month_start - timedelta(weeks=12)
    look_from = look_from - timedelta(days=look_from.weekday())
    mondays = _week_mondays(look_from, month_end)
    range_end = mondays[-1] + timedelta(days=6) if mondays else month_end
    uid = int(user_id)

    cursor.execute(
        """
        SELECT rm.user_id, rd.roster_date, rd.day_type, rd.working_type, rd.working_hours,
               rd.holiday_id, rd.leave_id
        FROM roster_day rd
        JOIN roster_month rm ON rm.roster_month_id = rd.roster_month_id AND rm.is_active = 1
        WHERE rd.is_active = 1 AND rd.roster_date BETWEEN %s AND %s AND rm.user_id = %s
        ORDER BY rd.roster_date
        """,
        (look_from, range_end, uid),
    )
    days_by_week: dict[date, list[dict]] = defaultdict(list)
    for row in cursor.fetchall() or []:
        if (row.get("day_type") or "").strip() == "PreJoin":
            continue
        work_date = _date_key(row.get("roster_date"))
        if not work_date:
            continue
        monday = work_date - timedelta(days=work_date.weekday())
        days_by_week[monday].append(row)

    cursor.execute(
        """
        SELECT rm.user_id, rl.leave_id, rl.start_date, rl.end_date, rl.affect_target, rl.is_half_day,
               rl.is_rostered, rl.leave_type, rl.is_active
        FROM roster_leave rl
        JOIN roster_month rm ON rm.roster_month_id = rl.roster_month_id AND rm.is_active = 1
        WHERE rl.is_active = 1 AND rl.start_date <= %s AND rl.end_date >= %s AND rm.user_id = %s
        """,
        (range_end, look_from, uid),
    )
    leaves = list(cursor.fetchall() or [])

    cursor.execute(
        """
        SELECT DATE(CAST(date_time AS DATETIME)) AS work_date,
               COALESCE(SUM(production / NULLIF(tenure_target, 0)), 0) AS hours
        FROM task_work_tracker
        WHERE is_active = 1 AND user_id = %s AND DATE(CAST(date_time AS DATETIME)) BETWEEN %s AND %s
        GROUP BY DATE(CAST(date_time AS DATETIME))
        """,
        (uid, look_from, range_end),
    )
    hours_by_day = {}
    for row in cursor.fetchall() or []:
        key = _date_key(row.get("work_date"))
        if key:
            hours_by_day[key] = float(row.get("hours") or 0)

    cursor.execute(
        """
        SELECT DATE(`date`) AS work_date, COALESCE(SUM(assigned_hours), 0) AS hours
        FROM temp_qc
        WHERE user_id = %s AND DATE(`date`) BETWEEN %s AND %s
        GROUP BY DATE(`date`)
        """,
        (uid, look_from, range_end),
    )
    assigned_by_day = {}
    for row in cursor.fetchall() or []:
        key = _date_key(row.get("work_date"))
        if key:
            assigned_by_day[key] = float(row.get("hours") or 0)

    missed_by_week: dict[date, bool | None] = {}
    for monday in mondays:
        week_end = monday + timedelta(days=6)
        week_goal = _week_goal_hours(days_by_week.get(monday, []), leaves, tenure)
        if week_goal <= 0:
            assigned = 0.0
            day = monday
            while day <= week_end:
                assigned += assigned_by_day.get(day, 0.0)
                day += timedelta(days=1)
            week_goal = round(assigned, 2)
        if week_goal <= 0:
            missed_by_week[monday] = None
            continue
        done = 0.0
        day = monday
        while day <= week_end:
            done += hours_by_day.get(day, 0.0)
            day += timedelta(days=1)
        missed_by_week[monday] = (round(done, 2) / week_goal * 100) < 90.0

    verbal = email = letter = 0
    for monday in mondays:
        week_end = monday + timedelta(days=6)
        if monday < month_start or monday > month_end:
            continue
        if week_end > as_of:
            continue
        if missed_by_week.get(monday) is not True:
            continue
        streak = 0
        cursor_day = monday
        while cursor_day >= look_from:
            flag = missed_by_week.get(cursor_day)
            if flag is True:
                streak += 1
                cursor_day -= timedelta(days=7)
            elif flag is None:
                cursor_day -= timedelta(days=7)
            else:
                break
        # 2 weeks = verbal 1; 3rd week = email 2; 4th week = letter 3.
        if streak == 2:
            verbal = 1
        elif streak == 3:
            email = 2
        elif streak >= 4:
            letter = 3
    return {"verbal_warnings": verbal, "email_warnings": email, "letter_warnings": letter}


def load_kra_month_input(cursor, user_id: int, month_year: str) -> dict | None:
    ensure_kra_month_input_table(cursor)
    cursor.execute(
        """
        SELECT verbal_warnings, email_warnings, letter_warnings, timeliness_percent, warnings_overridden
        FROM kra_month_input
        WHERE user_id = %s AND month_year = %s
        LIMIT 1
        """,
        (int(user_id), month_year),
    )
    return cursor.fetchone()


def save_kra_month_warnings(
    cursor,
    actor_id: int,
    user_id: int,
    month_year: str,
    verbal: int,
    email: int,
    letter: int,
    *,
    overridden: bool,
) -> None:
    ensure_kra_month_input_table(cursor)
    cursor.execute(
        """
        INSERT INTO kra_month_input
            (user_id, month_year, verbal_warnings, email_warnings, letter_warnings,
             warnings_overridden, updated_by, updated_date)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            verbal_warnings=VALUES(verbal_warnings),
            email_warnings=VALUES(email_warnings),
            letter_warnings=VALUES(letter_warnings),
            warnings_overridden=VALUES(warnings_overridden),
            updated_by=VALUES(updated_by),
            updated_date=VALUES(updated_date)
        """,
        (
            int(user_id),
            month_year,
            max(0, int(verbal or 0)),
            max(0, int(email or 0)),
            max(0, int(letter or 0)),
            1 if overridden else 0,
            int(actor_id),
            now_str(),
        ),
    )


def _ratio_score(numerator: float, denominator: float, weight: float) -> float | None:
    if not denominator:
        return None
    return round((numerator / denominator) * weight, 2)


def _index_by_date(rows, date_field: str) -> dict[date, dict]:
    out = {}
    for row in rows or []:
        key = _date_key(row.get(date_field))
        if key:
            out[key] = row
    return out


def kra_period_end(year: int, month: int, today: date | None = None) -> date:
    """Last day included in the KRA sheet for that month (today for the current month)."""
    month_end = date(year, month, calendar.monthrange(year, month)[1])
    today = today or now_ist().date()
    if (year, month) == (today.year, today.month):
        return min(month_end, today)
    return month_end


def is_kra_month_allowed(month_year: str) -> bool:
    try:
        year, month = parse_month_year(month_year)
        go_year, go_month = parse_month_year(KRA_GO_LIVE_MONTH)
    except ValueError:
        return False
    return (year, month) >= (go_year, go_month)


def warnings_apply_for_month(month_year: str) -> bool:
    try:
        year, month = parse_month_year(month_year)
        start_year, start_month = parse_month_year(KRA_WARNINGS_START_MONTH)
    except ValueError:
        return False
    return (year, month) >= (start_year, start_month)


def warnings_streak_start_monday() -> date:
    """First Monday of the month consecutive misses start counting (November 2026)."""
    year, month = parse_month_year(KRA_WARNINGS_START_MONTH)
    first = date(year, month, 1)
    return first + timedelta(days=(7 - first.weekday()) % 7)


def build_kra_report(cursor, user_id: int, year: int, month: int, month_year: str) -> dict:
    ensure_kra_note_table(cursor)
    ensure_kra_month_input_table(cursor)
    start = date(year, month, 1)
    today = now_ist().date()
    end = kra_period_end(year, month, today)

    cursor.execute(
        """
        SELECT u.user_id, u.user_name, u.user_tenure, t.team_name
        FROM tfs_user u
        LEFT JOIN team t ON t.team_id = u.team_id
        WHERE u.user_id = %s
        LIMIT 1
        """,
        (int(user_id),),
    )
    user = cursor.fetchone() or {}
    raw_tenure = user.get("user_tenure")
    effective_tenure, full_day_hours, half_day_hours = daily_productivity_targets(raw_tenure)

    cursor.execute(
        """
        SELECT
            DATE(CAST(twt.date_time AS DATETIME)) AS work_date,
            ROUND(SUM(COALESCE(twt.production, 0) / NULLIF(twt.tenure_target, 0)), 2) AS billable_hours,
            COUNT(*) AS tracker_count
        FROM task_work_tracker twt
        WHERE twt.user_id = %s
          AND twt.is_active != 0
          AND DATE(CAST(twt.date_time AS DATETIME)) BETWEEN %s AND %s
        GROUP BY DATE(CAST(twt.date_time AS DATETIME))
        """,
        (int(user_id), start, end),
    )
    billable = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        """
        SELECT
            DATE(rd.roster_date) AS work_date,
            rd.day_type,
            rd.working_type,
            rd.working_hours,
            COALESCE(rl.is_half_day, 0) AS is_half_day,
            COALESCE(rl.is_rostered, 1) AS is_rostered
        FROM roster_month rm
        JOIN roster_day rd
          ON rd.roster_month_id = rm.roster_month_id
         AND rd.is_active = 1
        LEFT JOIN roster_leave rl
          ON rl.leave_id = rd.leave_id
         AND rl.is_active = 1
        WHERE rm.user_id = %s
          AND rm.is_active = 1
          AND UPPER(rm.month_year) = UPPER(%s)
        """,
        (int(user_id), month_year),
    )
    roster = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        """
        SELECT
            DATE(date_of_file_submission) AS work_date,
            ROUND(AVG(qc_score), 2) AS qc_score
        FROM qc_records
        WHERE agent_id = %s
          AND qc_score IS NOT NULL
          AND DATE(date_of_file_submission) BETWEEN %s AND %s
        GROUP BY DATE(date_of_file_submission)
        """,
        (int(user_id), start, end),
    )
    qc_records = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        """
        SELECT `date` AS work_date, qc_score
        FROM temp_qc
        WHERE user_id = %s
          AND `date` BETWEEN %s AND %s
        """,
        (int(user_id), start.isoformat(), end.isoformat()),
    )
    temp_qc = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        f"""
        SELECT work_date, auto_qc_score
        FROM ({AUTO_QC_DAYS_SQL}) auto_qc
        WHERE auto_qc.user_id = %s
          AND auto_qc.work_date BETWEEN %s AND %s
        """,
        (int(user_id), start, end),
    )
    auto_qc = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        """
        SELECT work_date, note
        FROM kra_day_note
        WHERE user_id = %s AND work_date BETWEEN %s AND %s
        """,
        (int(user_id), start, end),
    )
    notes = _index_by_date(cursor.fetchall(), "work_date")

    cursor.execute(
        """
        SELECT working_days, monthly_target
        FROM user_monthly_tracker
        WHERE user_id = %s
          AND is_active = 1
          AND UPPER(month_year) = UPPER(%s)
        LIMIT 1
        """,
        (int(user_id), month_year),
    )
    goal_row = cursor.fetchone() or {}

    effective_tenure, full_day_hours, half_day_hours = resolve_effective_tenure(
        raw_tenure, roster, goal_row
    )

    days = []
    current = start
    while current <= end:
        bill = billable.get(current) or {}
        rost = roster.get(current) or {}
        roster_status = ""
        if rost:
            roster_status = roster_attendance(
                rost.get("day_type"),
                rost.get("working_type"),
                rost.get("is_half_day"),
                rost.get("is_rostered", 1),
            )
        attendance = normalize_attendance(roster_status)
        is_half = attendance == "HALF DAY" or _half_leave(attendance)
        required_hours = half_day_hours if is_half else full_day_hours

        hours = _num(bill.get("billable_hours"))
        if hours is not None:
            hours = round(hours, 2)
        tracker_count = int(bill.get("tracker_count") or 0) if bill else 0
        qc = _num((temp_qc.get(current) or {}).get("qc_score"))
        if qc is None:
            qc = _num((qc_records.get(current) or {}).get("qc_score"))
        if qc is None:
            qc = _num((auto_qc.get(current) or {}).get("auto_qc_score"))
        if qc is not None:
            qc = round(qc, 2)
        note = ((notes.get(current) or {}).get("note") or "").strip()
        days.append(
            {
                "work_date": current.isoformat(),
                "day": current.strftime("%A"),
                "roster_status": roster_status,
                "attendance": attendance,
                "billable_hours": hours if bill else None,
                "target_hours": required_hours,
                "productivity": productivity_flag(attendance, hours if bill else None, required_hours),
                "qc_score": qc,
                "quality": quality_flag(qc, attendance),
                "tracker_count": tracker_count if bill or normalize_attendance(attendance) in TRACKER_ATTENDANCE else None,
                "note": note,
                "low_tracker": is_low_tracker_day(
                    attendance,
                    tracker_count if bill or normalize_attendance(attendance) in TRACKER_ATTENDANCE else 0,
                ),
            }
        )
        current += timedelta(days=1)

    # Working days with no tracker rows still count as 0 trackers.
    for row in days:
        if normalize_attendance(row["attendance"]) in TRACKER_ATTENDANCE and row["tracker_count"] is None:
            row["tracker_count"] = 0
            row["low_tracker"] = True

    status_counts = {key: 0 for key in (
        "PRESENT", "HALF DAY", "ABSENT", LEAVE_ROSTER, LEAVE_UNROSTERED,
        HALF_DAY_ROSTER, HALF_DAY_UNROSTER,
        "WEEK OFF", "WFH", "UNROSTERED", "HOLIDAY",
    )}
    productivity_yes = 0
    productivity_no = 0
    quality_yes = 0
    quality_no = 0
    working_days = 0
    schedule_working_days = 0
    actual_working_days = 0
    present_days = 0
    low_tracker_days = 0
    billable_total = 0.0
    quality_scores = []

    for row in days:
        status = normalize_attendance(row["attendance"])
        row["attendance"] = status
        if status in status_counts:
            status_counts[status] += 1
        credit = 0.5 if _half_leave(status) else 1.0
        if row["productivity"] == "YES":
            productivity_yes += credit
        elif row["productivity"] == "NO":
            productivity_no += credit
        if row["quality"] == "YES":
            quality_yes += credit
        elif row["quality"] == "NO":
            quality_no += credit
        if status and status not in NON_WORKING_CALENDAR:
            actual_working_days += 1
        working_days += working_units(status)
        schedule_working_days += schedule_units(status)
        present_days += present_units(status)
        if row["low_tracker"]:
            low_tracker_days += 0.5 if _half_leave(status) else 1
        if row["billable_hours"] is not None:
            billable_total += row["billable_hours"]
        if row["qc_score"] is not None:
            quality_scores.append(row["qc_score"])

    saved_input = load_kra_month_input(cursor, int(user_id), month_year)
    if warnings_apply_for_month(month_year):
        month_last = date(year, month, calendar.monthrange(year, month)[1])
        auto_warnings = auto_warning_counts(
            cursor, int(user_id), raw_tenure, start, month_last, as_of=end
        )
        warnings_overridden = False
        verbal = int(auto_warnings["verbal_warnings"] or 0)
        email = int(auto_warnings["email_warnings"] or 0)
        letter = int(auto_warnings["letter_warnings"] or 0)
    else:
        auto_warnings = {
            "verbal_warnings": None,
            "email_warnings": None,
            "letter_warnings": None,
        }
        verbal = email = letter = None
        warnings_overridden = False
    timeliness = None
    if saved_input and saved_input.get("timeliness_percent") is not None:
        timeliness = saved_input.get("timeliness_percent")
    # Screen score uses tracker misses only. Verbal/email/letter stay in Excel I11–I13.
    reporting = reporting_score(low_tracker_days, 0, 0, 0)

    productivity_earned = _ratio_score(productivity_yes, working_days, WEIGHT_PRODUCTIVITY)
    quality_earned = _ratio_score(quality_yes, working_days, WEIGHT_QUALITY)
    schedule_earned = _ratio_score(present_days, schedule_working_days, WEIGHT_SCHEDULE)
    reporting_earned = float(reporting["earned"])
    timeliness_earned = None if timeliness is None else round(float(timeliness), 2)

    earned_parts = [
        productivity_earned or 0,
        quality_earned or 0,
        schedule_earned or 0,
        reporting_earned,
    ]
    # Point 5 (Timeliness) weight always counts toward 100%. Earned stays blank until filled in Excel.
    applicable_weight = (
        WEIGHT_PRODUCTIVITY
        + WEIGHT_QUALITY
        + WEIGHT_SCHEDULE
        + WEIGHT_REPORTING
        + WEIGHT_TIMELINESS
    )
    if timeliness_earned is not None:
        earned_parts.append(timeliness_earned)
    earned_total = round(sum(earned_parts), 2)
    kra_percent = round((earned_total / applicable_weight) * 100, 2) if applicable_weight else None

    return {
        "user_id": int(user_id),
        "user_name": user.get("user_name") or "",
        "team_name": user.get("team_name") or "",
        "user_tenure": raw_tenure,
        "effective_tenure": effective_tenure,
        "month_year": month_year,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "as_of_date": today.isoformat(),
        "is_current_month": (year, month) == (today.year, today.month),
        "go_live_month": KRA_GO_LIVE_MONTH,
        "roster_found": bool(roster),
        "goal_working_days": _num(goal_row.get("working_days")),
        "rules": {
            "productivity_hours": full_day_hours,
            "productivity_half_day_hours": half_day_hours,
            "base_hours": PRODUCTIVITY_HOURS,
            "quality_min": QUALITY_MIN,
            "tracker_min": TRACKER_MIN,
            "tracker_min_half_day": TRACKER_MIN_HALF_DAY,
            "weights": {
                "productivity": WEIGHT_PRODUCTIVITY,
                "quality": WEIGHT_QUALITY,
                "schedule": WEIGHT_SCHEDULE,
                "reporting": WEIGHT_REPORTING,
                "timeliness": WEIGHT_TIMELINESS,
            },
            "reporting_full_max": REPORTING_FULL_MAX,
            "reporting_partial_max": REPORTING_PARTIAL_MAX,
        },
        "formulas": FORMULAS,
        "days": days,
        "counts": {
            "productivity_yes": productivity_yes,
            "productivity_no": productivity_no,
            "quality_yes": quality_yes,
            "quality_no": quality_no,
            "working_days": working_days,
            "schedule_working_days": schedule_working_days,
            "actual_working_days": actual_working_days,
            "present_days": present_days,
            "low_tracker_days": low_tracker_days,
            "attendance": status_counts,
            "billable_hours": round(billable_total, 2),
            "avg_quality": round(sum(quality_scores) / len(quality_scores), 2) if quality_scores else None,
        },
        "reporting": reporting,
        "inputs": {
            "verbal_warnings": verbal,
            "email_warnings": email,
            "letter_warnings": letter,
            "timeliness_percent": timeliness_earned,
            "warnings_overridden": warnings_overridden,
            "auto_verbal_warnings": auto_warnings["verbal_warnings"],
            "auto_email_warnings": auto_warnings["email_warnings"],
            "auto_letter_warnings": auto_warnings["letter_warnings"],
        },
        "scores": [
            {
                "key": "productivity",
                "sr": 1,
                "objective": "Meeting Daily Productivity",
                "weight": WEIGHT_PRODUCTIVITY,
                "earned": productivity_earned,
                "formula": FORMULAS["productivity_score"],
            },
            {
                "key": "quality",
                "sr": 2,
                "objective": "Delivering Right Quality Everyday",
                "weight": WEIGHT_QUALITY,
                "earned": quality_earned,
                "formula": FORMULAS["quality_score"],
            },
            {
                "key": "schedule",
                "sr": 3,
                "objective": "Schedule Adherence — Rostered Attendance",
                "weight": WEIGHT_SCHEDULE,
                "earned": schedule_earned,
                "formula": FORMULAS["schedule_score"],
            },
            {
                "key": "reporting",
                "sr": 4,
                "objective": "Adherence to Reporting in TimeChamp, Project Tracker, and Keka",
                "weight": WEIGHT_REPORTING,
                "earned": reporting_earned,
                "formula": FORMULAS["reporting"],
            },
            {
                "key": "timeliness",
                "sr": 5,
                "objective": "Timeliness — Adherence to break and login schedule",
                "weight": WEIGHT_TIMELINESS,
                "earned": timeliness_earned,
                "formula": FORMULAS["timeliness"],
            },
        ],
        "totals": {
            "earned": earned_total,
            "applicable_weight": applicable_weight,
            "kra_percent": kra_percent,
            "timeliness_included": timeliness_earned is not None,
        },
    }


def save_kra_notes(
    cursor,
    actor_id: int,
    user_id: int,
    notes: list[dict],
    *,
    period_start: date,
    period_end: date,
    warnings: dict | None = None,
    month_year: str | None = None,
) -> None:
    """Save daily notes and optional warning counts (editable auto-fill)."""
    ensure_kra_note_table(cursor)
    stamp = now_str()
    for item in notes or []:
        work_date = _date_key(item.get("work_date"))
        if not work_date or work_date < period_start or work_date > period_end:
            continue
        note = (item.get("note") or "").strip()[:500]
        if not note:
            cursor.execute(
                "DELETE FROM kra_day_note WHERE user_id=%s AND work_date=%s",
                (int(user_id), work_date),
            )
            continue
        cursor.execute(
            """
            INSERT INTO kra_day_note
                (user_id, work_date, note, updated_by, updated_date)
            VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                note=VALUES(note),
                updated_by=VALUES(updated_by),
                updated_date=VALUES(updated_date)
            """,
            (int(user_id), work_date, note, int(actor_id), stamp),
        )
    if warnings is not None and month_year:
        save_kra_month_warnings(
            cursor,
            actor_id,
            user_id,
            month_year,
            warnings.get("verbal_warnings"),
            warnings.get("email_warnings"),
            warnings.get("letter_warnings"),
            overridden=bool(warnings.get("warnings_overridden", True)),
        )

