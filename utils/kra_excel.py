"""Excel export of the monthly KRA. Calculated cells are formulas, not pasted values."""

from __future__ import annotations

import io
import re

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation

from utils.kra import (
    PRODUCTIVITY_HOURS,
    QUALITY_MIN,
    REPORTING_FULL_MAX,
    REPORTING_FULL_SCORE,
    REPORTING_PARTIAL_MAX,
    REPORTING_PARTIAL_SCORE,
    TRACKER_MIN,
    TRACKER_MIN_HALF_DAY,
    WEIGHT_PRODUCTIVITY,
    WEIGHT_QUALITY,
    WEIGHT_REPORTING,
    WEIGHT_SCHEDULE,
    WEIGHT_TIMELINESS,
    warnings_apply_for_month,
)

ATTENDANCE_CHOICES = (
    "PRESENT",
    "HALF DAY",
    "HALF DAY (ROSTER)",
    "HALF DAY (UNROSTERED)",
    "ABSENT",
    "LEAVE (ROSTER)",
    "LEAVE (UNROSTERED)",
    "WEEK OFF",
    "WFH",
    "UNROSTERED",
    "HOLIDAY",
)

ATTENDANCE_FILL = {
    "PRESENT": "D1FAE5",
    "HALF DAY": "FEF3C7",
    "HALF DAY (ROSTER)": "FEF9C3",
    "HALF DAY (UNROSTERED)": "FDE68A",
    "ABSENT": "FEE2E2",
    "LEAVE (ROSTER)": "FEF9C3",
    "LEAVE (UNROSTERED)": "FDE68A",
    "WEEK OFF": "E0F2FE",
    "WFH": "CCFBF1",
    "UNROSTERED": "FFEDD5",
    "HOLIDAY": "EDE9FE",
}
ATTENDANCE_FONT = {
    "PRESENT": "065F46",
    "HALF DAY": "92400E",
    "HALF DAY (ROSTER)": "854D0E",
    "HALF DAY (UNROSTERED)": "92400E",
    "ABSENT": "991B1B",
    "LEAVE (ROSTER)": "854D0E",
    "LEAVE (UNROSTERED)": "92400E",
    "WEEK OFF": "075985",
    "WFH": "115E59",
    "UNROSTERED": "9A3412",
    "HOLIDAY": "5B21B6",
}
ATTENDANCE_ROW_TINT = {
    "HALF DAY": "FFFBEB",
    "HALF DAY (ROSTER)": "FEFCE8",
    "HALF DAY (UNROSTERED)": "FFFBEB",
    "ABSENT": "FEF2F2",
    "LEAVE (ROSTER)": "FEFCE8",
    "LEAVE (UNROSTERED)": "FFFBEB",
    "WEEK OFF": "F0F9FF",
    "WFH": "F0FDFA",
    "UNROSTERED": "FFF7ED",
    "HOLIDAY": "F5F3FF",
}

NAVY = "1B3A4B"
TEAL = "0F6E6B"
SLATE = "F4F7F8"
AMBER = "FFF6DE"
LINE = "D5DEE3"
GREEN = "E5F6ED"
ORANGE = "FFEDD5"
RED = "FDECEC"
GREEN_TEXT = "166534"
ORANGE_TEXT = "9A3412"
RED_TEXT = "991B1B"
MUTED = "5C6B73"
WHITE = "FFFFFF"

thin = Border(
    left=Side(style="thin", color=LINE),
    right=Side(style="thin", color=LINE),
    top=Side(style="thin", color=LINE),
    bottom=Side(style="thin", color=LINE),
)
wrap = Alignment(wrap_text=True, vertical="center")
center = Alignment(horizontal="center", vertical="center", wrap_text=True)

# One ordered list. Formulas use these keys so they cannot drift off the Rules rows.
RULES_START_ROW = 5
RULE_KEYS = (
    "prod_hours",
    "qc_min",
    "tracker_min",
    "reporting_full_max",
    "reporting_partial_max",
    "reporting_full_score",
    "reporting_partial_score",
    "weight_prod",
    "weight_qual",
    "weight_sched",
    "weight_reporting",
    "weight_timeliness",
)


def rules_b(key: str) -> str:
    return f"Rules!$B${RULES_START_ROW + RULE_KEYS.index(key)}"


def _fill(hex_color: str) -> PatternFill:
    return PatternFill("solid", fgColor=hex_color)


def _font(size=11, bold=False, color="1F2933"):
    return Font(name="Calibri", size=size, bold=bold, color=color)


