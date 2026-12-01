"""باب صالة الإنتاج: أسباب الخروج، شاشة "الصالة الآن"، وتسجيل المشرف بالنيابة.

- كل خروج من الصالة = break_start مع سبب، والرجوع = break_end.
- الأسباب اللي counts_as_work = 1 (استلام مواد، مهمة) ما تنخصم من ساعات العمل.
- المشرف (المدير ضمن نطاقه أو الموارد البشرية) يقدر يسجل خروج/رجوع/حضور/انصراف لموظف،
  وتنحفظ هويته على الحركة (recorded_by) مع ملاحظة.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field

from . import db, odoo_sync
from .attendance import ACTIONS, InvalidTransition, summarize
from .deps import current_session, require_hr, require_staff
from .report import visible_department

router = APIRouter()


def reasons(conn, active_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM exit_reasons" + (" WHERE active = 1" if active_only else "") + " ORDER BY sort, id"
    return [{**dict(r), "counts_as_work": bool(r["counts_as_work"]), "is_default": bool(r["is_default"]),
             "active": bool(r["active"])} for r in conn.execute(sql)]


def check_reason(conn, reason_id: int | None) -> int | None:
    if reason_id is None:
        return None
    r = conn.execute("SELECT id FROM exit_reasons WHERE id = ? AND active = 1", (reason_id,)).fetchone()
    if r is None:
        raise HTTPException(422, "سبب الخروج غير موجود")
    return r["id"]


@router.get("/api/exit-reasons")
def list_reasons(_=Depends(current_session)):
    with db.connect() as conn:
        return reasons(conn)


# ---------- الصالة الآن ----------

def _in_scope(conn, viewer, employee_id: int):
    emp = conn.execute("SELECT * FROM employees WHERE id = ? AND active = 1", (employee_id,)).fetchone()
    dept = visible_department(viewer)
    if emp is None or (dept is not None and (emp["department"] or "") != dept):
        raise HTTPException(404, "الموظف غير موجود ضمن نطاقك")
    return emp


@router.get("/api/admin/hall")
def hall_now(me=Depends(require_staff)):
    """مين داخل الدوام الحين، ومين برّا ومن متى وليش."""
    now = db.utcnow()
    dept = visible_department(me)
    with db.connect() as conn:
        rules = db.get_rules(conn)
        alerts = {r["id"]: r["alert_minutes"] for r in conn.execute("SELECT id, alert_minutes FROM exit_reasons")}
        sql = "SELECT * FROM employees WHERE active = 1" + (" AND COALESCE(department,'') = ?" if dept is not None else "")
        emps = conn.execute(sql + " ORDER BY name", (dept,) if dept is not None else ()).fetchall()
        outside, inside = [], []
        for e in emps:
            state, last = db.current_state(conn, e["id"])
            if state == "off" or last is None:
                continue
            s = summarize(db.day_events(conn, e["id"], last.work_date), now,
                          rules["required_seconds"], rules["break_limit_seconds"])
            base = {"id": e["id"], "code": e["code"], "name": e["name"], "department": e["department"],
                    "job_title": e["job_title"], "exit_count": s["exit_count"],
                    "outside_seconds": s["outside_seconds"], "break_seconds": s["break_seconds"],
                    "break_over_seconds": s["break_over_seconds"]}
            if state == "on_break":
                cx = s["current_exit"]
                minutes = int((now - cx["since"]).total_seconds() // 60)
                limit = alerts.get(cx["reason_id"], 15)
                outside.append({**base, **cx, "minutes": minutes, "alert_minutes": limit,
                                "overdue": minutes >= limit})
            else:
                inside.append({**base, "since": s["current_since"], "worked_seconds": s["worked_seconds"]})
        outside.sort(key=lambda x: (not x["overdue"], -x["minutes"]))
    return {"server_time": now, "scope": "all" if dept is None else (dept or "بدون قسم"),
            "outside": outside, "inside": inside,
            "totals": {"outside": len(outside), "inside": len(inside),
                       "overdue": sum(1 for x in outside if x["overdue"])}}


class ManualPunchIn(BaseModel):
    employee_id: int
    action: Literal["check_in", "break_start", "break_end", "check_out"]
    reason_id: int | None = None
    note: str | None = Field(default=None, max_length=300)


@router.post("/api/admin/punch")
def manual_punch(body: ManualPunchIn, background: BackgroundTasks, me=Depends(require_staff)):
    """المشرف يسجل حركة بالنيابة — تنحفظ باسمه."""
    if body.action not in ACTIONS:
        raise HTTPException(422, "حركة غير معروفة")
    with db.connect() as conn:
        emp = _in_scope(conn, me, body.employee_id)
        if emp["id"] == me["id"]:
            raise HTTPException(403, "سجّل حركاتك الخاصة من صفحة البصمة، وليس بالنيابة")
        reason_id = check_reason(conn, body.reason_id) if body.action == "break_start" else None
        try:
            event = db.record_punch(conn, emp["id"], body.action, db.utcnow(), "supervisor",
                                    reason_id=reason_id, recorded_by=me["id"],
                                    note=(body.note or "").strip() or None)
        except InvalidTransition as exc:
            raise HTTPException(409, f"{emp['name']}: {exc}")
    background.add_task(odoo_sync.sync_day, emp["id"], event.work_date)
    return {"ok": True}


# ---------- إدارة الأسباب (الموارد البشرية) ----------

class ReasonIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    alert_minutes: int = Field(ge=1, le=480)
    counts_as_work: bool = False
    is_default: bool = False


@router.get("/api/admin/exit-reasons")
def admin_reasons(_=Depends(require_hr)):
    with db.connect() as conn:
        return reasons(conn)


@router.post("/api/admin/exit-reasons")
def create_reason(body: ReasonIn, _=Depends(require_hr)):
    with db.connect() as conn:
        sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM exit_reasons").fetchone()[0]
        rid = conn.execute("INSERT INTO exit_reasons (name, alert_minutes, counts_as_work, sort) VALUES (?,?,?,?)",
                           (body.name.strip(), body.alert_minutes, 1 if body.counts_as_work else 0, sort)).lastrowid
        if body.is_default:
            conn.execute("UPDATE exit_reasons SET is_default = (id = ?)", (rid,))
        return {"id": rid}


@router.put("/api/admin/exit-reasons/{reason_id}")
def update_reason(reason_id: int, body: ReasonIn, _=Depends(require_hr)):
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM exit_reasons WHERE id = ?", (reason_id,)).fetchone():
            raise HTTPException(404, "السبب غير موجود")
        conn.execute("UPDATE exit_reasons SET name = ?, alert_minutes = ?, counts_as_work = ? WHERE id = ?",
                     (body.name.strip(), body.alert_minutes, 1 if body.counts_as_work else 0, reason_id))
        if body.is_default:
            conn.execute("UPDATE exit_reasons SET is_default = (id = ?)", (reason_id,))
    return {"ok": True}


@router.delete("/api/admin/exit-reasons/{reason_id}")
def delete_reason(reason_id: int, _=Depends(require_hr)):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM exit_reasons WHERE id = ?", (reason_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "السبب غير موجود")
        if r["is_default"]:
            raise HTTPException(400, "لا يمكن حذف السبب الافتراضي — اختر سبباً افتراضياً غيره أولاً")
        conn.execute("UPDATE exit_reasons SET active = 0 WHERE id = ?", (reason_id,))  # الحركات القديمة تحتفظ به
    return {"ok": True}


def overdue_exits(conn, now) -> list[dict]:
    """للإشعارات: كل خروج مفتوح تجاوز وقت التنبيه."""
    out = []
    rows = conn.execute(
        "SELECT ev.id, ev.employee_id, ev.ts, r.name, r.alert_minutes FROM attendance_events ev"
        " JOIN exit_reasons r ON r.id = ev.reason_id WHERE ev.action = 'break_start' AND ev.ts >= ?",
        ((now - timedelta(hours=24)).isoformat(),)).fetchall()
    for r in rows:
        state, last = db.current_state(conn, r["employee_id"])
        if state != "on_break" or last is None or last.id != r["id"]:
            continue
        minutes = int((now - datetime.fromisoformat(r["ts"])).total_seconds() // 60)
        if minutes >= r["alert_minutes"]:
            out.append({"event_id": r["id"], "employee_id": r["employee_id"], "reason": r["name"],
                        "minutes": minutes, "alert_minutes": r["alert_minutes"]})
    return out
