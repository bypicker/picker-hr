"""طلبات الإجازة والاستئذان.

- أنواع الإجازات تُضبط من الإعدادات (leave_types): الخصم من الراتب، الرصيد، الإشعار المسبق، الاعتماد،
  المرفق، وهل هي امتياز لموظفين محددين.
- الاعتماد على مرحلتين: المدير المباشر ثم مدير الموارد البشرية. لو ما للموظف مدير مباشر بصلاحية مدير،
  يروح الطلب للموارد البشرية مباشرة. مدير الموارد البشرية يقدر يعتمد اعتماداً نهائياً في أي مرحلة.
- الأنواع اللي ما تحتاج اعتماد (مثل الاضطرارية) تُعتمد تلقائياً ويُبلَّغ المدير والموارد البشرية.
- الأخصائي يسجّل نيابة عن الموظفين، والطلب يروح لمدير الموارد البشرية.
- المعتمد ينعكس على الحضور: الإجازة = لا غياب، والاستئذان = ساعات أقل وبدون تأخير.
"""
from __future__ import annotations

import re
import secrets
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, db
from . import notify
from .balances import LeaveCalendar, balance
from .deps import current_session, require_admin, require_hr
from .report import scope_clause, subordinates, visible_ids
from .workday import minutes_between

router = APIRouter()

PERMISSION_LABEL = "استئذان"
STATUS_LABELS = {"pending": "بانتظار الاعتماد", "approved": "معتمد", "rejected": "مرفوض", "cancelled": "ملغى"}
STAGE_LABELS = {"manager": "بانتظار المدير المباشر", "hr": "بانتظار الموارد البشرية"}

MAX_LEAVE_DAYS = 60
BACKDATE_LEAVE_DAYS = 30        # إجازة مرضية بأثر رجعي مثلاً
BACKDATE_PERMISSION_DAYS = 7
HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"

ATTACH_MAX = 5 * 1024 * 1024
ATTACH_TYPES = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                "image/heic": "heic"}


# ---------- أنواع الإجازات ----------

def leave_types(conn, active_only: bool = True) -> dict[str, dict]:
    sql = "SELECT * FROM leave_types" + (" WHERE active = 1" if active_only else "") + " ORDER BY sort, code"
    return {r["code"]: {**dict(r), "uses_annual": bool(r["uses_annual"]), "needs_approval": bool(r["needs_approval"]),
                        "needs_attachment": bool(r["needs_attachment"]), "for_selected": bool(r["for_selected"]),
                        "active": bool(r["active"])} for r in conn.execute(sql)}


def type_labels(conn) -> dict[str, str]:
    return db.leave_type_labels(conn)


def privileges(conn, employee_id: int) -> set[str]:
    return {r[0] for r in conn.execute("SELECT type_code FROM employee_leave_types WHERE employee_id = ?",
                                       (employee_id,))}


def eligible_types(conn, emp) -> dict[str, dict]:
    """الأنواع المتاحة للموظف: الفعّالة، والامتيازات فقط لمن أُعطيت له."""
    mine = privileges(conn, emp["id"])
    return {c: t for c, t in leave_types(conn).items() if not t["for_selected"] or c in mine}


def used_days(conn, employee_id: int, code: str, year: int, cal: LeaveCalendar,
              exclude_request_id: int | None = None) -> tuple[float, float]:
    """(المعتمد، المعلّق) من نوع إجازة في سنة."""
    used = pending = 0
    for r in conn.execute(
            "SELECT * FROM leave_requests WHERE employee_id = ? AND kind = 'leave' AND leave_type = ?"
            " AND status IN ('approved','pending') AND start_date <= ? AND end_date >= ?",
            (employee_id, code, f"{year}-12-31", f"{year}-01-01")):
        if r["id"] == exclude_request_id:
            continue
        n = cal.days_by_year(date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])).get(year, 0)
        if r["status"] == "approved":
            used += n
        else:
            pending += n
    return used, pending