def _add_ratio_bands(ws, target: str, num: str, den: str, size=12) -> None:
    """Green ≥ 90%, orange 75–89%, red below 75% — same bands as the KRA screen."""
    bands = (
        (f"AND(ISNUMBER({num}),ISNUMBER({den}),{den}<>0,{num}/{den}>=0.9)", GREEN, GREEN_TEXT),
        (f"AND(ISNUMBER({num}),ISNUMBER({den}),{den}<>0,{num}/{den}>=0.75)", ORANGE, ORANGE_TEXT),
        (f"AND(ISNUMBER({num}),ISNUMBER({den}),{den}<>0,{num}/{den}<0.75)", RED, RED_TEXT),
    )
    for formula, fill, color in bands:
        ws.conditional_formatting.add(
            target,
            FormulaRule(
                formula=[formula],
                fill=_fill(fill),
                font=_font(size, True, color),
                stopIfTrue=True,
            ),
        )


def _add_reporting_bands(ws, target: str, instances: str, size=12) -> None:
    """0–3 missed tracker days green, 4–6 orange, more than 6 red."""
    bands = (
        (f"AND(ISNUMBER({instances}),{instances}<=3)", GREEN, GREEN_TEXT),
        (f"AND(ISNUMBER({instances}),{instances}<=6)", ORANGE, ORANGE_TEXT),
        (f"AND(ISNUMBER({instances}),{instances}>6)", RED, RED_TEXT),
    )
    for formula, fill, color in bands:
        ws.conditional_formatting.add(
            target,
            FormulaRule(
                formula=[formula],
                fill=_fill(fill),
                font=_font(size, True, color),
                stopIfTrue=True,
            ),
        )


def _header(cell):
    cell.fill = _fill(NAVY)
    cell.font = _font(10, True, WHITE)
    cell.alignment = center
    cell.border = thin


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^\w\s-]", "", value or "Agent").strip()
    return re.sub(r"\s+", " ", cleaned) or "Agent"


def build_kra_workbook(report: dict) -> tuple[io.BytesIO, str]:
    import logging
    logger = logging.getLogger(__name__)
    
    days = report.get("days") or []
    first = 6
    last = first + max(len(days), 1) - 1

    logger.info(f"KRA Excel - Building workbook for {report.get('user_name')}, days: {len(days)}, first: {first}, last: {last}")

    wb = Workbook()
    wb.calculation.calcMode = "auto"
    wb.calculation.fullCalcOnLoad = True
    rules = wb.active
    rules.title = "Rules"
    daily = wb.create_sheet("Daily Log")
    score = wb.create_sheet("KRA Score")
    _write_rules(rules, report)
    last_choice = RULES_START_ROW + len(ATTENDANCE_CHOICES) - 1
    wb.defined_names.add(
        DefinedName(name="AttendanceList", attr_text=f"Rules!$E$5:$E${last_choice}")
    )
    totals_rows = _write_daily(daily, report, first, last)
    _write_score(score, report, totals_rows)

    # Verify formulas were written
    logger.info(f"KRA Excel - Daily Log sheet rows: {daily.max_row}, Score sheet rows: {score.max_row}")
    logger.info(f"KRA Excel - Totals rows: {totals_rows}")

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"KRA {_safe_name(report.get('user_name'))} - {report.get('month_year')}"
    if report.get("period_end"):
        filename += f" through {report.get('period_end')}"
    filename += ".xlsx"
    
    logger.info(f"KRA Excel - Workbook saved, filename: {filename}")
    return output, filename


