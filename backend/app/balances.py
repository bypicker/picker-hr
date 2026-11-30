"""رصيد الإجازة السنوية.

المتاح = الاستحقاق + التعديلات − المستخدم (معتمد) − المحجوز (معلّق)

- الاستحقاق: رصيد الموظف (أو الافتراضي)، وبالنسبة في سنة المباشرة.
- أيام الإجازة تُحسب حسب الإعداد: أيام الدوام فقط (بدون العطل الأسبوعية والرسمية) أو كل الأيام.
- الإجازة اللي تمتد بين سنتين تنقسم على السنتين.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

from . import db


class LeaveCalendar:
    """يحسب أيام الإجازة حسب إعدادات الشركة — يُحمّل مرة وحدة لكل طلب API."""

    def __init__(self, conn):
        self.rules = db.get_rules(conn)
        self.holidays = {r["date"] for r in conn.execute("SELECT date FROM holidays")}

    def counts(self, d: date) -> bool:
        if self.rules["leave_count_mode"] == "calendar":
            return True
        return d.weekday() in self.rules["work_days"] and d.isoformat() not in self.holidays

    def days_by_year(self, start: date, end: date) -> dict[int, int]:
        out: dict[int, int] = {}
        d = start
        while d <= end:
            if self.counts(d):
                out[d.year] = out.get(d.year, 0) + 1
            d += timedelta(days=1)
        return out

    def days(self, start: date, end: date) -> int:
        return sum(self.days_by_year(start, end).values())


def entitlement(emp, year: int, rules: dict) -> float:
    base = emp["annual_leave_days"] if emp["annual_leave_days"] is not None else rules["annual_leave_days"]
    hire = date.fromisoformat(emp["hire_date"]) if emp["hire_date"] else None
    if hire is None or hire.year < year:
        return float(base)
    if hire.year > year:
        return 0.0
    # سنة المباشرة: بالنسبة، مقرّب لأقرب نص يوم
    days_in_year = 366 if calendar.isleap(year) else 365
    remaining = (date(year, 12, 31) - hire).days + 1
    return round(base * remaining / days_in_year * 2) / 2


def balance(conn, emp, year: int, cal: LeaveCalendar | None = None, exclude_request_id: int | None = None) -> dict:
    cal = cal or LeaveCalendar(conn)
    ent = entitlement(emp, year, cal.rules)
    adj = conn.execute("SELECT COALESCE(SUM(days), 0) FROM leave_adjustments WHERE employee_id = ? AND year = ?",
                       (emp["id"], year)).fetchone()[0]
    used = pending = 0
    for r in conn.execute(
        "SELECT * FROM leave_requests WHERE employee_id = ? AND kind = 'leave' AND leave_type = 'annual'"
        " AND status IN ('approved','pending') AND start_date <= ? AND end_date >= ?",
        (emp["id"], f"{year}-12-31", f"{year}-01-01"),
    ):
        if r["id"] == exclude_request_id:
            continue
        n = cal.days_by_year(date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])).get(year, 0)
        if r["status"] == "approved":
            used += n
        else:
            pending += n
    total = ent + adj
    return {
        "year": year,
        "entitlement": ent,
        "adjustments": adj,
        "total": total,
        "used": used,
        "pending": pending,
        "remaining": total - used,               # بعد المعتمد
        "available": total - used - pending,     # المتاح لطلب جديد
    }