def type_balance(conn, emp, t: dict, year: int, cal: LeaveCalendar, exclude_request_id: int | None = None) -> dict | None:
    """رصيد نوع: السنوية من رصيدها، والأنواع ذات الحد السنوي من حدها. بلا حد = None."""
    if t["uses_annual"]:
        return balance(conn, emp, year, cal, exclude_request_id=exclude_request_id)
    if t["yearly_limit"] is None:
        return None
    used, pending = used_days(conn, emp["id"], t["code"], year, cal, exclude_request_id)
    total = float(t["yearly_limit"])
    return {"year": year, "total": total, "used": used, "pending": pending,
            "remaining": total - used, "available": total - used - pending}


# ---------- الطلب ----------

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


def _attachments(conn, request_id: int) -> list[dict]:
    return [{"id": a["id"], "filename": a["filename"], "size": a["size"], "content_type": a["content_type"]}
            for a in conn.execute("SELECT * FROM attachments WHERE request_id = ? ORDER BY id", (request_id,))]


def _out(conn, r, cal: LeaveCalendar, labels: dict | None = None) -> dict:
    labels = labels or type_labels(conn)
    d = dict(r)
    d["type_label"] = PERMISSION_LABEL if r["kind"] == "permission" else labels.get(r["leave_type"], r["leave_type"])
    d["status_label"] = STAGE_LABELS.get(r["stage"], STATUS_LABELS["pending"]) if r["status"] == "pending" \
        else STATUS_LABELS[r["status"]]
    if r["kind"] == "leave":
        start, end = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        d["calendar_days"] = (end - start).days + 1
        d["days"] = cal.days(start, end)   # الأيام المحسوبة من الرصيد
    else:
        d["minutes"] = minutes_between(r["from_time"], r["to_time"])
    d["attachments"] = _attachments(conn, r["id"])
    return d


def _validate(conn, emp, body: RequestIn, today: date, cal: LeaveCalendar, *, on_behalf: bool = False) -> dict:
    """يتحقق من الطلب ويرجع القيم الجاهزة للحفظ."""
    employee_id = emp["id"]
    if body.kind == "leave":
        types = eligible_types(conn, emp)
        t = types.get(body.leave_type)
        if t is None:
            raise HTTPException(422, "نوع الإجازة غير متاح لهذا الموظف")
        end = body.end_date or body.start_date
        if end < body.start_date:
            raise HTTPException(422, "تاريخ النهاية قبل تاريخ البداية")
        if (end - body.start_date).days + 1 > MAX_LEAVE_DAYS:
            raise HTTPException(422, f"الحد الأقصى للطلب الواحد {MAX_LEAVE_DAYS} يوماً")
        if body.start_date < today - timedelta(days=BACKDATE_LEAVE_DAYS):
            raise HTTPException(422, f"لا يمكن طلب إجازة بأثر رجعي يتجاوز {BACKDATE_LEAVE_DAYS} يوماً")
        if not on_behalf and t["notice_days"] and body.start_date < today + timedelta(days=t["notice_days"]):
            raise HTTPException(422, f"تُقدَّم {t['name']} قبل {t['notice_days']} أيام على الأقل من بدايتها")
        clash = conn.execute(
            "SELECT 1 FROM leave_requests WHERE employee_id = ? AND kind = 'leave'"
            " AND status IN ('pending','approved') AND start_date <= ? AND end_date >= ?",
            (employee_id, end.isoformat(), body.start_date.isoformat())).fetchone()
        if clash:
            raise HTTPException(409, "يوجد طلب إجازة آخر يتداخل مع هذه الفترة")
        by_year = cal.days_by_year(body.start_date, end)
        if not by_year:
            raise HTTPException(422, "الفترة كلها أيام عطلة، فلا حاجة إلى إجازة")
        for year, n in by_year.items():
            b = type_balance(conn, emp, t, year, cal)
            if b is not None and n > b["available"]:
                held = f" (منها {b['pending']:g} محجوزة لطلبات معلّقة)" if b["pending"] else ""
                raise HTTPException(409, f"الرصيد المتاح من {t['name']} في {year} هو {max(0, b['available']):g} يوم{held}، "
                                         f"والطلب {n} يوم")
        return {"kind": "leave", "leave_type": body.leave_type, "start_date": body.start_date.isoformat(),
                "end_date": end.isoformat(), "from_time": None, "to_time": None, "type": t}

    # استئذان
    if not body.from_time or not body.to_time:
        raise HTTPException(422, "حدّد وقت بداية الاستئذان ونهايته")
    mins = minutes_between(body.from_time, body.to_time)
    if mins < 15:
        raise HTTPException(422, "يجب أن يكون وقت النهاية بعد البداية بربع ساعة على الأقل")
    if mins > 8 * 60:
        raise HTTPException(422, "الاستئذان أكثر من 8 ساعات — قدّم طلب إجازة بدلاً منه")
    if body.start_date < today - timedelta(days=BACKDATE_PERMISSION_DAYS):
        raise HTTPException(422, f"لا يمكن طلب استئذان بأثر رجعي يتجاوز {BACKDATE_PERMISSION_DAYS} أيام")
    d = body.start_date.isoformat()
    for r in conn.execute(
        "SELECT * FROM leave_requests WHERE employee_id = ? AND status IN ('pending','approved')"
        " AND start_date <= ? AND end_date >= ?", (employee_id, d, d)):
        if r["kind"] == "leave":
            raise HTTPException(409, "لديك إجازة في هذا اليوم")
        if r["from_time"] < body.to_time and body.from_time < r["to_time"]:
            raise HTTPException(409, "لديك استئذان آخر يتداخل مع هذا الوقت")
    return {"kind": "permission", "leave_type": "permission", "start_date": d, "end_date": d,
            "from_time": body.from_time, "to_time": body.to_time, "type": None}