def _write_rules(ws, report=None):
    report = report or {}
    prod_hours = (report.get("rules") or {}).get("productivity_hours", PRODUCTIVITY_HOURS)
    tenure_val = report.get("effective_tenure", 1)
    ws.sheet_view.showGridLines = False
    ws["A1"] = "KRA calculation rules"
    ws["A1"].font = _font(18, True, NAVY)
    ws.merge_cells("A1:C1")
    ws["A2"] = "Daily Log and KRA Score read these cells. Change a threshold here and the scores recalculate."
    ws["A2"].font = _font(11, False, MUTED)
    ws.merge_cells("A2:C2")

    for col, label in enumerate(("Setting", "Value", "What it does"), 1):
        _header(ws.cell(4, col, label))

    settings = {
        "prod_hours": (
            "Productivity hours",
            prod_hours,
            f"Full day target based on tenure {tenure_val}. Half day = half of this ({round(prod_hours / 2, 3)}h).",
        ),
        "qc_min": (
            "Minimum QC score",
            QUALITY_MIN,
            "Quality is YES only on working days (Present, Half Day, Absent, WFH, Unrostered) when QC is at least this. Holiday, both leave types, and Week Off stay blank.",
        ),
        "tracker_min": (
            "Minimum trackers",
            TRACKER_MIN,
            "Present, WFH, or Unrostered day with fewer than 7 trackers, or Half Day with fewer than 4 trackers, is a non-compliance day.",
        ),
        "reporting_full_max": (
            "Full reporting band up to",
            REPORTING_FULL_MAX,
            f"0 to this many instances still earns {REPORTING_FULL_SCORE}%.",
        ),
        "reporting_partial_max": (
            "Partial reporting band up to",
            REPORTING_PARTIAL_MAX,
            f"Above the full band, up to this number, earns {REPORTING_PARTIAL_SCORE}%. More than this earns 0%.",
        ),
        "reporting_full_score": (
            "Full reporting score",
            REPORTING_FULL_SCORE,
            "Points earned inside the first band.",
        ),
        "reporting_partial_score": (
            "Partial reporting score",
            REPORTING_PARTIAL_SCORE,
            "Points earned inside the second band.",
        ),
        "weight_prod": (
            "Productivity weight",
            WEIGHT_PRODUCTIVITY,
            "(YES days / working days) x this weight.",
        ),
        "weight_qual": (
            "Quality weight",
            WEIGHT_QUALITY,
            "(quality YES days / working days) x this weight.",
        ),
        "weight_sched": (
            "Schedule weight",
            WEIGHT_SCHEDULE,
            "(present days / working days) x this weight.",
        ),
        "weight_reporting": (
            "Reporting weight",
            WEIGHT_REPORTING,
            "Band score. The maximum is this weight.",
        ),
        "weight_timeliness": (
            "Timeliness weight",
            WEIGHT_TIMELINESS,
            "Always included in total weight (100%). Earned stays blank until typed in KRA Score!D13 (0 to 10); then total earned updates.",
        ),
    }
    if set(settings) != set(RULE_KEYS):
        raise ValueError("Rules settings keys must match RULE_KEYS")
    for idx, key in enumerate(RULE_KEYS):
        label, value, note = settings[key]
        row = RULES_START_ROW + idx
        ws.cell(row, 1, label).font = _font(11, True)
        value_cell = ws.cell(row, 2, value)
        value_cell.font = _font(12, True, TEAL)
        value_cell.alignment = center
        value_cell.fill = _fill(AMBER)
        ws.cell(row, 3, note).font = _font(11)
        for col in range(1, 4):
            ws.cell(row, col).border = thin
            ws.cell(row, col).alignment = wrap

    ws["E4"] = "Attendance"
    _header(ws["E4"])
    for idx, status in enumerate(ATTENDANCE_CHOICES, 5):
        cell = ws.cell(idx, 5, status)
        cell.font = _font(10, True, ATTENDANCE_FONT.get(status, "1F2933"))
        cell.fill = _fill(ATTENDANCE_FILL.get(status, WHITE))
        cell.alignment = center
        cell.border = thin

    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 88
    ws.column_dimensions["D"].width = 3
    ws.column_dimensions["E"].width = 26
    ws.row_dimensions[1].height = 28
    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:4"
    ws.page_setup.horizontalCentered = True


