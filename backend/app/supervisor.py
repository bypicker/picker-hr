"""لوحة مشرف الموظفين: كل اللي يحتاجه في شاشة وحدة.

- برّا الصالة الحين (والمتأخرين في الرجوع أولاً)
- داخل الصالة: كم استهلك من البريك، وكم مرة طلع
- ما سجّلوا حضور اليوم، واللي انصرفوا، واللي في إجازة
- آخر الحركات

التسجيل بالنيابة يستخدم /api/admin/punch (نفس صلاحيات المشرف ونطاقه).
"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends

from . import db, report
from .deps import require_staff
from .hall import hall_now, reasons
from .leaves import LEAVE_TYPES
from .report import visible_department
from .workday import ABSENT, LEFT_COMPLETE, LEFT_SHORT, ON_LEAVE, at

router = APIRouter()


@router.get("/api/supervisor/board")
def board(me=Depends(require_staff)):
    now = db.utcnow()
    today = db.local_date(now)
    hall = hall_now(me)
    outside = [e for e in hall["outside"] if e["id"] != me["id"]]
    inside = [e for e in hall["inside"] if e["id"] != me["id"]]
    with db.connect() as conn:
        daily = report.daily_report(conn, today, now, viewer=me)
        by_id = {e["id"]: e for e in daily["employees"]}
        limit = daily["break_limit_seconds"]

        def extra(e: dict) -> dict:
            d = by_id.get(e["id"], {})
            return {**e, "late_seconds": d.get("late_seconds", 0), "first_check_in": d.get("first_check_in"),
                    "break_left_seconds": limit - e["break_seconds"]}

        not_in, left, on_leave = [], [], []
        on_shift = {x["id"] for x in outside + inside}   # منهم اللي حضورهم من أمس (وردية ليلية / بعد منتصف الليل)
        for e in daily["employees"]:
            if e["id"] == me["id"]:
                continue   # حركاته من صفحة البصمة حقته
            if e["id"] in on_shift and e["status"] == ABSENT:
                continue
            base = {"id": e["id"], "code": e["code"], "name": e["name"], "job_title": e["job_title"],
                    "department": e["department"]}
            if e["status"] == ABSENT:
                start = (e.get("shift") or {}).get("start_time")
                started = start is not None and now >= at(today, start)
                not_in.append({**base, "shift_start": start, "shift_started": started})
            elif e["status"] in (LEFT_COMPLETE, LEFT_SHORT):
                left.append({**base, "last_check_out": e["last_check_out"], "worked_seconds": e["worked_seconds"],
                             "completed": e["completed"], "break_seconds": e["break_seconds"]})
            elif e["status"] == ON_LEAVE:
                lt = (e.get("leave") or {}).get("type")
                on_leave.append({**base, "leave_type": lt, "leave_label": LEAVE_TYPES.get(lt, "إجازة")})
        not_in.sort(key=lambda x: (not x["shift_started"], x["name"]))

        dept = visible_department(me)
        since = (now - timedelta(hours=24)).isoformat()   # الأوقات محفوظة UTC بنفس الصيغة
        recent = [dict(r) for r in conn.execute(
            "SELECT ev.id, ev.action, ev.ts, ev.source, e.name, r.name AS reason, rb.name AS recorded_by_name"
            " FROM attendance_events ev JOIN employees e ON e.id = ev.employee_id"
            " LEFT JOIN exit_reasons r ON r.id = ev.reason_id"
            " LEFT JOIN employees rb ON rb.id = ev.recorded_by"
            " WHERE ev.ts >= ?" + (" AND COALESCE(e.department, '') = ?" if dept is not None else "") +
            " ORDER BY ev.ts DESC, ev.id DESC LIMIT 15",
            (since, dept) if dept is not None else (since,))]
        exit_reasons = reasons(conn)

    return {
        "server_time": now,
        "timezone": daily["timezone"],
        "work_date": today,
        "is_workday": daily["is_workday"],
        "holiday": daily["holiday"],
        "scope": hall["scope"],
        "me": {"id": me["id"], "name": me["name"], "role": me["role"]},
        "break_limit_seconds": limit,
        "outside": [extra(e) for e in outside],
        "inside": sorted((extra(e) for e in inside), key=lambda x: x["name"]),
        "not_in": not_in,
        "left": left,
        "on_leave": on_leave,
        "recent": recent,
        "reasons": exit_reasons,
        "totals": {"outside": len(outside), "inside": len(inside),
                   "overdue": sum(1 for x in outside if x["overdue"]), "not_in": len(not_in), "not_in_late": sum(1 for x in not_in if x["shift_started"]),
                   "left": len(left), "on_leave": len(on_leave),
                   "break_over": sum(1 for e in inside + outside if e["break_over_seconds"] > 0)},
    }