def first_stage(conn, employee_id: int) -> str:
    """أول مرحلة اعتماد: المدير المباشر لو صلاحيته "مدير"، وإلا الموارد البشرية."""
    m = notify.direct_manager(conn, employee_id)
    return "manager" if m is not None and m["role"] == "manager" else "hr"


def _insert(conn, employee_id: int, values: dict, reason: str | None, *, approved_by: int | None = None,
            auto_approve: bool = False, stage: str | None = None) -> int:
    now = db.utcnow().isoformat()
    approved = approved_by is not None or auto_approve
    return conn.execute(
        "INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, from_time, to_time,"
        " reason, status, stage, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (employee_id, values["kind"], values["leave_type"], values["start_date"], values["end_date"],
         values["from_time"], values["to_time"], (reason or "").strip() or None,
         "approved" if approved else "pending", None if approved else stage, approved_by,
         now if approved else None, now),
    ).lastrowid


def _describe(conn, r) -> str:
    """وصف مختصر للطلب في الإشعار."""
    if r["kind"] == "permission":
        return f"استئذان {r['start_date']} من {r['from_time']} إلى {r['to_time']}"
    label = type_labels(conn).get(r["leave_type"], "إجازة")
    if r["start_date"] == r["end_date"]:
        return f"{label} يوم {r['start_date']}"
    return f"{label} من {r['start_date']} إلى {r['end_date']}"


def _notify_requests_enabled(conn) -> bool:
    return db.get_rules(conn)["notify"]["requests"]


def _no_kiosk(emp):
    if emp["session_device_id"] is not None:
        raise HTTPException(403, "تُقدَّم الطلبات من صفحة الموظف وليس من جهاز المصنع")


def _stage_recipients(conn, employee_id: int, stage: str) -> list[int]:
    if stage == "manager":
        m = notify.direct_manager(conn, employee_id)
        return [m["id"]] if m else []
    return notify.hr_managers(conn, exclude=employee_id)


def _announce(conn, r, emp_name: str, *, title_prefix: str = "طلب جديد من") -> None:
    """إشعار من عليه الدور، أو إبلاغ المدير والموارد البشرية لو الطلب اعتُمد تلقائياً."""
    if not _notify_requests_enabled(conn):
        return
    desc = _describe(conn, r) + (f" — {r['reason']}" if r["reason"] else "")
    if r["status"] == "approved":
        notify.notify_many(conn, notify.approvers_for(conn, r["employee_id"]), "request_info",
                           f"{emp_name}: {_describe(conn, r)}", "اعتُمدت تلقائياً حسب إعدادات نوع الإجازة",
                           "/admin#requests", f"request_info:{r['id']}")
        return
    notify.notify_many(conn, _stage_recipients(conn, r["employee_id"], r["stage"]), "request_new",
                       f"{title_prefix} {emp_name}", desc, "/admin#requests", f"request_new:{r['id']}:{r['stage']}")


