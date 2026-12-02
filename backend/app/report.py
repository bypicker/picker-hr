"""تقارير الحضور — اليومي والشهري — للوحة المدير والموارد البشرية."""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta

from . import absence, config, db
from .attendance import Event
from .workday import (ABSENT, HOLIDAY, LEFT_SHORT, OFF_DAY, ON_BREAK, ON_LEAVE, WORKING,  # noqa: F401
                      at, evaluate_day, is_workday, load_context)


def shift_start_at(work_date: date, start_time: str | None = None) -> datetime:
    return at(work_date, start_time or config.SHIFT_START)


def subordinates(conn, manager_id: int) -> set[int]:
    """كل من تحت المدير في التسلسل (المباشرين ومن تحتهم)."""
    rows = conn.execute(
        "WITH RECURSIVE t(id) AS (SELECT id FROM employees WHERE manager_id = ?"
        " UNION SELECT e.id FROM employees e JOIN t ON e.manager_id = t.id) SELECT id FROM t",
        (manager_id,)).fetchall()
    return {r[0] for r in rows} - {manager_id}


def visible_ids(conn, viewer) -> set[int] | None:
    """من يقدر المشاهد يشوفهم. None = الكل.
    - الموارد البشرية، أو نطاق "كل الشركة": الكل.
    - قائد الفريق: الصالة كلها (قسمه) + من يتبعونه.
    - المدير: كل من تحته في التسلسل (المدير المباشر).
    """
    if viewer is None or viewer["role"] in db.HR_ROLES or viewer["scope"] == "all":
        return None
    ids = subordinates(conn, viewer["id"]) | {viewer["id"]}
    if viewer["role"] == "supervisor":
        ids |= {r[0] for r in conn.execute("SELECT id FROM employees WHERE COALESCE(department, '') = ?",
                                            (viewer["department"] or "",))}
    return ids


def scope_label(viewer) -> str | None:
    if viewer is None or viewer["role"] in db.HR_ROLES or viewer["scope"] == "all":
        return None
    if viewer["role"] == "supervisor":
        return viewer["department"] or "بدون قسم"
    return "فريقي"


def scope_clause(conn, viewer, col: str = "id") -> tuple[str, list]:
    """شرط SQL للنطاق: ("", []) للكل، أو " AND col IN (...)"."""
    ids = visible_ids(conn, viewer)
    if ids is None:
        return "", []
    if not ids:
        return " AND 0", []
    return f" AND {col} IN ({','.join('?' * len(ids))})", sorted(ids)


def visible_employees(conn, viewer, on_or_after: date | None = None):
    """الموظفون الفعّالون في نطاق المشاهد، وبدون من لم يباشر بعد. يرجّع (الصفوف، اسم النطاق أو None للكل)."""
    clause, args = scope_clause(conn, viewer, "id")
    sql = "SELECT * FROM employees WHERE active = 1" + clause
    if on_or_after is not None:
        sql += " AND (hire_date IS NULL OR hire_date <= ?)"
        args.append(on_or_after.isoformat())
    return conn.execute(sql + " ORDER BY code", args).fetchall(), scope_label(viewer)


