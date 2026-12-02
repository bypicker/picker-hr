"""تصدير التقرير الشهري إلى Excel (للرواتب)."""
from __future__ import annotations

import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import config

DEEP_BLUE = "0C527F"
CREAM = "F4EFE8"
BEIGE = "E6DCCE"
ALERT = "8E2A20"

STATUS_AR = {
    "absent": "غائب", "off_day": "عطلة أسبوعية", "holiday": "عطلة رسمية", "on_leave": "إجازة",
    "working": "على رأس العمل", "on_break": "في الاستراحة", "left_complete": "مكتمل", "left_short": "ناقص",
}
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر",
             "أكتوبر", "نوفمبر", "ديسمبر"]
DAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]

HEAD_FONT = Font(bold=True, color="FFFFFF", name="Arial")
HEAD_FILL = PatternFill("solid", fgColor=DEEP_BLUE)
BAND_FILL = PatternFill("solid", fgColor=CREAM)
THIN = Side(style="thin", color=BEIGE)
BORDER = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
BODY_FONT = Font(name="Arial")
ALERT_FONT = Font(name="Arial", color=ALERT, bold=True)


def hours(sec: int) -> float:
    """ساعات بكسور عشرية (أسهل للرواتب من hh:mm)."""
    return round(sec / 3600, 2)


def _local(ts) -> str:
    return ts.astimezone(config.TIMEZONE).strftime("%H:%M") if ts else ""