# ---------- الموظف ----------

def _types_for(conn, emp, cal: LeaveCalendar, year: int) -> list[dict]:
    out = []
    for code, t in eligible_types(conn, emp).items():
        b = type_balance(conn, emp, t, year, cal)
        out.append({"code": code, "name": t["name"], "notice_days": t["notice_days"],
                    "needs_attachment": t["needs_attachment"], "needs_approval": t["needs_approval"],
                    "deduct_percent": t["deduct_percent"], "uses_annual": t["uses_annual"],
                    "balance": b})
    return out


@router.get("/api/leaves")
def my_requests(emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        labels = type_labels(conn)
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
        types = _types_for(conn, emp, cal, year)
        return {"leave_types": {t["code"]: t["name"] for t in types}, "types": types,
                "requests": [_out(conn, r, cal, labels) for r in rows],
                "annual_balance": balance(conn, emp, year, cal), "used_this_year": used, "year": year,
                "count_mode": cal.rules["leave_count_mode"]}


@router.get("/api/leaves/preview")
def preview(start: date, end: date | None = None, leave_type: str = "annual", emp=Depends(current_session)):
    """كم يوم يُحتسب من الرصيد — يظهر للموظف قبل الإرسال."""
    end = end or start
    if end < start or (end - start).days > 366:
        raise HTTPException(422, "فترة غير صحيحة")
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        by_year = cal.days_by_year(start, end)
        out = {"calendar_days": (end - start).days + 1, "days": sum(by_year.values()),
               "count_mode": cal.rules["leave_count_mode"]}
        t = eligible_types(conn, emp).get(leave_type)
        if t and by_year:
            years = []
            for year, n in sorted(by_year.items()):
                b = type_balance(conn, emp, t, year, cal)
                if b is not None:
                    years.append({"year": year, "days": n, "available": b["available"], "after": b["available"] - n})
            if years:
                out["years"] = years
                out["ok"] = all(y["after"] >= 0 for y in years)
            if t["notice_days"]:
                out["notice_ok"] = start >= db.local_date(db.utcnow()) + timedelta(days=t["notice_days"])
                out["notice_days"] = t["notice_days"]
        return out


@router.post("/api/leaves")
def create_request(body: RequestIn, emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        values = _validate(conn, emp, body, db.local_date(db.utcnow()), cal)
        t = values["type"]
        auto = t is not None and not t["needs_approval"]
        rid = _insert(conn, emp["id"], values, body.reason, auto_approve=auto,
                      stage=None if auto else first_stage(conn, emp["id"]))
        row = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (rid,)).fetchone()
        _announce(conn, row, emp["name"])
        return _out(conn, row, cal)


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


# ---------- المرفقات ----------

def files_dir() -> Path:
    d = Path(config.DB_PATH).parent / "files"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _can_see_request(conn, me, r) -> bool:
    if r["employee_id"] == me["id"]:
        return True
    if me["role"] not in ("manager", *db.HR_ROLES):
        return False
    ids = visible_ids(conn, me)
    return ids is None or r["employee_id"] in ids


@router.post("/api/leaves/{request_id}/attachments")
async def upload_attachment(request_id: int, request: Request, x_filename: str = Header(default="ملف"),
                            content_type: str = Header(default=""), me=Depends(current_session)):
    """مرفق للطلب (تقرير طبي…): PDF أو صورة، حتى 5 ميجابايت. يرفعه صاحب الطلب أو الموارد البشرية."""
    _no_kiosk(me)
    ctype = content_type.split(";")[0].strip().lower()
    if ctype not in ATTACH_TYPES:
        raise HTTPException(415, "المرفق يجب أن يكون PDF أو صورة")
    data = await request.body()
    if not data:
        raise HTTPException(422, "الملف فارغ")
    if len(data) > ATTACH_MAX:
        raise HTTPException(413, "حجم المرفق يتجاوز 5 ميجابايت")
    name = re.sub(r"[\\/\x00-\x1f]", "_", urllib.parse.unquote(x_filename))[:120] or "ملف"
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
        if r is None or not (r["employee_id"] == me["id"] or me["role"] in db.HR_ROLES):
            raise HTTPException(404, "الطلب غير موجود")
        if conn.execute("SELECT COUNT(*) FROM attachments WHERE request_id = ?", (request_id,)).fetchone()[0] >= 5:
            raise HTTPException(409, "الحد الأقصى 5 مرفقات للطلب")
        stored = f"att_{request_id}_{secrets.token_hex(8)}.{ATTACH_TYPES[ctype]}"
        (files_dir() / stored).write_bytes(data)
        conn.execute("INSERT INTO attachments (request_id, filename, content_type, size, stored_as, uploaded_by,"
                     " uploaded_at) VALUES (?,?,?,?,?,?,?)",
                     (request_id, name, ctype, len(data), stored, me["id"], db.utcnow().isoformat()))
        return {"attachments": _attachments(conn, request_id)}


@router.get("/api/attachments/{attachment_id}")
def get_attachment(attachment_id: int, me=Depends(current_session)):
    with db.connect() as conn:
        a = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (a["request_id"],)).fetchone() if a else None
        if a is None or r is None or not _can_see_request(conn, me, r):
            raise HTTPException(404, "المرفق غير موجود")
    path = files_dir() / a["stored_as"]
    if not path.exists():
        raise HTTPException(404, "ملف المرفق غير موجود على الخادم")
    return FileResponse(path, media_type=a["content_type"],
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{urllib.parse.quote(a['filename'])}",
                                 "Cache-Control": "private, no-store"})