def _write_daily(ws, report, first, last):
    ws.sheet_view.showGridLines = True
    ws.merge_cells("A1:I1")
    ws["A1"] = f"KRA daily log — {report.get('user_name') or 'Agent'}"
    ws["A1"].font = _font(18, True, NAVY)
    team = report.get("team_name") or "—"
    ws.merge_cells("A2:I2")
    period = report.get("period_end") or ""
    as_of = f"   ·   Through {period}" if period else ""
    ws["A2"] = (
        f"{report.get('month_year')}   ·   Team {team}{as_of}   ·   "
        "Change Attendance (dropdown), hours, QC, or trackers — counts and KRA Score recalculate. "
        "Productivity and Quality working days drop every leave: roster and unrostered, full day and half day. "
        "The last Total Working Days drops roster leave only. Unrostered leave is not taken off that total."
    )
    ws["A2"].font = _font(11, False, MUTED)

    headers = [
        "Date", "Day", "Attendance", "Billable Hours", "Productivity Achieved",
        "Quality Score", "Quality Achieved", "Trackers", "Note",
    ]
    for col, label in enumerate(headers, 1):
        _header(ws.cell(5, col, label))

    for offset, row in enumerate(report.get("days") or []):
        r = first + offset
        ws.cell(r, 1, row.get("work_date"))
        ws.cell(r, 2, row.get("day"))
        ws.cell(r, 3, row.get("attendance") or None)
        ws.cell(r, 4, row.get("billable_hours"))
        ws.cell(r, 17, f'=IF(C{r}="","",TRIM(C{r}))')
        ws.cell(
            r, 14,
            f'=IF(OR(Q{r}="",Q{r}="WEEK OFF",Q{r}="HOLIDAY"),0,1)',
        )
        ws.cell(
            r, 15,
            f'=IF(OR(Q{r}="HALF DAY (ROSTER)",Q{r}="HALF DAY (UNROSTERED)"),0.5,'
            f'IF(OR(Q{r}="PRESENT",Q{r}="HALF DAY",Q{r}="ABSENT",Q{r}="WFH",Q{r}="UNROSTERED"),1,0))',
        )
        ws.cell(
            r, 16,
            f'=IF(OR(Q{r}="HALF DAY (ROSTER)",Q{r}="HALF DAY (UNROSTERED)"),0.5,'
            f'IF(OR(Q{r}="PRESENT",Q{r}="HALF DAY",Q{r}="WFH"),1,0))',
        )
        ws.cell(
            r, 18,
            # Last working-days total: only roster leave is removed.
            # Full roster leave = 0, half roster leave = 0.5.
            # Unrostered leave, full or half, stays as a full day.
            f'=IF(Q{r}="LEAVE (ROSTER)",0,'
            f'IF(Q{r}="HALF DAY (ROSTER)",0.5,'
            f'IF(OR(Q{r}="PRESENT",Q{r}="HALF DAY",Q{r}="ABSENT",Q{r}="WFH",Q{r}="UNROSTERED",'
            f'Q{r}="LEAVE (UNROSTERED)",Q{r}="HALF DAY (UNROSTERED)"),1,0)))',
        )
        half_hours = (
            f'OR(Q{r}="HALF DAY",Q{r}="HALF DAY (ROSTER)",Q{r}="HALF DAY (UNROSTERED)")'
        )
        ws.cell(
            r, 5,
            f'=IF(O{r}>0,IF(N(D{r})>=IF({half_hours},{rules_b("prod_hours")}/2,{rules_b("prod_hours")}),"YES","NO"),"")',
        )
        ws.cell(r, 6, row.get("qc_score"))
        ws.cell(
            r, 7,
            f'=IF(O{r}>0,IF(F{r}="","",IF(F{r}>={rules_b("qc_min")},"YES","NO")),"")',
        )
        trackers = row.get("tracker_count")
        if trackers is None and (row.get("attendance") or "") in (
            "PRESENT", "HALF DAY", "WFH", "UNROSTERED",
            "HALF DAY (ROSTER)", "HALF DAY (UNROSTERED)",
        ):
            trackers = 0
        ws.cell(r, 8, trackers)
        ws.cell(r, 9, row.get("note") or None)
        for col in range(1, 10):
            cell = ws.cell(r, col)
            cell.border = thin
            cell.font = _font(10)
            cell.alignment = center if col < 9 else Alignment(vertical="center", wrap_text=True)
        ws.cell(r, 4).number_format = "0.00"
        ws.cell(r, 6).number_format = "0.00"
        ws.cell(r, 5).fill = _fill(AMBER)
        ws.cell(r, 7).fill = _fill(AMBER)
        ws.cell(r, 9).fill = _fill("F8FBFC")
        status = (row.get("attendance") or "").strip().upper()
        if status in ATTENDANCE_FILL:
            ws.cell(r, 3).fill = _fill(ATTENDANCE_FILL[status])
            ws.cell(r, 3).font = _font(10, True, ATTENDANCE_FONT.get(status, "1F2933"))
            row_tint = ATTENDANCE_ROW_TINT.get(status)
            if row_tint:
                for col in (1, 2, 4, 6, 8):
                    ws.cell(r, col).fill = _fill(row_tint)
        elif offset % 2 == 1:
            for col in (1, 2, 4, 6, 8):
                ws.cell(r, col).fill = _fill(SLATE)

    span = f"$Q${first}:$Q${last}"
    prod_col = f"$E${first}:$E${last}"
    qual_col = f"$G${first}:$G${last}"
    tracker_col = f"$H${first}:$H${last}"
    hours_col = f"$D${first}:$D${last}"
    score_col = f"$F${first}:$F${last}"
    actual_col = f"$N${first}:$N${last}"
    kra_work_col = f"$O${first}:$O${last}"
    present_col = f"$P${first}:$P${last}"
    schedule_work_col = f"$R${first}:$R${last}"

    def status_count(status):
        return f'COUNTIF({span},"{status}")'

    actual_working = f"SUM({actual_col})"
    working = f"SUM({kra_work_col})"
    schedule_working = f"SUM({schedule_work_col})"
    present = f"SUM({present_col})"
    full_day_tracker = "+".join(
        f'COUNTIFS({span},"{status}",{tracker_col},"<"&{rules_b("tracker_min")})'
        for status in ("PRESENT", "WFH", "UNROSTERED")
    )
    half_day_tracker = (
        f'COUNTIFS({span},"HALF DAY",{tracker_col},"<{TRACKER_MIN_HALF_DAY}")'
        f'+0.5*COUNTIFS({span},"HALF DAY (ROSTER)",{tracker_col},"<{TRACKER_MIN_HALF_DAY}")'
        f'+0.5*COUNTIFS({span},"HALF DAY (UNROSTERED)",{tracker_col},"<{TRACKER_MIN_HALF_DAY}")'
    )
    low_tracker = f"{full_day_tracker}+{half_day_tracker}"

    # End-of-listing totals — same labels as the shared sheet, laid out as
    # three compact label|value pairs (no blank columns between label and value).
    avg_row = last + 2
    counts_row = last + 3
    working_row = last + 4
    score_row = last + 5
    low_row = last + 6
    totals_rows = {
        "avg_row": avg_row,
        "counts_row": counts_row,
        "working_row": working_row,
        "score_row": score_row,
        "productivity_yes": counts_row,
        "quality_yes": counts_row,
        "present_days": counts_row,
        "working_days": working_row,
        "actual_working_cell": "L6",
        "low_tracker_days": low_row,
        "productivity_score": score_row,
        "quality_score": score_row,
        "schedule_score": score_row,
    }

    def style_label(cell, bold=True):
        cell.font = _font(10, bold, NAVY)
        cell.alignment = Alignment(vertical="center", wrap_text=True, horizontal="left")
        cell.border = thin
        cell.fill = _fill(SLATE)

    def style_value(cell):
        cell.font = _font(12, True, TEAL)
        cell.fill = _fill(AMBER)
        cell.alignment = center
        cell.border = thin

    def merge_label(row, c1, c2, text):
        if c2 > c1:
            ws.merge_cells(start_row=row, start_column=c1, end_row=row, end_column=c2)
        cell = ws.cell(row, c1, text)
        style_label(cell)
        for col in range(c1, c2 + 1):
            ws.cell(row, col).border = thin
            ws.cell(row, col).fill = _fill(SLATE)

    def put_value(row, col, value, number_format=None):
        cell = ws.cell(row, col, value)
        style_value(cell)
        if number_format:
            cell.number_format = number_format
        return cell

    # Total/Average — values sit under the matching daily columns
    # D = Billable Hours, F = Quality Score
    merge_label(avg_row, 1, 2, "Total/Average")
    put_value(avg_row, 4, f"=SUM({hours_col})", "0.00")
    put_value(avg_row, 6, f'=IF(COUNT({score_col})=0,"",AVERAGE({score_col}))', "0.00")

    # Achieved counts — Productivity | Quality | Present
    merge_label(counts_row, 1, 2, "No. of Days Productivity Achieved")
    put_value(counts_row, 3, f'=SUMPRODUCT(({prod_col}="YES")*({kra_work_col}))', "0.00")
    merge_label(counts_row, 4, 5, "No. of Days Quality Achieved")
    put_value(counts_row, 6, f'=SUMPRODUCT(({qual_col}="YES")*({kra_work_col}))', "0.00")
    merge_label(counts_row, 7, 8, "Present Days")
    put_value(counts_row, 9, f"={present}", "0.00")

    # Working days under each group
    merge_label(working_row, 1, 2, "Total Working Days")
    put_value(working_row, 3, f"={working}", "0.00")
    merge_label(working_row, 4, 5, "Total Working Days")
    put_value(working_row, 6, f"={working}", "0.00")
    merge_label(working_row, 7, 8, "Total Working Days")
    put_value(working_row, 9, f"={schedule_working}", "0.00")

    # Scores
    merge_label(score_row, 1, 2, "Score")
    put_value(
        score_row, 3,
        f'=IF(C{working_row}=0,"",C{counts_row}/C{working_row}*{rules_b("weight_prod")})',
        "0.00",
    )
    merge_label(score_row, 4, 5, "Score")
    put_value(
        score_row, 6,
        f'=IF(F{working_row}=0,"",F{counts_row}/F{working_row}*{rules_b("weight_qual")})',
        "0.00",
    )
    merge_label(score_row, 7, 8, "Score")
    put_value(
        score_row, 9,
        f'=IF(I{working_row}=0,"",I{counts_row}/I{working_row}*{rules_b("weight_sched")})',
        "0.00",
    )

    merge_label(low_row, 1, 2, "Days with low trackers (<7 full / <4 half)")
    put_value(low_row, 3, f"={low_tracker}", "0.00")

    for r in (avg_row, counts_row, working_row, score_row, low_row):
        ws.row_dimensions[r].height = 24

    for r in (3, 4):
        ws.cell(r, 11).value = None
        ws.cell(r, 12).value = None

    _header(ws.cell(5, 11, "Attendance"))
    _header(ws.cell(5, 12, "Count"))

    actual_label = ws.cell(6, 11, "Actual working days")
    actual_label.font = _font(10, True, NAVY)
    actual_label.fill = _fill(SLATE)
    actual_label.border = thin
    actual_label.alignment = Alignment(vertical="center", wrap_text=True)
    put_value(6, 12, f"={actual_working}")
    ws.row_dimensions[6].height = 22

    status_start = 7
    for idx, status in enumerate(ATTENDANCE_CHOICES):
        r = status_start + idx
        label = ws.cell(r, 11, status)
        label.font = _font(10, True, ATTENDANCE_FONT.get(status, "1F2933"))
        label.border = thin
        label.fill = _fill(ATTENDANCE_FILL.get(status, WHITE))
        label.alignment = Alignment(vertical="center")
        cell = ws.cell(r, 12, f"={status_count(status)}")
        cell.font = _font(11, True, ATTENDANCE_FONT.get(status, "1F2933"))
        cell.alignment = center
        cell.border = thin
        cell.fill = _fill(ATTENDANCE_FILL.get(status, AMBER))

    prod_block = status_start + len(ATTENDANCE_CHOICES) + 1
    _header(ws.cell(prod_block, 11, "Productivity"))
    _header(ws.cell(prod_block, 12, "Count"))
    yes_r, no_r = prod_block + 1, prod_block + 2
    ws.cell(yes_r, 11, "YES").font = _font(10, True, "166534")
    ws.cell(yes_r, 11).fill = _fill(GREEN)
    ws.cell(yes_r, 11).border = thin
    put_value(yes_r, 12, f'=COUNTIF({prod_col},"YES")')
    ws.cell(no_r, 11, "NO").font = _font(10, True, "991B1B")
    ws.cell(no_r, 11).fill = _fill(RED)
    ws.cell(no_r, 11).border = thin
    put_value(no_r, 12, f'=COUNTIF({prod_col},"NO")')

    for status, color in ATTENDANCE_FILL.items():
        ws.conditional_formatting.add(
            f"C{first}:C{last}",
            FormulaRule(
                formula=[f'C{first}="{status}"'],
                fill=_fill(color),
                font=_font(10, True, ATTENDANCE_FONT[status]),
            ),
        )

    yes_rule = FormulaRule(formula=[f'E{first}="YES"'], fill=_fill(GREEN), font=_font(10, True, GREEN_TEXT))
    no_rule = FormulaRule(formula=[f'E{first}="NO"'], fill=_fill(RED), font=_font(10, True, RED_TEXT))
    ws.conditional_formatting.add(f"E{first}:E{last}", yes_rule)
    ws.conditional_formatting.add(f"E{first}:E{last}", no_rule)
    ws.conditional_formatting.add(f"G{first}:G{last}", FormulaRule(formula=[f'G{first}="YES"'], fill=_fill(GREEN), font=_font(10, True, GREEN_TEXT)))
    ws.conditional_formatting.add(f"G{first}:G{last}", FormulaRule(formula=[f'G{first}="NO"'], fill=_fill(RED), font=_font(10, True, RED_TEXT)))
    ws.conditional_formatting.add(
        f"D{first}:D{last}",
        FormulaRule(formula=[f'E{first}="YES"'], fill=_fill(GREEN), font=_font(10, True, GREEN_TEXT)),
    )
    ws.conditional_formatting.add(
        f"D{first}:D{last}",
        FormulaRule(formula=[f'E{first}="NO"'], fill=_fill(RED), font=_font(10, True, RED_TEXT)),
    )
    ws.conditional_formatting.add(
        f"F{first}:F{last}",
        FormulaRule(formula=[f'G{first}="YES"'], fill=_fill(GREEN), font=_font(10, True, GREEN_TEXT)),
    )
    ws.conditional_formatting.add(
        f"F{first}:F{last}",
        FormulaRule(formula=[f'G{first}="NO"'], fill=_fill(RED), font=_font(10, True, RED_TEXT)),
    )

    # Summary totals: same 90 / 75 bands as the KRA screen (5 of 21 productivity = red).
    _add_ratio_bands(ws, f"C{counts_row}", f"$C${counts_row}", f"$C${working_row}")
    _add_ratio_bands(ws, f"C{score_row}", f"$C${score_row}", rules_b("weight_prod"))
    _add_ratio_bands(ws, f"F{counts_row}", f"$F${counts_row}", f"$F${working_row}")
    _add_ratio_bands(ws, f"F{score_row}", f"$F${score_row}", rules_b("weight_qual"))
    _add_ratio_bands(ws, f"I{counts_row}", f"$I${counts_row}", f"$I${working_row}")
    _add_ratio_bands(ws, f"I{score_row}", f"$I${score_row}", rules_b("weight_sched"))
    _add_reporting_bands(ws, f"C{low_row}", f"$C${low_row}")
    ws.conditional_formatting.add(
        f"H{first}:H{last}",
        FormulaRule(
            formula=[
                f'AND(ISNUMBER(H{first}),H{first}<IF(OR(Q{first}="HALF DAY",Q{first}="HALF DAY (ROSTER)",Q{first}="HALF DAY (UNROSTERED)"),{TRACKER_MIN_HALF_DAY},{rules_b("tracker_min")}))'
            ],
            fill=_fill(RED),
            font=_font(10, True, "991B1B"),
        ),
    )

    # Daily columns stay compact; K:L are the right-side counts only
    for col, width in {
        "A": 12, "B": 11, "C": 26, "D": 13, "E": 18,
        "F": 12, "G": 14, "H": 10, "I": 22, "J": 2,
        "K": 26, "L": 9,
    }.items():
        ws.column_dimensions[col].width = width
    for col, label in (
        (14, "Actual work"),
        (15, "Prod/Qual work"),
        (16, "Present flag"),
        (17, "Status"),
        (18, "Schedule work"),
    ):
        _header(ws.cell(5, col, label))
        ws.column_dimensions[ws.cell(5, col).column_letter].hidden = True
    ws.freeze_panes = "A6"
    attendance_dv = DataValidation(
        type="list",
        formula1="=AttendanceList",
        allow_blank=True,
        showDropDown=False,
        showErrorMessage=True,
        errorTitle="Attendance",
        error="Pick PRESENT, HALF DAY, HALF DAY (ROSTER), HALF DAY (UNROSTERED), ABSENT, LEAVE (ROSTER), LEAVE (UNROSTERED), WEEK OFF, WFH, UNROSTERED, or HOLIDAY.",
        promptTitle="Attendance",
        prompt="Select a status. KRA Score updates from this column.",
        showInputMessage=True,
    )
    attendance_dv.add(f"C{first}:C{last}")
    ws.add_data_validation(attendance_dv)

    ws.auto_filter.ref = f"A5:I{last}"
    ws.row_dimensions[1].height = 26
    ws.row_dimensions[5].height = 32
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:5"
    ws.page_setup.horizontalCentered = True
    ws.oddFooter.right.text = "Page &P of &N"
    return totals_rows


