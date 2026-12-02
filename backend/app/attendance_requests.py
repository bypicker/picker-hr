"""طلبات الحضور: نسيان بصمة دخول/خروج، تصحيح وقت، عمل خارج الموقع.

الاعتماد: المدير المباشر ثم مدير الموارد البشرية (أو الموارد البشرية مباشرة إن لم يكن للموظف مدير).
بدون حد شهري (يُعرض العدد فقط). عند الاعتماد النهائي تُسجَّل الحركات في سجل الحضور بمصدر "request".
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import db, notify
from .deps import current_session, require_admin
from .report import scope_clause, subordinates, visible_ids
from .workday import at

router = APIRouter()

KINDS = {"forgot_in": "نسيان بصمة الحضور", "forgot_out": "نسيان بصمة الانصراف",
         "correct": "تصحيح وقت البصمة", "offsite": "عمل خارج الموقع"}
STATUS = {"pending": "بانتظار الاعتماد", "approved": "معتمد", "rejected": "مرفوض", "cancelled": "ملغى"}
MAX_PAST_DAYS = 14


class RequestIn(BaseModel):
    kind: Literal["forgot_in", "forgot_out", "correct", "offsite"]
    work_date: date
    time_from: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    time_to: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    action: Literal["check_in", "check_out"] | None = None
    reason: str = Field(min_length=3, max_length=300)


class DecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = Field(default=None, max_length=300)


def _first_stage(conn, emp_id: int) -> str:
    m = notify.direct_manager(conn, emp_id)
    return "manager" if m is not None and m["role"] == "manager" else "hr"


def _utc(d: date, hhmm: str, plus_days: int = 0) -> datetime:
    return (at(d, hhmm) + timedelta(days=plus_days)).astimezone(timezone.utc)


def _events(conn, emp_id: int, d: date) -> list:
    return conn.execute("SELECT * FROM attendance_events WHERE employee_id = ? AND work_date = ? ORDER BY ts, id",
                        (emp_id, d.isoformat())).fetchall()


def _plan(conn, emp_id: int, kind: str, d: date, t1: str, t2: str | None, action: str | None):
    """يتحقق من الطلب ويرجع قائمة تعديلات: ("insert", action, ts) أو ("update", event_id, ts). يرفع ValueError برسالة."""
    evs = _events(conn, emp_id, d)
    if kind == "offsite":
        if not t2:
            raise ValueError("حدّد وقت البداية ووقت النهاية للعمل خارج الموقع")
        if evs:
            raise ValueError("لديك بصمات مسجّلة في هذا اليوم. استخدم تصحيح الوقت أو نسيان البصمة.")
        a = _utc(d, t1)
        b = _utc(d, t2, 1 if t2 <= t1 else 0)
        return [("insert", "check_in", a), ("insert", "check_out", b)]
    if kind == "forgot_in" or (kind == "correct" and action == "check_in" and not any(e["action"] == "check_in" for e in evs)):
        ts = _utc(d, t1)
        if evs and ts >= datetime.fromisoformat(evs[0]["ts"]):
            raise ValueError("وقت الحضور يجب أن يكون قبل أول بصمة مسجّلة في اليوم")
        return [("insert", "check_in", ts)]
    if kind == "forgot_out" or (kind == "correct" and action == "check_out" and not any(e["action"] == "check_out" for e in evs)):
        if not evs or evs[0]["action"] != "check_in":
            raise ValueError("لا توجد بصمة حضور في هذا اليوم لإضافة الانصراف إليها")
        if evs[-1]["action"] in ("check_out",):
            raise ValueError("يوجد انصراف مسجّل مسبقاً في هذا اليوم")
        if evs[-1]["action"] == "break_start":
            raise ValueError("الموظف في استراحة غير منتهية؛ يُصحَّح الخروج أولاً")
        last = datetime.fromisoformat(evs[-1]["ts"])
        ts = _utc(d, t1)
        if ts <= last:
            ts = _utc(d, t1, 1)
        if ts <= last:
            raise ValueError("وقت الانصراف يجب أن يكون بعد آخر بصمة في اليوم")
        return [("insert", "check_out", ts)]
    # تصحيح بصمة موجودة
    if action not in ("check_in", "check_out"):
        raise ValueError("حدّد أي بصمة تريد تصحيحها: حضور أو انصراف")
    target = [e for e in evs if e["action"] == action]
    target = target[0] if action == "check_in" else target[-1]
    ts = _utc(d, t1)
    if action == "check_out" and ts <= datetime.fromisoformat(evs[0]["ts"]):
        ts = _utc(d, t1, 1)
    idx = evs.index(target)
    before = datetime.fromisoformat(evs[idx - 1]["ts"]) if idx > 0 else None
    after = datetime.fromisoformat(evs[idx + 1]["ts"]) if idx + 1 < len(evs) else None
    if (before and ts <= before) or (after and ts >= after):
        raise ValueError("الوقت الجديد يتعارض مع ترتيب البصمات الأخرى في اليوم")
    return [("update", target["id"], ts)]


def _apply(conn, r, approver_id: int) -> None:
    d = date.fromisoformat(r["work_date"])
    for op, a, ts in _plan(conn, r["employee_id"], r["kind"], d, r["time_from"], r["time_to"], r["action"]):
        if op == "insert":
            conn.execute(
                "INSERT INTO attendance_events (employee_id, action, ts, work_date, source, recorded_by, note)"
                " VALUES (?,?,?,?,?,?,?)",
                (r["employee_id"], a, ts.isoformat(), r["work_date"], "request", approver_id,
                 f"{KINDS[r['kind']]}: {r['reason']}"))
        else:
            conn.execute("UPDATE attendance_events SET ts = ?, source = 'request', recorded_by = ?, note = ? WHERE id = ?",
                         (ts.isoformat(), approver_id, f"{KINDS[r['kind']]}: {r['reason']}", a))


def _out(r, **extra) -> dict:
    d = dict(r)
    d.update(kind_label=KINDS[r["kind"]], status_label=STATUS[r["status"]] if r["status"] != "pending" or True else "", **extra)
    if r["status"] == "pending":
        d["status_label"] = "بانتظار المدير المباشر" if r["stage"] == "manager" else "بانتظار الموارد البشرية"
    return d


def can_decide(conn, me, r) -> bool:
    if r["status"] != "pending" or r["employee_id"] == me["id"] or me["role"] == "hr_specialist":
        return False
    if me["role"] == "hr":
        return True
    return r["stage"] == "manager" and me["role"] == "manager" and r["employee_id"] in subordinates(conn, me["id"])


def month_count(conn, emp_id: int, d: date) -> int:
    start = d.replace(day=1).isoformat()
    return conn.execute("SELECT COUNT(*) FROM attendance_requests WHERE employee_id = ? AND work_date >= ?"
                        " AND work_date < ? AND status != 'cancelled'",
                        (emp_id, start, (d.replace(day=28) + timedelta(days=4)).replace(day=1).isoformat())).fetchone()[0]


@router.post("/api/my/attendance-requests")
def create(body: RequestIn, emp=Depends(current_session)):
    with db.connect() as conn:
        today = db.local_date(db.utcnow())
        if body.work_date > today:
            raise HTTPException(422, "لا يمكن تقديم طلب ليوم لم يأتِ بعد")
        if body.work_date < today - timedelta(days=MAX_PAST_DAYS):
            raise HTTPException(422, f"الطلب يُقدَّم خلال {MAX_PAST_DAYS} يوماً من اليوم المعني")
        if body.kind == "correct" and body.action is None:
            raise HTTPException(422, "حدّد أي بصمة تريد تصحيحها: حضور أو انصراف")
        try:
            _plan(conn, emp["id"], body.kind, body.work_date, body.time_from, body.time_to, body.action)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if conn.execute("SELECT 1 FROM attendance_requests WHERE employee_id = ? AND work_date = ? AND kind = ?"
                        " AND status = 'pending'", (emp["id"], body.work_date.isoformat(), body.kind)).fetchone():
            raise HTTPException(409, "لديك طلب مماثل معلّق لنفس اليوم")
        stage = _first_stage(conn, emp["id"])
        rid = conn.execute(
            "INSERT INTO attendance_requests (employee_id, kind, work_date, action, time_from, time_to, reason, stage, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (emp["id"], body.kind, body.work_date.isoformat(), body.action, body.time_from, body.time_to,
             body.reason.strip(), stage, db.utcnow().isoformat())).lastrowid
        first = [m["id"] for m in [notify.direct_manager(conn, emp["id"])] if m] if stage == "manager" else notify.hr_managers(conn, exclude=emp["id"])
        notify.notify_many(conn, first, "attendance_request", f"طلب حضور من {emp['name']}",
                           f"{KINDS[body.kind]} — {body.work_date.isoformat()} {body.time_from}", "/admin", f"attreq:{rid}")
    return {"ok": True, "id": rid}


@router.get("/api/my/attendance-requests")
def mine(emp=Depends(current_session)):
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM attendance_requests WHERE employee_id = ? ORDER BY created_at DESC LIMIT 50",
                            (emp["id"],)).fetchall()
        return {"requests": [_out(r) for r in rows], "month_count": month_count(conn, emp["id"], db.local_date(db.utcnow())),
                "kinds": KINDS}


@router.post("/api/my/attendance-requests/{rid}/cancel")
def cancel(rid: int, emp=Depends(current_session)):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM attendance_requests WHERE id = ? AND employee_id = ?", (rid, emp["id"])).fetchone()
        if r is None:
            raise HTTPException(404, "الطلب غير موجود")
        if r["status"] != "pending":
            raise HTTPException(409, "لا يمكن إلغاء طلب تم البت فيه")
        conn.execute("UPDATE attendance_requests SET status = 'cancelled', stage = NULL WHERE id = ?", (rid,))
    return {"ok": True}


@router.get("/api/admin/attendance-requests")
def admin_list(status: Literal["pending", "all"] = Query(default="pending"), me=Depends(require_admin)):
    with db.connect() as conn:
        clause, args = scope_clause(conn, me, "r.employee_id")
        sql = ("SELECT r.*, e.name AS employee_name, e.code AS employee_code, e.department,"
               " md.name AS manager_decided_by_name, d.name AS decided_by_name"
               " FROM attendance_requests r JOIN employees e ON e.id = r.employee_id"
               " LEFT JOIN employees md ON md.id = r.manager_decided_by LEFT JOIN employees d ON d.id = r.decided_by"
               " WHERE 1=1" + clause)
        sql += " AND r.status = 'pending' ORDER BY r.created_at" if status == "pending" else " ORDER BY r.created_at DESC LIMIT 200"
        rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            out.append(_out(r, can_decide=can_decide(conn, me, r), final=me["role"] == "hr" or r["stage"] == "hr",
                            month_count=month_count(conn, r["employee_id"], date.fromisoformat(r["work_date"]))))
        return {"requests": out, "pending_count": sum(1 for r in out if r["status"] == "pending" and r["can_decide"])}


@router.post("/api/admin/attendance-requests/{rid}/decide")
def decide(rid: int, body: DecisionIn, me=Depends(require_admin)):
    now = db.utcnow().isoformat()
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM attendance_requests WHERE id = ?", (rid,)).fetchone()
        ids = visible_ids(conn, me) if r is not None else None
        if r is None or (ids is not None and r["employee_id"] not in ids):
            raise HTTPException(404, "الطلب غير موجود")
        if r["employee_id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك اعتماد طلبك بنفسك")
        if me["role"] == "hr_specialist":
            raise HTTPException(403, "الاعتماد لمدير الموارد البشرية")
        if r["status"] != "pending":
            raise HTTPException(409, "تم البت في هذا الطلب مسبقاً")
        if not can_decide(conn, me, r):
            raise HTTPException(403, "هذا الطلب بانتظار اعتماد الموارد البشرية")
        note = (body.note or "").strip() or None
        label = f"{KINDS[r['kind']]} — {r['work_date']}"
        if body.decision == "approved" and r["stage"] == "manager" and me["role"] != "hr":
            conn.execute("UPDATE attendance_requests SET stage = 'hr', manager_decided_by = ?, manager_decided_at = ?,"
                         " manager_note = ? WHERE id = ?", (me["id"], now, note, rid))
            notify.notify(conn, r["employee_id"], "request_progress", "وافق مديرك على طلب الحضور",
                          f"{label} — بانتظار الموارد البشرية", "/#requests", f"attreq_progress:{rid}")
            notify.notify_many(conn, notify.hr_managers(conn, exclude=r["employee_id"]), "attendance_request",
                               "طلب حضور بانتظار اعتمادك", label, "/admin", f"attreq_hr:{rid}")
            return {"ok": True, "stage": "hr"}
        if body.decision == "approved":
            try:
                conn.execute("BEGIN IMMEDIATE")
                _apply(conn, r, me["id"])
                conn.execute("COMMIT")
            except ValueError as e:
                conn.execute("ROLLBACK")
                raise HTTPException(409, f"تعذّر التطبيق لأن البصمات تغيّرت: {e}")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        conn.execute("UPDATE attendance_requests SET status = ?, stage = NULL, decided_by = ?, decided_at = ?,"
                     " decision_note = ? WHERE id = ?", (body.decision, me["id"], now, note, rid))
        ok = body.decision == "approved"
        notify.notify(conn, r["employee_id"], "request_" + body.decision,
                      f"{'تم اعتماد' if ok else 'تم رفض'} طلب الحضور", label + (f" — {note}" if note else ""),
                      "/#requests", f"attreq_decision:{rid}")
    return {"ok": True, "stage": None}