# ---------- المدير والموارد البشرية ----------

def can_decide(conn, me, r) -> bool:
    """من له الدور في اعتماد الطلب الآن."""
    if r["status"] != "pending" or r["employee_id"] == me["id"] or me["role"] == "hr_specialist":
        return False
    if me["role"] == "hr":
        return True                               # مدير الموارد البشرية: اعتماد نهائي في أي مرحلة
    return r["stage"] == "manager" and me["role"] == "manager" and r["employee_id"] in subordinates(conn, me["id"])


@router.get("/api/admin/leaves")
def admin_requests(status: Literal["pending", "all"] = Query(default="pending"), me=Depends(require_admin)):
    with db.connect() as conn:
        clause, args = scope_clause(conn, me, "r.employee_id")
        sql = ("SELECT r.*, e.name AS employee_name, e.code AS employee_code, e.department,"
               " d.name AS decided_by_name, md.name AS manager_decided_by_name"
               " FROM leave_requests r JOIN employees e ON e.id = r.employee_id"
               " LEFT JOIN employees d ON d.id = r.decided_by LEFT JOIN employees md ON md.id = r.manager_decided_by"
               " WHERE 1=1" + clause)
        if status == "pending":
            sql += " AND r.status = 'pending' ORDER BY r.start_date"
        else:
            sql += " ORDER BY r.created_at DESC LIMIT 200"
        cal = LeaveCalendar(conn)
        labels = type_labels(conn)
        types = leave_types(conn, active_only=False)
        rows, mine_to_decide = [], 0
        for r in conn.execute(sql, args).fetchall():
            ok = can_decide(conn, me, r)
            mine_to_decide += ok
            row = _out(conn, r, cal, labels) | {"is_mine": r["employee_id"] == me["id"], "can_decide": ok,
                                                 "final": me["role"] == "hr"}
            t = types.get(r["leave_type"])
            if r["status"] == "pending" and r["kind"] == "leave" and t:
                emp = conn.execute("SELECT * FROM employees WHERE id = ?", (r["employee_id"],)).fetchone()
                b = type_balance(conn, emp, t, int(r["start_date"][:4]), cal, exclude_request_id=r["id"])
                if b is not None:
                    row["balance_before"] = b["available"]     # المتاح قبل هذا الطلب
                row["needs_attachment"] = t["needs_attachment"]
                row["deduct_percent"] = t["deduct_percent"]
            rows.append(row)
        if status != "pending":
            mine_to_decide = sum(1 for r in conn.execute(
                "SELECT * FROM leave_requests r WHERE r.status = 'pending'" + clause, args) if can_decide(conn, me, r))
    return {"requests": rows, "pending_count": mine_to_decide, "leave_types": labels}


