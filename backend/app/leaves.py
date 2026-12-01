"""طلبات الإجازة والاستئذان.

- الموظف يقدّم الطلب من صفحته.
- المدير (ضمن نطاقه) أو الموارد البشرية يعتمد أو يرفض. لا أحد يعتمد طلبه بنفسه.
- الموارد البشرية تقدر تسجّل إجازة نيابة عن موظف (مثل إجازة مرضية) وتكون معتمدة مباشرة.
- المعتمد ينعكس على الحضور: الإجازة = لا غياب، والاستئذان = ساعات أقل وبدون تأخير.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import db
from . import notify
from .balances import LeaveCalendar, balance
from .deps import current_session, require_admin, require_hr
from .report import visible_department
from .workday import minutes_between

router = APIRouter()

LEAVE_TYPES = {
    "annual": "إجازة سنوية",
    "sick": "إجازة مرضية",
    "emergency": "إجازة اضطرارية",
    "unpaid": "إجازة بدون راتب",
    "other": "إجازة أخرى",
}
PERMISSION_LABEL = "استئذان"
STATUS_LABELS = {"pending": "بانتظار الاعتماد", "approved": "معتمد", "rejected": "مرفوض", "cancelled": "ملغي"}

MAX_LEAVE_DAYS = 60
BACKDATE_LEAVE_DAYS = 30        # إجازة مرضية بأثر رجعي مثلاً
BACKDATE_PERMISSION_DAYS = 7
HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class RequestIn(BaseModel):
    kind: Literal["leave", "permission"]
    leave_type: str = "annual"
    start_date: date
    end_date: date | None = None
    from_time: str | None = Field(default=None, pattern=HHMM)
    to_time: str | None = Field(default=None, pattern=HHMM)
    reason: str | None = Field(default=None, max_length=500)


class AdminRequestIn(RequestIn):
    employee_id: int


class DecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = Field(default=None, max_length=500)


def _out(r, cal: LeaveCalendar) -> dict:
    d = dict(r)
    d["type_label"] = PERMISSION_LABEL if r["kind"] == "permission" else LEAVE_TYPES.get(r["leave_type"], r["leave_type"])
    d["status_label"] = STATUS_LABELS[r["status"]]
    if r["kind"] == "leave":
        start, end = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        d["calendar_days"] = (end - start).days + 1
        d["days"] = cal.days(start, end)   # الأيام المحسوبة من الرصيد
    else:
        d["minutes"] = minutes_between(r["from_time"], r["to_time"])
    return d


def _validate(conn, employee_id: int, body: RequestIn, today: date, cal: LeaveCalendar) -> dict:
    """يتحقق من الطلب ويرجع القيم الجاهزة للحفظ."""
    if body.kind == "leave":
        if body.leave_type not in LEAVE_TYPES:
            raise HTTPException(422, "نوع إجازة غير معروف")
        end = body.end_date or body.start_date
        if end < body.start_date:
            raise HTTPException(422, "تاريخ النهاية قبل تاريخ البداية")
        if (end - body.start_date).days + 1 > MAX_LEAVE_DAYS:
            raise HTTPException(422, f"الحد الأقصى للطلب الواحد {MAX_LEAVE_DAYS} يوم")
        if body.start_date < today - timedelta(days=BACKDATE_LEAVE_DAYS):
            raise HTTPException(422, f"لا يمكن طلب إجازة بأثر رجعي أكثر من {BACKDATE_LEAVE_DAYS} يوم")
        clash = conn.execute(
            "SELECT 1 FROM leave_requests WHERE employee_id = ? AND kind = 'leave'"
            " AND status IN ('pending','approved') AND start_date <= ? AND end_date >= ?",
            (employee_id, end.isoformat(), body.start_date.isoformat())).fetchone()
        if clash:
            raise HTTPException(409, "لديك طلب إجازة آخر يتداخل مع هذه الفترة")
        by_year = cal.days_by_year(body.start_date, end)
        if not by_year:
            raise HTTPException(422, "الفترة كلها أيام عطلة — لا حاجة إلى إجازة")
        if body.leave_type == "annual":
            emp = conn.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
            for year, n in by_year.items():
                b = balance(conn, emp, year, cal)
                if n > b["available"]:
                    held = f" (منها {b['pending']:g} محجوزة لطلبات معلقة)" if b["pending"] else ""
                    raise HTTPException(409, f"رصيدك المتاح في {year} هو {max(0, b['available']):g} يوم{held}، "
                                             f"والطلب {n} يوم")
        return {"kind": "leave", "leave_type": body.leave_type, "start_date": body.start_date.isoformat(),
                "end_date": end.isoformat(), "from_time": None, "to_time": None}

    # استئذان
    if not body.from_time or not body.to_time:
        raise HTTPException(422, "حدد وقت بداية ونهاية الاستئذان")
    mins = minutes_between(body.from_time, body.to_time)
    if mins < 15:
        raise HTTPException(422, "يجب أن يكون وقت النهاية بعد البداية بربع ساعة على الأقل")
    if mins > 8 * 60:
        raise HTTPException(422, "الاستئذان أكثر من 8 ساعات — قدّم طلب إجازة بدلاً منه")
    if body.start_date < today - timedelta(days=BACKDATE_PERMISSION_DAYS):
        raise HTTPException(422, f"لا يمكن طلب استئذان بأثر رجعي أكثر من {BACKDATE_PERMISSION_DAYS} أيام")
    d = body.start_date.isoformat()
    for r in conn.execute(
        "SELECT * FROM leave_requests WHERE employee_id = ? AND status IN ('pending','approved')"
        " AND start_date <= ? AND end_date >= ?", (employee_id, d, d)):
        if r["kind"] == "leave":
            raise HTTPException(409, "لديك إجازة في هذا اليوم")
        if r["from_time"] < body.to_time and body.from_time < r["to_time"]:
            raise HTTPException(409, "لديك استئذان آخر يتداخل مع هذا الوقت")
    return {"kind": "permission", "leave_type": "permission", "start_date": d, "end_date": d,
            "from_time": body.from_time, "to_time": body.to_time}


def _insert(conn, employee_id: int, values: dict, reason: str | None, *, approved_by: int | None = None) -> int:
    now = db.utcnow().isoformat()
    return conn.execute(
        "INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, from_time, to_time,"
        " reason, status, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (employee_id, values["kind"], values["leave_type"], values["start_date"], values["end_date"],
         values["from_time"], values["to_time"], (reason or "").strip() or None,
         "approved" if approved_by else "pending", approved_by, now if approved_by else None, now),
    ).lastrowid


def _describe(r) -> str:
    """وصف مختصر للطلب في الإشعار."""
    if r["kind"] == "permission":
        return f"استئذان {r['start_date']} من {r['from_time']} إلى {r['to_time']}"
    label = LEAVE_TYPES.get(r["leave_type"], "إجازة")
    if r["start_date"] == r["end_date"]:
        return f"{label} يوم {r['start_date']}"
    return f"{label} من {r['start_date']} إلى {r['end_date']}"


def _notify_requests_enabled(conn) -> bool:
    return db.get_rules(conn)["notify"]["requests"]


def _no_kiosk(emp):
    if emp["session_device_id"] is not None:
        raise HTTPException(403, "تُقدَّم الطلبات من صفحة الموظف وليس من جهاز المصنع")


# ---------- الموظف ----------

@router.get("/api/leaves")
def my_requests(emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        rows = conn.execute(
            "SELECT * FROM leave_requests WHERE employee_id = ? ORDER BY created_at DESC LIMIT 50",
            (emp["id"],)).fetchall()
        year = db.local_date(db.utcnow()).year
        used: dict[str, int] = {}
        for r in conn.execute(
                "SELECT * FROM leave_requests WHERE employee_id = ? AND kind = 'leave' AND status = 'approved'"
                " AND leave_type != 'annual' AND start_date <= ? AND end_date >= ?",
                (emp["id"], f"{year}-12-31", f"{year}-01-01")):
            n = cal.days_by_year(date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])).get(year, 0)
            used[r["leave_type"]] = used.get(r["leave_type"], 0) + n
        bal = balance(conn, emp, year, cal)
        return {"leave_types": LEAVE_TYPES, "requests": [_out(r, cal) for r in rows],
                "annual_balance": bal, "used_this_year": used, "year": year,
                "count_mode": cal.rules["leave_count_mode"]}


@router.get("/api/leaves/preview")
def preview(start: date, end: date | None = None, leave_type: str = "annual", emp=Depends(current_session)):
    """كم يوم بينحسب من الرصيد — يظهر للموظف قبل الإرسال."""
    end = end or start
    if end < start or (end - start).days > 366:
        raise HTTPException(422, "فترة غير صحيحة")
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        by_year = cal.days_by_year(start, end)
        out = {"calendar_days": (end - start).days + 1, "days": sum(by_year.values()),
               "count_mode": cal.rules["leave_count_mode"]}
        if leave_type == "annual" and by_year:
            years = []
            for year, n in sorted(by_year.items()):
                b = balance(conn, emp, year, cal)
                years.append({"year": year, "days": n, "available": b["available"], "after": b["available"] - n})
            out["years"] = years
            out["ok"] = all(y["after"] >= 0 for y in years)
        return out


@router.post("/api/leaves")
def create_request(body: RequestIn, emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        values = _validate(conn, emp["id"], body, db.local_date(db.utcnow()), cal)
        rid = _insert(conn, emp["id"], values, body.reason)
        row = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (rid,)).fetchone()
        if _notify_requests_enabled(conn):
            notify.notify_many(conn, notify.approvers_for(conn, emp["id"]), "request_new",
                               f"طلب جديد من {emp['name']}", _describe(row) + (f" — {row['reason']}" if row["reason"] else ""),
                               "/admin#requests", f"request_new:{rid}")
        return _out(row, cal)


@router.post("/api/leaves/{request_id}/cancel")
def cancel_request(request_id: int, emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ? AND employee_id = ?",
                         (request_id, emp["id"])).fetchone()
        if r is None:
            raise HTTPException(404, "الطلب غير موجود")
        today = db.local_date(db.utcnow()).isoformat()
        if r["status"] == "pending" or (r["status"] == "approved" and r["start_date"] > today):
            conn.execute("UPDATE leave_requests SET status = 'cancelled' WHERE id = ?", (request_id,))
            return {"ok": True}
        raise HTTPException(400, "لا يمكن إلغاء هذا الطلب — تواصل مع الموارد البشرية")


# ---------- المدير والموارد البشرية ----------

@router.get("/api/admin/leaves")
def admin_requests(status: Literal["pending", "all"] = Query(default="pending"), me=Depends(require_admin)):
    dept = visible_department(me)
    sql = ("SELECT r.*, e.name AS employee_name, e.code AS employee_code, e.department,"
           " d.name AS decided_by_name FROM leave_requests r JOIN employees e ON e.id = r.employee_id"
           " LEFT JOIN employees d ON d.id = r.decided_by WHERE 1=1")
    args: list = []
    if dept is not None:
        sql += " AND COALESCE(e.department, '') = ?"
        args.append(dept)
    if status == "pending":
        sql += " AND r.status = 'pending' ORDER BY r.start_date"
    else:
        sql += " ORDER BY r.created_at DESC LIMIT 200"
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        rows = []
        for r in conn.execute(sql, args).fetchall():
            row = _out(r, cal) | {"is_mine": r["employee_id"] == me["id"],
                                  "can_decide": me["role"] != "hr_specialist" and r["employee_id"] != me["id"]}
            if r["status"] == "pending" and r["kind"] == "leave" and r["leave_type"] == "annual":
                emp = conn.execute("SELECT * FROM employees WHERE id = ?", (r["employee_id"],)).fetchone()
                b = balance(conn, emp, int(r["start_date"][:4]), cal, exclude_request_id=r["id"])
                row["balance_before"] = b["available"]     # المتاح قبل هذا الطلب
            rows.append(row)
        pending_sql = ("SELECT COUNT(*) FROM leave_requests r JOIN employees e ON e.id = r.employee_id"
                       " WHERE r.status = 'pending' AND r.employee_id != ?"
                       + (" AND COALESCE(e.department, '') = ?" if dept is not None else ""))
        pending = conn.execute(pending_sql, [me["id"]] + ([dept] if dept is not None else [])).fetchone()[0]
    return {"requests": rows, "pending_count": pending, "leave_types": LEAVE_TYPES}


@router.post("/api/admin/leaves/{request_id}/decision")
def decide(request_id: int, body: DecisionIn, me=Depends(require_admin)):
    with db.connect() as conn:
        r = conn.execute("SELECT r.*, e.department FROM leave_requests r JOIN employees e ON e.id = r.employee_id"
                         " WHERE r.id = ?", (request_id,)).fetchone()
        dept = visible_department(me)
        if r is None or (dept is not None and (r["department"] or "") != dept):
            raise HTTPException(404, "الطلب غير موجود")
        if r["employee_id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك اعتماد طلبك بنفسك")
        if me["role"] == "hr_specialist":
            raise HTTPException(403, "الاعتماد لمدير الموارد البشرية")
        if r["status"] != "pending":
            raise HTTPException(409, "تم البت في هذا الطلب مسبقاً")
        note = (body.note or "").strip() or None
        conn.execute("UPDATE leave_requests SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?"
                     " WHERE id = ?", (body.decision, me["id"], db.utcnow().isoformat(), note, request_id))
        if _notify_requests_enabled(conn):
            ok = body.decision == "approved"
            notify.notify(conn, r["employee_id"], "request_" + body.decision,
                          f"{'تم اعتماد' if ok else 'تم رفض'} طلبك", _describe(r) + (f" — {note}" if note else ""),
                          "/#requests", f"request_decision:{request_id}")
    return {"ok": True}


@router.post("/api/admin/leaves")
def admin_create(body: AdminRequestIn, me=Depends(require_hr)):
    """الموارد البشرية تسجّل طلباً نيابة عن موظف.
    مدير الموارد البشرية: معتمد مباشرة. الأخصائي: يروح للمدير بانتظار الاعتماد."""
    approver = me["role"] == "hr"
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM employees WHERE id = ?", (body.employee_id,)).fetchone():
            raise HTTPException(404, "الموظف غير موجود")
        if body.employee_id == me["id"] and not approver:
            raise HTTPException(403, "قدّم طلبك من صفحتك ليعتمده المدير")
        cal = LeaveCalendar(conn)
        values = _validate(conn, body.employee_id, body, db.local_date(db.utcnow()), cal)
        rid = _insert(conn, body.employee_id, values, body.reason, approved_by=me["id"] if approver else None)
        row = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (rid,)).fetchone()
        if _notify_requests_enabled(conn):
            if approver:
                notify.notify(conn, body.employee_id, "request_approved", "سجّلت لك الموارد البشرية طلباً معتمداً",
                              _describe(row), "/#requests", f"request_admin:{rid}")
            else:
                emp = conn.execute("SELECT name FROM employees WHERE id = ?", (body.employee_id,)).fetchone()
                notify.notify_many(conn, notify.approvers_for(conn, body.employee_id), "request_new",
                                   f"طلب جديد بانتظار اعتمادك: {emp['name']}",
                                   f"{_describe(row)} — سجّله {me['name']}", "/admin#requests", f"request_new:{rid}")
        return _out(row, cal)


@router.post("/api/admin/leaves/{request_id}/revoke")
def admin_revoke(request_id: int, me=Depends(require_hr)):
    """الموارد البشرية تلغي طلباً معتمداً (مثلاً الموظف رجع من إجازته مبكراً)."""
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
        if r is None or r["status"] not in ("approved", "pending"):
            raise HTTPException(404, "لا يوجد طلب قائم بهذا الرقم")
        conn.execute("UPDATE leave_requests SET status = 'cancelled', decided_by = ?, decided_at = ?,"
                     " decision_note = COALESCE(decision_note, 'ألغته الموارد البشرية') WHERE id = ?",
                     (me["id"], db.utcnow().isoformat(), request_id))
        if _notify_requests_enabled(conn):
            notify.notify(conn, r["employee_id"], "request_cancelled", "ألغت الموارد البشرية طلبك",
                          _describe(r), "/#requests", f"request_revoke:{request_id}")
    return {"ok": True}
