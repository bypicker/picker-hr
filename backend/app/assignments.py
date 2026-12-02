"""الانتداب: يطلبه الموظف (إن كان مفعّلاً له) ← يعتمده المدير المباشر (أو الموارد البشرية).

- البدل اليومي ثابت حسب المستوى الوظيفي (مستويات ومبالغ من الإعدادات)، ويُثبَّت وقت الطلب.
- خلال الانتداب المعتمد: البصمة من أي مكان مع حفظ الموقع (بدون التقيّد بنطاق المصنع).
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import db, notify
from .deps import current_session, require_admin, require_hr
from .report import scope_clause, subordinates, visible_ids

router = APIRouter()
STATUS = {"pending": "بانتظار الاعتماد", "approved": "معتمد", "rejected": "مرفوض", "cancelled": "ملغى"}


def active_today(conn, emp_id: int, d: date):
    """انتداب معتمد يشمل اليوم (أو None)."""
    return conn.execute("SELECT * FROM assignments WHERE employee_id = ? AND status = 'approved'"
                        " AND start_date <= ? AND end_date >= ?", (emp_id, d.isoformat(), d.isoformat())).fetchone()


def month_totals(conn, start: date, end: date) -> dict:
    """employee_id -> (أيام الانتداب المعتمدة داخل الفترة، البدل) — تُقسَّم الأيام على الأشهر."""
    out: dict[int, list] = {}
    for r in conn.execute("SELECT * FROM assignments WHERE status = 'approved' AND start_date <= ? AND end_date >= ?",
                          (end.isoformat(), start.isoformat())):
        s = max(date.fromisoformat(r["start_date"]), start)
        e = min(date.fromisoformat(r["end_date"]), end)
        n = (e - s).days + 1
        t = out.setdefault(r["employee_id"], [0, 0.0])
        t[0] += n
        t[1] += n * r["daily_allowance"]
    return out


# ---------- المستويات (الإعدادات) ----------

class LevelIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    daily_allowance: float = Field(ge=0, le=100000)
    active: bool = True


@router.get("/api/admin/assignment-levels")
def levels(me=Depends(require_admin)):
    with db.connect() as conn:
        return [dict(r) | {"active": bool(r["active"])} for r in conn.execute("SELECT * FROM assignment_levels ORDER BY sort, name")]


@router.post("/api/admin/assignment-levels")
def add_level(body: LevelIn, me=Depends(require_hr)):
    with db.connect() as conn:
        n = conn.execute("SELECT COALESCE(MAX(sort),0)+1 FROM assignment_levels").fetchone()[0]
        code = f"lvl{n}"
        while conn.execute("SELECT 1 FROM assignment_levels WHERE code = ?", (code,)).fetchone():
            n += 1
            code = f"lvl{n}"
        conn.execute("INSERT INTO assignment_levels (code, name, daily_allowance, active, sort) VALUES (?,?,?,?,?)",
                     (code, body.name.strip(), body.daily_allowance, 1 if body.active else 0, n))
    return {"ok": True, "code": code}


@router.put("/api/admin/assignment-levels/{code}")
def edit_level(code: str, body: LevelIn, me=Depends(require_hr)):
    with db.connect() as conn:
        if conn.execute("UPDATE assignment_levels SET name = ?, daily_allowance = ?, active = ? WHERE code = ?",
                        (body.name.strip(), body.daily_allowance, 1 if body.active else 0, code)).rowcount == 0:
            raise HTTPException(404, "المستوى غير موجود")
    return {"ok": True}


# ---------- الموظف ----------

class AssignmentIn(BaseModel):
    destination: str = Field(min_length=2, max_length=120)
    start_date: date
    end_date: date
    reason: str | None = Field(default=None, max_length=300)


def _out(r, **extra) -> dict:
    return dict(r) | {"status_label": STATUS[r["status"]]} | extra


@router.get("/api/my/assignments")
def mine(emp=Depends(current_session)):
    with db.connect() as conn:
        lvl = conn.execute("SELECT * FROM assignment_levels WHERE code = ? AND active = 1", (emp["job_level"],)).fetchone() \
            if emp["job_level"] else None
        rows = conn.execute("SELECT * FROM assignments WHERE employee_id = ? ORDER BY start_date DESC LIMIT 30", (emp["id"],)).fetchall()
        cur = active_today(conn, emp["id"], db.local_date(db.utcnow()))
        return {"enabled": bool(emp["assignment_enabled"]), "daily_allowance": lvl["daily_allowance"] if lvl else None,
                "level": lvl["name"] if lvl else None, "active_now": cur["destination"] if cur else None,
                "requests": [_out(r) for r in rows]}


@router.post("/api/my/assignments")
def create(body: AssignmentIn, emp=Depends(current_session)):
    if not emp["assignment_enabled"]:
        raise HTTPException(403, "طلب الانتداب غير مفعّل لك. تواصل مع الموارد البشرية.")
    if body.end_date < body.start_date:
        raise HTTPException(422, "تاريخ النهاية قبل البداية")
    days = (body.end_date - body.start_date).days + 1
    if days > 60:
        raise HTTPException(422, "مدة الانتداب لا تتجاوز 60 يوماً")
    with db.connect() as conn:
        if body.start_date < db.local_date(db.utcnow()):
            raise HTTPException(422, "تاريخ بداية الانتداب لا يكون قبل اليوم")
        lvl = conn.execute("SELECT * FROM assignment_levels WHERE code = ? AND active = 1", (emp["job_level"],)).fetchone() \
            if emp["job_level"] else None
        if lvl is None:
            raise HTTPException(422, "لم يُحدَّد مستواك الوظيفي للانتداب. تواصل مع الموارد البشرية.")
        if conn.execute("SELECT 1 FROM assignments WHERE employee_id = ? AND status IN ('pending','approved')"
                        " AND start_date <= ? AND end_date >= ?",
                        (emp["id"], body.end_date.isoformat(), body.start_date.isoformat())).fetchone():
            raise HTTPException(409, "يوجد انتداب آخر يتداخل مع هذه الفترة")
        aid = conn.execute(
            "INSERT INTO assignments (employee_id, destination, start_date, end_date, reason, level_name, daily_allowance,"
            " days, total, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (emp["id"], body.destination.strip(), body.start_date.isoformat(), body.end_date.isoformat(),
             (body.reason or "").strip() or None, lvl["name"], lvl["daily_allowance"], days,
             days * lvl["daily_allowance"], db.utcnow().isoformat())).lastrowid
        m = notify.direct_manager(conn, emp["id"])
        to = [m["id"]] if m is not None and m["role"] == "manager" else notify.hr_managers(conn, exclude=emp["id"])
        notify.notify_many(conn, to, "assignment", f"طلب انتداب من {emp['name']}",
                           f"{body.destination.strip()} — {body.start_date} إلى {body.end_date}", "/admin", f"assign:{aid}")
    return {"ok": True, "id": aid}


@router.post("/api/my/assignments/{aid}/cancel")
def cancel(aid: int, emp=Depends(current_session)):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM assignments WHERE id = ? AND employee_id = ?", (aid, emp["id"])).fetchone()
        if r is None:
            raise HTTPException(404, "الطلب غير موجود")
        if r["status"] != "pending":
            raise HTTPException(409, "لا يمكن إلغاء طلب تم البت فيه")
        conn.execute("UPDATE assignments SET status = 'cancelled' WHERE id = ?", (aid,))
    return {"ok": True}


# ---------- المدير ----------

def can_decide(conn, me, r) -> bool:
    if r["status"] != "pending" or r["employee_id"] == me["id"] or me["role"] == "hr_specialist":
        return False
    if me["role"] == "hr":
        return True
    return me["role"] == "manager" and r["employee_id"] in subordinates(conn, me["id"])


@router.get("/api/admin/assignments")
def admin_list(status: Literal["pending", "all"] = Query(default="pending"), me=Depends(require_admin)):
    with db.connect() as conn:
        clause, args = scope_clause(conn, me, "a.employee_id")
        sql = ("SELECT a.*, e.name AS employee_name, e.code AS employee_code, e.department, d.name AS decided_by_name"
               " FROM assignments a JOIN employees e ON e.id = a.employee_id LEFT JOIN employees d ON d.id = a.decided_by"
               " WHERE 1=1" + clause)
        sql += " AND a.status = 'pending' ORDER BY a.start_date" if status == "pending" else " ORDER BY a.created_at DESC LIMIT 200"
        rows = [_out(r, can_decide=can_decide(conn, me, r)) for r in conn.execute(sql, args)]
        return {"requests": rows, "pending_count": sum(1 for r in rows if r["status"] == "pending" and r["can_decide"])}


class DecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = Field(default=None, max_length=300)


@router.post("/api/admin/assignments/{aid}/decide")
def decide(aid: int, body: DecisionIn, me=Depends(require_admin)):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM assignments WHERE id = ?", (aid,)).fetchone()
        ids = visible_ids(conn, me) if r is not None else None
        if r is None or (ids is not None and r["employee_id"] not in ids):
            raise HTTPException(404, "الطلب غير موجود")
        if r["employee_id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك اعتماد طلبك بنفسك")
        if r["status"] != "pending":
            raise HTTPException(409, "تم البت في هذا الطلب مسبقاً")
        if not can_decide(conn, me, r):
            raise HTTPException(403, "ليس لك صلاحية اعتماد هذا الطلب")
        note = (body.note or "").strip() or None
        conn.execute("UPDATE assignments SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? WHERE id = ?",
                     (body.decision, me["id"], db.utcnow().isoformat(), note, aid))
        ok = body.decision == "approved"
        notify.notify(conn, r["employee_id"], "assignment_" + body.decision,
                      f"{'تم اعتماد' if ok else 'تم رفض'} طلب الانتداب",
                      f"{r['destination']} — {r['start_date']} إلى {r['end_date']}" + (f" — {note}" if note else ""),
                      "/#requests", f"assign_decision:{aid}")
    return {"ok": True}


# ---------- مواقع بصمات الميدان والمنتدبين (للمدير على الخريطة) ----------

@router.get("/api/admin/field-punches")
def field_punches(day: date | None = Query(default=None, alias="date"), me=Depends(require_admin)):
    with db.connect() as conn:
        d = day or db.local_date(db.utcnow())
        clause, args = scope_clause(conn, me, "v.employee_id")
        rows = conn.execute(
            "SELECT v.id, v.employee_id, v.action, v.ts, v.lat, v.lng, v.accuracy_m, v.note, e.name, e.code, e.department"
            " FROM attendance_events v JOIN employees e ON e.id = v.employee_id"
            " WHERE v.work_date = ? AND v.lat IS NOT NULL AND v.location_id IS NULL AND v.source = 'mobile'" + clause +
            " ORDER BY v.ts DESC", (d.isoformat(), *args)).fetchall()
        return {"date": d.isoformat(), "punches": [dict(r) for r in rows]}