@router.post("/api/admin/leaves/{request_id}/decision")
def decide(request_id: int, body: DecisionIn, me=Depends(require_admin)):
    now = db.utcnow().isoformat()
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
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
        emp = conn.execute("SELECT name FROM employees WHERE id = ?", (r["employee_id"],)).fetchone()
        # موافقة المدير المباشر ← تنتقل للموارد البشرية
        if body.decision == "approved" and r["stage"] == "manager" and me["role"] != "hr":
            conn.execute("UPDATE leave_requests SET stage = 'hr', manager_decided_by = ?, manager_decided_at = ?,"
                         " manager_note = ? WHERE id = ?", (me["id"], now, note, request_id))
            r2 = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
            if _notify_requests_enabled(conn):
                notify.notify(conn, r["employee_id"], "request_progress", "وافق مديرك على طلبك",
                              f"{_describe(conn, r)} — بانتظار اعتماد الموارد البشرية", "/#requests",
                              f"request_progress:{request_id}")
            _announce(conn, r2, emp["name"], title_prefix=f"وافق {me['name']} على طلب")
            return {"ok": True, "stage": "hr"}
        conn.execute("UPDATE leave_requests SET status = ?, stage = NULL, decided_by = ?, decided_at = ?,"
                     " decision_note = ? WHERE id = ?", (body.decision, me["id"], now, note, request_id))
        if _notify_requests_enabled(conn):
            ok = body.decision == "approved"
            notify.notify(conn, r["employee_id"], "request_" + body.decision,
                          f"{'تم اعتماد' if ok else 'تم رفض'} طلبك", _describe(conn, r) + (f" — {note}" if note else ""),
                          "/#requests", f"request_decision:{request_id}")
    return {"ok": True, "stage": None}


@router.post("/api/admin/leaves")
def admin_create(body: AdminRequestIn, me=Depends(require_hr)):
    """الموارد البشرية تسجّل طلباً نيابة عن موظف.
    مدير الموارد البشرية: معتمد مباشرة. الأخصائي: يروح لمدير الموارد البشرية بانتظار الاعتماد."""
    approver = me["role"] == "hr"
    with db.connect() as conn:
        emp = conn.execute("SELECT * FROM employees WHERE id = ?", (body.employee_id,)).fetchone()
        if emp is None:
            raise HTTPException(404, "الموظف غير موجود")
        if body.employee_id == me["id"] and not approver:
            raise HTTPException(403, "قدّم طلبك من صفحتك ليعتمده المدير")
        cal = LeaveCalendar(conn)
        values = _validate(conn, emp, body, db.local_date(db.utcnow()), cal, on_behalf=True)
        t = values["type"]
        auto = approver or (t is not None and not t["needs_approval"])
        rid = _insert(conn, body.employee_id, values, body.reason,
                      approved_by=me["id"] if approver else None, auto_approve=auto, stage=None if auto else "hr")
        row = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (rid,)).fetchone()
        if _notify_requests_enabled(conn):
            if row["status"] == "approved":
                notify.notify(conn, body.employee_id, "request_approved", "سجّلت لك الموارد البشرية طلباً معتمداً",
                              _describe(conn, row), "/#requests", f"request_admin:{rid}")
            else:
                notify.notify_many(conn, notify.hr_managers(conn, exclude=body.employee_id), "request_new",
                                   f"طلب جديد بانتظار اعتمادك: {emp['name']}",
                                   f"{_describe(conn, row)} — سجّله {me['name']}", "/admin#requests", f"request_new:{rid}")
        return _out(conn, row, cal)