def _events_by_emp_day(conn, start: date, end: date) -> dict:
    rows = conn.execute(
        db.EVENT_SELECT + " WHERE ev.work_date BETWEEN ? AND ? ORDER BY ev.employee_id, ev.ts, ev.id",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    out: dict = {}
    for r in rows:
        d = date.fromisoformat(r["work_date"])
        bucket = out.setdefault((r["employee_id"], d), {"events": [], "sources": set()})
        bucket["events"].append(db.row_to_event(r))
        bucket["sources"].add(r["source"])
    return out


# ======================================================
# اليومي
# ======================================================

def daily_report(conn, work_date: date, now: datetime, viewer=None) -> dict:
    ctx = load_context(conn, work_date, work_date)
    employees, dept = visible_employees(conn, viewer, on_or_after=work_date)
    by_day = _events_by_emp_day(conn, work_date, work_date)

    out = []
    for emp in employees:
        b = by_day.get((emp["id"], work_date), {"events": [], "sources": set()})
        day = evaluate_day(emp, work_date, b["events"], ctx, now)
        out.append({
            "id": emp["id"], "code": emp["code"], "name": emp["name"],
            "job_title": emp["job_title"], "department": emp["department"],
            **{k: v for k, v in day.items() if k != "date"},
            "sources": sorted(b["sources"]),
        })

    count = lambda pred: sum(1 for e in out if pred(e))  # noqa: E731
    present = lambda e: e["status"] not in (ABSENT, ON_LEAVE, OFF_DAY, HOLIDAY)  # noqa: E731
    return {
        "work_date": work_date,
        "is_today": work_date == db.local_date(now),
        "is_workday": is_workday(ctx, work_date),
        "holiday": ctx.holidays.get(work_date),
        "server_time": now,
        "timezone": str(config.TIMEZONE),
        "scope": "all" if dept is None else (dept or "بدون قسم"),
        "shifts": [{"name": s["name"], "start_time": s["start_time"], "grace_minutes": s["grace_minutes"]}
                   for s in ctx.shifts.values() if s["active"]],
        "required_seconds": ctx.rules["required_seconds"],
        "break_limit_seconds": ctx.rules["break_limit_seconds"],
        "totals": {
            "employees": len(out),
            "present": count(present),
            "absent": count(lambda e: e["status"] == ABSENT),
            "on_leave": count(lambda e: e["status"] == ON_LEAVE),
            "working": count(lambda e: e["status"] == WORKING),
            "on_break": count(lambda e: e["status"] == ON_BREAK),
            "late": count(lambda e: e["late_seconds"] > 0),
            "break_over": count(lambda e: e["break_over_seconds"] > 0),
            "left_short": count(lambda e: e["status"] == LEFT_SHORT),
            "completed": count(lambda e: present(e) and e["completed"]),
        },
        "employees": out,
    }


# ======================================================
# الشهري
# ======================================================

def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def monthly_report(conn, year: int, month: int, now: datetime, viewer=None, with_days: bool = False) -> dict:
    """ملخص شهر لكل موظف. الأيام المستقبلية لا تُحسب، واليوم الحالي لا يُحسب غياب أو نقص."""
    start, end = month_bounds(year, month)
    today = db.local_date(now)
    last = min(end, today)
    ctx = load_context(conn, start, end)
    employees, dept = visible_employees(conn, viewer, on_or_after=last if last >= start else start)
    by_day = _events_by_emp_day(conn, start, end) if last >= start else {}
    acfg = absence.settings(conn)
    a_notices = absence.notices(conn, start, end)
    a_rulings = absence.rulings(conn, start, end)
    absent_dates: dict[int, list[date]] = {}

    rows = []
    for emp in employees:
        hire = date.fromisoformat(emp["hire_date"]) if emp["hire_date"] else None
        t = dict(workdays=0, present_days=0, absent_days=0, leave_days=0, late_count=0, late_seconds=0,
                 worked_seconds=0, required_seconds=0, short_seconds=0, overtime_seconds=0,
                 break_over_count=0, permission_seconds=0, short_days=0, exit_count=0, outside_seconds=0)
        days = []
        d = start
        while d <= last:
            if hire and d < hire:
                d += timedelta(days=1)
                continue
            b = by_day.get((emp["id"], d), {"events": [], "sources": set()})
            day = evaluate_day(emp, d, b["events"], ctx, now)
            st = day["status"]
            # اليوم الحالي: يُحسب فقط إذا الموظف حضر، والنقص فقط إذا انصرف
            counts = d < today or bool(b["events"])
            day_over = d < today or st not in (WORKING, ON_BREAK)
            if day["workday"]:
                t["workdays"] += 1
            if st == ON_LEAVE:
                t["leave_days"] += 1
            elif st == ABSENT and d < today:
                t["absent_days"] += 1
                absent_dates.setdefault(emp["id"], []).append(d)
            if b["events"]:
                t["present_days"] += 1
            t["late_count"] += 1 if day["late_seconds"] else 0
            t["late_seconds"] += day["late_seconds"]
            t["worked_seconds"] += day["worked_seconds"]
            t["permission_seconds"] += day["permission_seconds"]
            t["break_over_count"] += 1 if day["break_over_seconds"] else 0
            t["overtime_seconds"] += day["overtime_seconds"]
            t["exit_count"] += day["exit_count"]
            t["outside_seconds"] += day["outside_seconds"]
            if counts:
                t["required_seconds"] += day["required_seconds"]
            if b["events"] and day_over and day["remaining_seconds"] > 0:
                t["short_seconds"] += day["remaining_seconds"]
                t["short_days"] += 1
            if with_days:
                days.append({**day, "sources": sorted(b["sources"])})
            d += timedelta(days=1)
        rows.append({
            "id": emp["id"], "code": emp["code"], "name": emp["name"],
            "job_title": emp["job_title"], "department": emp["department"],
            **t, **({"days": days} if with_days else {}),
        })

    from . import assignments
    trips = assignments.month_totals(conn, start, end)
    for row in rows:
        t = trips.get(row["id"], [0, 0.0])
        row["assignment_days"], row["assignment_allowance"] = t[0], round(t[1], 2)

    # الإضافي المعتمد فقط هو المحتسب في الصرف
    ot = {r["employee_id"]: r for r in conn.execute("SELECT * FROM overtime_approvals WHERE month = ?", (f"{year:04d}-{month:02d}",))}
    for row in rows:
        a = ot.get(row["id"])
        row["overtime_approved_seconds"] = a["approved_seconds"] if a is not None and a["status"] == "approved" else 0
        row["overtime_status"] = a["status"] if a is not None else ("none" if not row["overtime_seconds"] else "unreviewed")

    # خصم الغياب: بإشعار = يوم، وبدون إشعار = أجر اليوم + الجزاء بحسب قرار المدير
    for row in rows:
        row.update(notice_days=0, no_notice_days=0, absence_deduction_days=0.0, absences=[])
        dates = absent_dates.get(row["id"], [])
        if not dates:
            continue
        prior = _prior_no_notice(conn, row["id"], start, ctx, now, acfg) if any(
            (row["id"], x.isoformat()) not in a_notices for x in dates) else 0
        n = prior
        for x in dates:
            iso = x.isoformat()
            has = (row["id"], iso) in a_notices
            if not has:
                n += 1
            ch = absence.day_charge(conn, acfg, has, a_rulings.get((row["id"], iso)), n)
            row["notice_days" if has else "no_notice_days"] += 1
            row["absence_deduction_days"] = round(row["absence_deduction_days"] + ch["deduction_days"], 2)
            row["absences"].append({"date": iso, **ch})

    sum_ = lambda k: sum(r[k] for r in rows)  # noqa: E731
    return {
        "year": year, "month": month, "start": start, "end": end,
        "through": last if last >= start else None,
        "is_current": start <= today <= end,
        "scope": "all" if dept is None else (dept or "بدون قسم"),
        "leave_types": db.leave_type_labels(conn),
        "timezone": str(config.TIMEZONE),
        "required_hours": ctx.rules["required_hours"],
        "holidays": [{"date": k, "name": v} for k, v in sorted(ctx.holidays.items())],
        "totals": {k: sum_(k) for k in ("absent_days", "leave_days", "late_count", "short_seconds",
                                        "overtime_seconds", "break_over_count", "worked_seconds",
                                        "exit_count", "outside_seconds")},
        "employees": rows,
    }


def _prior_no_notice(conn, emp_id: int, month_start: date, ctx, now, acfg) -> int:
    """عدد أيام الغياب بدون إشعار قبل هذا الشهر ضمن فترة التكرار (تحدد درجة الجزاء)."""
    from .workday import evaluate_day
    begin = month_start - timedelta(days=absence.REPEAT_DAYS)
    end = month_start - timedelta(days=1)
    emp = conn.execute("SELECT * FROM employees WHERE id = ?", (emp_id,)).fetchone()
    pctx = load_context(conn, begin, end)
    pn = absence.notices(conn, begin, end)
    ev = _events_by_emp_day(conn, begin, end)
    hire = date.fromisoformat(emp["hire_date"]) if emp["hire_date"] else None
    n, d = 0, begin
    while d <= end:
        if not (hire and d < hire):
            b = ev.get((emp_id, d), {"events": []})
            if evaluate_day(emp, d, b["events"], pctx, now)["status"] == ABSENT and (emp_id, d.isoformat()) not in pn:
                n += 1
        d += timedelta(days=1)
    return n
