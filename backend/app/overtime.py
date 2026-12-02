"""اعتماد الإضافي الشهري.

الإضافي المحسوب من البصمات لا يُصرف حتى يُعتمد من القائمة الشهرية:
المدير المباشر (يمكنه تخفيض الساعات) ثم مدير الموارد البشرية (القرار النهائي).
لا يُعتمد شهر قبل انتهائه.
"""
from __future__ import annotations

import calendar
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import db, notify
from .deps import require_admin
from .report import monthly_report, subordinates, visible_ids

router = APIRouter()


def _month(m: str) -> tuple[int, int]:
    try:
        y, mo = map(int, m.split("-"))
        date(y, mo, 1)
        return y, mo
    except Exception:
        raise HTTPException(422, "الشهر بصيغة YYYY-MM")


def _first_stage(conn, emp_id: int) -> str:
    m = notify.direct_manager(conn, emp_id)
    return "manager" if m is not None and m["role"] == "manager" else "hr"


def _can_decide(conn, me, emp_id: int, row) -> bool:
    if emp_id == me["id"] or me["role"] == "hr_specialist":
        return False
    if row is not None and row["status"] != "pending":
        return False
    stage = row["stage"] if row is not None else _first_stage(conn, emp_id)
    if me["role"] == "hr":
        return True
    return stage == "manager" and me["role"] == "manager" and emp_id in subordinates(conn, me["id"])


def approved_map(conn, month: str) -> dict:
    return {r["employee_id"]: r for r in conn.execute("SELECT * FROM overtime_approvals WHERE month = ?", (month,))}


@router.get("/api/admin/overtime")
def lst(month: str = Query(...), me=Depends(require_admin)):
    y, mo = _month(month)
    with db.connect() as conn:
        now = db.utcnow()
        rep = monthly_report(conn, y, mo, now, viewer=me)
        ap = approved_map(conn, month)
        closed = db.local_date(now) > date(y, mo, calendar.monthrange(y, mo)[1])
        rows = []
        for e in rep["employees"]:
            a = ap.get(e["id"])
            if not e["overtime_seconds"] and a is None:
                continue
            stage = a["stage"] if a is not None and a["status"] == "pending" else (_first_stage(conn, e["id"]) if a is None else None)
            rows.append({
                "employee_id": e["id"], "code": e["code"], "name": e["name"], "department": e["department"],
                "computed_seconds": e["overtime_seconds"],
                "approved_seconds": a["approved_seconds"] if a is not None else 0,
                "status": a["status"] if a is not None else "none",
                "stage": stage, "manager_note": a["manager_note"] if a is not None else None,
                "can_decide": closed and _can_decide(conn, me, e["id"], a),
                "final": me["role"] == "hr" or stage == "hr",
            })
        return {"month": month, "closed": closed, "rows": rows}


class DecisionIn(BaseModel):
    employee_id: int
    month: str
    decision: Literal["approved", "rejected"]
    approved_minutes: int | None = Field(default=None, ge=0)     # أقل من المحسوب = تخفيض
    note: str | None = Field(default=None, max_length=300)


@router.post("/api/admin/overtime/decide")
def decide(body: DecisionIn, me=Depends(require_admin)):
    y, mo = _month(body.month)
    now = db.utcnow()
    with db.connect() as conn:
        ids = visible_ids(conn, me)
        if ids is not None and body.employee_id not in ids:
            raise HTTPException(404, "الموظف غير موجود ضمن نطاقك")
        if db.local_date(now) <= date(y, mo, calendar.monthrange(y, mo)[1]):
            raise HTTPException(422, "لا يُعتمد الإضافي قبل انتهاء الشهر")
        if body.employee_id == me["id"]:
            raise HTTPException(403, "لا يمكنك اعتماد إضافيك بنفسك")
        row = conn.execute("SELECT * FROM overtime_approvals WHERE employee_id = ? AND month = ?",
                           (body.employee_id, body.month)).fetchone()
        if row is not None and row["status"] != "pending":
            raise HTTPException(409, "تم البت في إضافي هذا الشهر مسبقاً")
        if not _can_decide(conn, me, body.employee_id, row):
            raise HTTPException(403, "هذا الإضافي بانتظار اعتماد الموارد البشرية")
        rep = monthly_report(conn, y, mo, now, viewer=me)
        e = next((x for x in rep["employees"] if x["id"] == body.employee_id), None)
        computed = e["overtime_seconds"] if e else 0
        if computed <= 0:
            raise HTTPException(422, "لا يوجد إضافي محسوب لهذا الموظف في هذا الشهر")
        secs = computed if body.approved_minutes is None else min(body.approved_minutes * 60, computed)
        if body.decision == "rejected":
            secs = 0
        note = (body.note or "").strip() or None
        stage = row["stage"] if row is not None else _first_stage(conn, body.employee_id)
        label = f"الإضافي عن {body.month}"
        if body.decision == "approved" and stage == "manager" and me["role"] != "hr":
            conn.execute(
                "INSERT INTO overtime_approvals (employee_id, month, computed_seconds, approved_seconds, status, stage,"
                " manager_decided_by, manager_decided_at, manager_note) VALUES (?,?,?,?, 'pending','hr',?,?,?)"
                " ON CONFLICT(employee_id, month) DO UPDATE SET computed_seconds = excluded.computed_seconds,"
                " approved_seconds = excluded.approved_seconds, stage = 'hr', manager_decided_by = excluded.manager_decided_by,"
                " manager_decided_at = excluded.manager_decided_at, manager_note = excluded.manager_note",
                (body.employee_id, body.month, computed, secs, me["id"], now.isoformat(), note))
            notify.notify_many(conn, notify.hr_managers(conn, exclude=body.employee_id), "overtime",
                               "إضافي بانتظار اعتمادك", f"{e['name']} — {label}", "/admin", f"ot_hr:{body.employee_id}:{body.month}")
            return {"ok": True, "stage": "hr"}
        conn.execute(
            "INSERT INTO overtime_approvals (employee_id, month, computed_seconds, approved_seconds, status, stage,"
            " decided_by, decided_at, decision_note) VALUES (?,?,?,?,?,NULL,?,?,?)"
            " ON CONFLICT(employee_id, month) DO UPDATE SET computed_seconds = excluded.computed_seconds,"
            " approved_seconds = excluded.approved_seconds, status = excluded.status, stage = NULL,"
            " decided_by = excluded.decided_by, decided_at = excluded.decided_at, decision_note = excluded.decision_note",
            (body.employee_id, body.month, computed, secs, body.decision, me["id"], now.isoformat(), note))
        ok = body.decision == "approved"
        notify.notify(conn, body.employee_id, "overtime_" + body.decision,
                      f"{'تم اعتماد' if ok else 'لم يُعتمد'} {label}",
                      (f"{secs // 3600} ساعة و{secs % 3600 // 60} دقيقة" if ok else "") + (f" — {note}" if note else ""),
                      "/", f"ot_decision:{body.employee_id}:{body.month}")
    return {"ok": True, "stage": None, "approved_seconds": secs}