@router.post("/api/admin/leaves/{request_id}/revoke")
def admin_revoke(request_id: int, me=Depends(require_hr)):
    """الموارد البشرية تلغي طلباً معتمداً (مثلاً عاد الموظف من إجازته مبكراً)."""
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
        if r is None or r["status"] not in ("approved", "pending"):
            raise HTTPException(404, "لا يوجد طلب قائم بهذا الرقم")
        conn.execute("UPDATE leave_requests SET status = 'cancelled', stage = NULL, decided_by = ?, decided_at = ?,"
                     " decision_note = COALESCE(decision_note, 'ألغته الموارد البشرية') WHERE id = ?",
                     (me["id"], db.utcnow().isoformat(), request_id))
        if _notify_requests_enabled(conn):
            notify.notify(conn, r["employee_id"], "request_cancelled", "ألغت الموارد البشرية طلبك",
                          _describe(conn, r), "/#requests", f"request_revoke:{request_id}")
    return {"ok": True}


# ---------- إعدادات أنواع الإجازات ----------

class LeaveTypeIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    deduct_percent: float = Field(default=0, ge=0, le=100)
    yearly_limit: float | None = Field(default=None, ge=0, le=366)
    notice_days: int = Field(default=0, ge=0, le=90)
    needs_approval: bool = True
    needs_attachment: bool = False
    for_selected: bool = False
    active: bool = True


@router.get("/api/admin/leave-types")
def list_types(me=Depends(require_hr)):
    with db.connect() as conn:
        types = leave_types(conn, active_only=False)
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT type_code, COUNT(*) FROM employee_leave_types et JOIN employees e ON e.id = et.employee_id"
            " WHERE e.active = 1 GROUP BY type_code")}
        return [{**t, "privileged_count": counts.get(c, 0)} for c, t in types.items()]


@router.post("/api/admin/leave-types")
def create_type(body: LeaveTypeIn, me=Depends(require_hr)):
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM leave_types").fetchone()[0] + 1
        code = f"t{n}"
        while conn.execute("SELECT 1 FROM leave_types WHERE code = ?", (code,)).fetchone():
            n += 1
            code = f"t{n}"
        conn.execute("INSERT INTO leave_types (code, name, deduct_percent, uses_annual, yearly_limit, notice_days,"
                     " needs_approval, needs_attachment, for_selected, active, sort) VALUES (?,?,?,0,?,?,?,?,?,?,?)",
                     (code, body.name.strip(), body.deduct_percent, body.yearly_limit, body.notice_days,
                      int(body.needs_approval), int(body.needs_attachment), int(body.for_selected), int(body.active), n))
        return leave_types(conn, active_only=False)[code]


@router.put("/api/admin/leave-types/{code}")
def update_type(code: str, body: LeaveTypeIn, me=Depends(require_hr)):
    with db.connect() as conn:
        cur = conn.execute("SELECT * FROM leave_types WHERE code = ?", (code,)).fetchone()
        if cur is None:
            raise HTTPException(404, "نوع الإجازة غير موجود")
        if code == "annual" and not body.active:
            raise HTTPException(400, "لا يمكن إيقاف الإجازة السنوية")
        # السنوية رصيدها من رصيد الموظف (الإعدادات/ملفه)، فما لها حد سنوي هنا
        limit = None if cur["uses_annual"] else body.yearly_limit
        conn.execute("UPDATE leave_types SET name = ?, deduct_percent = ?, yearly_limit = ?, notice_days = ?,"
                     " needs_approval = ?, needs_attachment = ?, for_selected = ?, active = ? WHERE code = ?",
                     (body.name.strip(), body.deduct_percent, limit, body.notice_days, int(body.needs_approval),
                      int(body.needs_attachment), int(body.for_selected), int(body.active), code))
        return leave_types(conn, active_only=False)[code]


def set_privileges(conn, employee_id: int, codes: list[str]) -> None:
    valid = {c for c, t in leave_types(conn, active_only=False).items() if t["for_selected"]}
    conn.execute("DELETE FROM employee_leave_types WHERE employee_id = ?", (employee_id,))
    conn.executemany("INSERT INTO employee_leave_types (employee_id, type_code) VALUES (?,?)",
                     [(employee_id, c) for c in set(codes) if c in valid])