def _sheet(wb, title: str, headers: list[str], widths: list[int], first: bool = False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title
    ws.sheet_view.rightToLeft = True
    ws.append(headers)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
        c = ws.cell(row=1, column=i)
        c.font, c.fill, c.alignment, c.border = HEAD_FONT, HEAD_FILL, CENTER, BORDER
    ws.row_dimensions[1].height = 34
    ws.freeze_panes = "C2"
    return ws


def _style_rows(ws, alert_cols: set[int] = frozenset()):
    for r, row in enumerate(ws.iter_rows(min_row=2), start=2):
        for c in row:
            c.alignment, c.border = CENTER, BORDER
            c.font = ALERT_FONT if c.column in alert_cols and c.value not in (0, "", None) else BODY_FONT
            if r % 2 == 0:
                c.fill = BAND_FILL
    if ws.max_row > 1:
        ws.auto_filter.ref = ws.dimensions


def monthly_xlsx(rep: dict) -> bytes:
    wb = Workbook()
    req_h = rep["required_hours"]

    # ---------- الملخص ----------
    headers = ["الرقم الوظيفي", "الموظف", "القسم", "أيام الدوام", "أيام الحضور", "أيام الغياب", "أيام الإجازة",
               "مرات التأخير", "دقائق التأخير", "ساعات العمل", "الساعات المطلوبة", "ساعات النقص",
               "أيام النقص", "الإضافي المحسوب", "الإضافي المعتمد", "ساعات الاستئذان", "مرات تجاوز الاستراحة",
               "مرات الخروج من الصالة", "دقائق خارج الصالة", "غياب بإشعار", "غياب بدون إشعار", "خصم الغياب (أيام)", "أيام الانتداب", "بدل الانتداب"]
    ws = _sheet(wb, "الملخص", headers, [13, 24, 16, 11, 11, 11, 11, 11, 11, 12, 13, 12, 11, 12, 12, 13, 13, 13, 13, 11, 11, 13, 11, 12],
                first=True)
    for e in rep["employees"]:
        ws.append([e["code"], e["name"], e["department"] or "", e["workdays"], e["present_days"], e["absent_days"],
                   e["leave_days"], e["late_count"], round(e["late_seconds"] / 60), hours(e["worked_seconds"]),
                   hours(e["required_seconds"]), hours(e["short_seconds"]), e["short_days"],
                   hours(e["overtime_seconds"]), hours(e["overtime_approved_seconds"]), hours(e["permission_seconds"]),
                   e["break_over_count"], e["exit_count"], round(e["outside_seconds"] / 60),
                   e["notice_days"], e["no_notice_days"], e["absence_deduction_days"],
                   e["assignment_days"], e["assignment_allowance"]])
    _style_rows(ws, alert_cols={6, 8, 9, 12, 13, 17})

    # ---------- التفاصيل اليومية ----------
    headers = ["الرقم الوظيفي", "الموظف", "التاريخ", "اليوم", "الحالة", "الحضور", "الانصراف", "ساعات العمل",
               "الاستراحة (دقيقة)", "التأخير (دقيقة)", "النقص (ساعة)", "الإضافي (ساعة)", "ملاحظات"]
    ws = _sheet(wb, "التفاصيل اليومية", headers, [13, 24, 12, 11, 14, 10, 10, 11, 12, 12, 11, 11, 30])
    for e in rep["employees"]:
        for d in e.get("days", []):
            notes = []
            if d["holiday"]:
                notes.append(d["holiday"])
            if d["leave"]:
                notes.append(rep.get("leave_types", {}).get(d["leave"]["type"], "إجازة"))
            for p in d["permissions"]:
                notes.append(f"استئذان {p['from']}–{p['to']}")
            if d["break_over_seconds"]:
                notes.append(f"تجاوز الاستراحة {round(d['break_over_seconds'] / 60)} د")
            if d["sources"]:
                notes.append(" + ".join("جهاز المصنع" if s == "kiosk" else "جوال" for s in d["sources"]))
            has_events = bool(d["first_check_in"])
            short = d["remaining_seconds"] if has_events and d["status"] not in ("working", "on_break") else 0
            ws.append([e["code"], e["name"], d["date"].isoformat(), DAYS_AR[d["date"].weekday()],
                       STATUS_AR.get(d["status"], d["status"]), _local(d["first_check_in"]),
                       _local(d["last_check_out"]), hours(d["worked_seconds"]) if has_events else "",
                       round(d["break_seconds"] / 60) if has_events else "",
                       round(d["late_seconds"] / 60) if d["late_seconds"] else "",
                       hours(short) if short else "", hours(d["overtime_seconds"]) if d["overtime_seconds"] else "",
                       "، ".join(notes)])
    _style_rows(ws, alert_cols={10, 11})
    for row in ws.iter_rows(min_row=2, min_col=5, max_col=5):
        for c in row:
            if c.value in ("غائب", "ناقص"):
                c.font = ALERT_FONT

    # ---------- معلومات ----------
    ws = wb.create_sheet("معلومات")
    ws.sheet_view.rightToLeft = True
    info = [
        ("التقرير", f"تقرير الحضور الشهري — {MONTHS_AR[rep['month'] - 1]} {rep['year']}"),
        ("الفترة", f"{rep['start'].isoformat()} إلى {rep['through'].isoformat() if rep['through'] else '—'}"),
        ("النطاق", "كل الشركة" if rep["scope"] == "all" else
         rep["scope"] if rep["scope"] == "فريقي" else f"قسم {rep['scope']}"),
        ("ساعات العمل المطلوبة يومياً", f"{req_h:g} ساعات (لا تُحتسب الاستراحة منها)"),
        ("العطل الرسمية", "، ".join(f"{h['name']} ({h['date'].isoformat()})" for h in rep["holidays"]) or "—"),
        ("ملاحظة", "لا يُحتسب اليوم الحالي غياباً أو نقصاً حتى ينتهي."),
        ("تاريخ التصدير", datetime.now(config.TIMEZONE).strftime("%Y-%m-%d %H:%M")),
    ]
    for k, v in info:
        ws.append([k, v])
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 70
    for row in ws.iter_rows():
        row[0].font = Font(bold=True, color=DEEP_BLUE, name="Arial")
        row[1].font = BODY_FONT
        row[1].alignment = Alignment(wrap_text=True, vertical="top")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
