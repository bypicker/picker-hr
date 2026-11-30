"""تقييم يوم عمل لموظف: هل هو يوم دوام؟ عطلة؟ إجازة؟ استئذان؟ تأخير؟

يُستخدم في التقرير اليومي والشهري حتى تكون الحسابات واحدة في كل مكان.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time

from . import config, db
from .attendance import Event, summarize

# حالات اليوم
ABSENT = "absent"                # يوم دوام بدون حضور ولا إجازة
OFF_DAY = "off_day"              # عطلة أسبوعية
HOLIDAY = "holiday"              # عطلة رسمية
ON_LEAVE = "on_leave"            # إجازة معتمدة
WORKING = "working"
ON_BREAK = "on_break"
LEFT_COMPLETE = "left_complete"
LEFT_SHORT = "left_short"


def at(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=config.TIMEZONE)


def minutes_between(a: str, b: str) -> int:
    ha, ma = map(int, a.split(":"))
    hb, mb = map(int, b.split(":"))
    return (hb * 60 + mb) - (ha * 60 + ma)


@dataclass
class Context:
    """كل ما يلزم لتقييم الأيام — يُحمّل مرة وحدة للفترة كاملة."""
    rules: dict
    shifts: dict
    default_shift: object
    holidays: dict                       # date -> name
    leaves: dict = field(default_factory=dict)       # employee_id -> [rows] (إجازات معتمدة)
    permissions: dict = field(default_factory=dict)  # (employee_id, date) -> [rows]

    def shift_for(self, emp):
        return self.shifts.get(emp["shift_id"]) or self.default_shift

    def leave_on(self, emp_id: int, d: date):
        iso = d.isoformat()
        return next((l for l in self.leaves.get(emp_id, []) if l["start_date"] <= iso <= l["end_date"]), None)


def load_context(conn, start: date, end: date) -> Context:
    shifts = {r["id"]: r for r in conn.execute("SELECT * FROM shifts")}
    ctx = Context(
        rules=db.get_rules(conn),
        shifts=shifts,
        default_shift=next((s for s in shifts.values() if s["is_default"] and s["active"]), None),
        holidays={date.fromisoformat(r["date"]): r["name"] for r in conn.execute(
            "SELECT * FROM holidays WHERE date BETWEEN ? AND ?", (start.isoformat(), end.isoformat()))},
    )
    for r in conn.execute(
        "SELECT * FROM leave_requests WHERE status = 'approved' AND start_date <= ? AND end_date >= ?",
        (end.isoformat(), start.isoformat()),
    ):
        if r["kind"] == "leave":
            ctx.leaves.setdefault(r["employee_id"], []).append(r)
        else:
            ctx.permissions.setdefault((r["employee_id"], date.fromisoformat(r["start_date"])), []).append(r)
    return ctx


def is_workday(ctx: Context, d: date) -> bool:
    return d.weekday() in ctx.rules["work_days"] and d not in ctx.holidays


def day_requirements(emp, d: date, ctx: Context) -> dict:
    """الساعات المطلوبة في يوم: صفر في العطل والإجازات، وتنقص بمدة الاستئذان."""
    workday = is_workday(ctx, d)
    leave = ctx.leave_on(emp["id"], d) if workday else None
    perms = ctx.permissions.get((emp["id"], d), []) if workday else []
    perm_seconds = sum(minutes_between(p["from_time"], p["to_time"]) * 60 for p in perms)
    required = ctx.rules["required_seconds"] if workday and not leave else 0
    return {"workday": workday, "leave": leave, "perms": perms, "perm_seconds": perm_seconds,
            "required": max(0, required - perm_seconds)}


def evaluate_day(emp, d: date, events: list[Event], ctx: Context, now: datetime) -> dict:
    """تقييم يوم واحد لموظف واحد."""
    rules = ctx.rules
    shift = ctx.shift_for(emp)
    req = day_requirements(emp, d, ctx)
    workday, leave, perms, perm_seconds, required = (
        req["workday"], req["leave"], req["perms"], req["perm_seconds"], req["required"])

    s = summarize(events, now, required, rules["break_limit_seconds"])

    if events:
        status = {"working": WORKING, "on_break": ON_BREAK}.get(
            s["state"], LEFT_COMPLETE if s["completed"] else LEFT_SHORT)
    elif leave:
        status = ON_LEAVE
    elif d in ctx.holidays:
        status = HOLIDAY
    elif not workday:
        status = OFF_DAY
    else:
        status = ABSENT

    # التأخير: من بداية الوردية، أو من نهاية الاستئذان إذا كان الاستئذان في أول الدوام
    late_seconds = 0
    if s["first_check_in"] and shift and workday and not leave:
        start = at(d, shift["start_time"])
        for p in perms:
            if p["from_time"] <= shift["start_time"] < p["to_time"]:
                start = max(start, at(d, p["to_time"]))
        diff = (s["first_check_in"] - start).total_seconds()
        if diff > shift["grace_minutes"] * 60:
            late_seconds = int(diff)

    return {
        "date": d,
        "status": status,
        "workday": workday,
        "holiday": ctx.holidays.get(d),
        "leave": {"id": leave["id"], "type": leave["leave_type"]} if leave else None,
        "permission_seconds": perm_seconds,
        "permissions": [{"from": p["from_time"], "to": p["to_time"]} for p in perms],
        "shift": {"name": shift["name"], "start_time": shift["start_time"]} if shift else None,
        "late_seconds": late_seconds,
        **{k: s[k] for k in ("first_check_in", "last_check_out", "worked_seconds", "break_seconds",
                             "break_over_seconds", "remaining_seconds", "overtime_seconds",
                             "completed", "current_since", "required_seconds",
                             "exit_count", "outside_seconds", "current_exit")},
    }