def _write_score(ws, report, totals_rows):
    ws.sheet_view.showGridLines = False
    ws.merge_cells("A1:F1")
    ws["A1"] = f"KRA score — {report.get('user_name') or 'Agent'} — {report.get('month_year')}"
    ws["A1"].font = _font(18, True, NAVY)
    for col, label in enumerate(("Sr", "Objective", "Weight %", "Earned %", "How it is calculated", "% of weight"), 1):
        _header(ws.cell(4, col, label))

    counts_row = totals_rows["counts_row"]
    working_row = totals_rows["working_row"]
    score_row = totals_rows["score_row"]
    low_row = totals_rows["low_tracker_days"]
    prod_score = f"'Daily Log'!C{score_row}"
    qual_score = f"'Daily Log'!F{score_row}"
    sched_score = f"'Daily Log'!I{score_row}"
    low_tracker = f"'Daily Log'!C{low_row}"

    rows = [
        (5, 1, "Meeting Daily Productivity", f"={rules_b('weight_prod')}",
         f"={prod_score}",
         f"(No. of Days Productivity Achieved / Total Working Days) x 33  — Daily Log!C{counts_row}/C{working_row}"),
        (7, 2, "Delivering Right Quality Everyday", f"={rules_b('weight_qual')}",
         f"={qual_score}",
         f"(No. of Days Quality Achieved / Total Working Days) x 33  — Daily Log!F{counts_row}/F{working_row}"),
        (9, 3, "Schedule Adherence - Rostered Attendance", f"={rules_b('weight_sched')}",
         f"={sched_score}",
         f"(Present Days / Total Working Days) x 10  — Daily Log!I{counts_row}/I{working_row}. This last total drops roster leave only (full day 1, half day 0.5). Unrostered leave is not removed."),
        (11, 4, "Adherence to Reporting in TimeChamp, Project Tracker, and Keka",
         f"={rules_b('weight_reporting')}",
         f'=IF(I14<={rules_b("reporting_full_max")},{rules_b("reporting_full_score")},'
         f'IF(I14<={rules_b("reporting_partial_max")},{rules_b("reporting_partial_score")},0))',
         "0-3 low-tracker days = 14%. 4-6 = 7%. More than 6 = 0%. Weekly-goal warnings (verbal/email/letter) are shown for info only and do not reduce this score."),
        (13, 5, "Timeliness - Adherence to break and login schedule", f"={rules_b('weight_timeliness')}",
         None,
         "Weight 10% always counts in total. Type earned in D13 (0–10) when ready — total earned then updates. Example: up to 3 non-compliances = 10%, 4–5 = 5%, more than 5 = 0%."),
    ]
    for r, sr, title, weight, earned, how in rows:
        ws.cell(r, 1, sr)
        ws.cell(r, 2, title)
        ws.cell(r, 3, weight)
        if earned:
            ws.cell(r, 4, earned)
        ws.cell(r, 5, how)
        ws.cell(r, 6, f'=IF(OR(C{r}="",C{r}=0,D{r}=""),"",D{r}/C{r})')
        for col in range(1, 7):
            cell = ws.cell(r, col)
            cell.border = thin
            cell.font = _font(11, col in (1, 4))
            cell.alignment = center if col not in (2, 5) else wrap
        ws.cell(r, 3).fill = _fill(SLATE)
        ws.cell(r, 4).fill = _fill(AMBER if earned else "FFF2CC")
        ws.cell(r, 6).fill = _fill(AMBER)
        ws.cell(r, 3).number_format = "0"
        ws.cell(r, 4).number_format = "0.00"
        ws.cell(r, 6).number_format = "0.0%"
        ws.row_dimensions[r].height = 36

    ws["D13"] = None
    ws["D13"].fill = _fill("FFF2CC")
    ws["D13"].number_format = "0.00"
    ws["D13"].border = thin
    ws["D13"].alignment = center
    timeliness_dv = DataValidation(
        type="decimal",
        operator="between",
        formula1="0",
        formula2="10",
        allow_blank=True,
        showErrorMessage=True,
        errorTitle="Timeliness score",
        error="Enter a number from 0 to 10, or leave blank.",
    )
    timeliness_dv.add("D13")
    ws.add_data_validation(timeliness_dv)

    actual_cell = f"'Daily Log'!{totals_rows.get('actual_working_cell', 'L6')}"
    ws["H5"] = "Actual working days"
    ws["I5"] = f"={actual_cell}"
    ws["H6"] = "Prod/Quality working days"
    ws["I6"] = f"='Daily Log'!C{working_row}"
    ws["H7"] = "Schedule working days"
    ws["I7"] = f"='Daily Log'!I{working_row}"
    for r in range(5, 8):
        ws.cell(r, 8).font = _font(10, True)
        ws.cell(r, 8).border = thin
        ws.cell(r, 8).alignment = Alignment(vertical="center")
        ws.cell(r, 8).fill = _fill(SLATE)
        ws.cell(r, 9).font = _font(11, True, TEAL)
        ws.cell(r, 9).alignment = center
        ws.cell(r, 9).border = thin
        ws.cell(r, 9).fill = _fill(AMBER)

    ws["H10"] = "Low tracker days"
    ws["I10"] = f"={low_tracker}"
    inputs = report.get("inputs") or {}
    warnings_on = warnings_apply_for_month(report.get("month_year") or "")
    # Warning counts stay visible for managers — they do not feed into Reporting score (I14).
    ws["H11"] = "Verbal warning"
    ws["I11"] = int(inputs["verbal_warnings"]) if warnings_on and inputs.get("verbal_warnings") is not None else None
    ws["H12"] = "Email warning"
    ws["I12"] = int(inputs["email_warnings"]) if warnings_on and inputs.get("email_warnings") is not None else None
    ws["H13"] = "Letter / issue warning"
    ws["I13"] = int(inputs["letter_warnings"]) if warnings_on and inputs.get("letter_warnings") is not None else None
    ws["H14"] = "Total instances (score)"
    ws["I14"] = "=I10"
    for r in range(10, 15):
        ws.cell(r, 8).font = _font(10, r == 14)
        ws.cell(r, 8).border = thin
        ws.cell(r, 8).alignment = Alignment(vertical="center")
        ws.cell(r, 9).font = _font(11, True, TEAL)
        ws.cell(r, 9).alignment = center
        ws.cell(r, 9).border = thin
        ws.cell(r, 9).fill = _fill(AMBER if r in (10, 14) else "FFF2CC")

    ws["H16"] = "Weekly-goal warnings (info only — no KRA point deduction)"
    ws["H16"].font = _font(9, True, MUTED)
    ws.merge_cells("H16:I16")
    ws["H17"] = (
        "2 consecutive missed weeks = Verbal warning. "
        "3rd consecutive missed week = Email warning. "
        "4th+ consecutive missed week = Letter / issue warning. "
        "These counts are for reference only and do not change Reporting Adherence points."
    )
    ws["H17"].font = _font(9, False, MUTED)
    ws["H17"].alignment = wrap
    ws.merge_cells("H17:I18")
    ws.row_dimensions[17].height = 48
    ws.row_dimensions[18].height = 20

    ws["B15"] = "Total earned"
    ws["C15"] = "=C5+C7+C9+C11+C13"
    ws["D15"] = '=IF(D5="",0,D5)+IF(D7="",0,D7)+IF(D9="",0,D9)+D11+IF(D13="",0,D13)'
    ws["E15"] = ""
    ws["F15"] = '=IF(C15=0,"",D15/C15)'
    for col in range(2, 7):
        cell = ws.cell(15, col)
        cell.font = _font(12, True, WHITE)
        cell.fill = _fill(TEAL)
        cell.alignment = center if col != 5 else wrap
        cell.border = thin
    ws["C15"].number_format = "0"
    ws["D15"].number_format = "0.00"
    ws["F15"].number_format = "0.0%"
    ws.row_dimensions[15].height = 28

    _add_ratio_bands(ws, "D5", "$D$5", "$C$5")
    _add_ratio_bands(ws, "F5", "$F$5", "1")
    _add_ratio_bands(ws, "D7", "$D$7", "$C$7")
    _add_ratio_bands(ws, "F7", "$F$7", "1")
    _add_ratio_bands(ws, "D9", "$D$9", "$C$9")
    _add_ratio_bands(ws, "F9", "$F$9", "1")
    _add_reporting_bands(ws, "D11", "$I$14")
    _add_reporting_bands(ws, "F11", "$I$14")
    _add_reporting_bands(ws, "I10", "$I$10")
    _add_reporting_bands(ws, "I14", "$I$14")
    _add_ratio_bands(ws, "D15", "$D$15", "$C$15")
    _add_ratio_bands(ws, "F15", "$F$15", "1")

    for col, width in {"A": 8, "B": 64, "C": 12, "D": 14, "E": 78, "F": 14, "G": 3, "H": 32, "I": 18}.items():
        ws.column_dimensions[col].width = width
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = "1:4"
    ws.page_setup.horizontalCentered = True
    ws.oddFooter.right.text = "Page &P of &N"
