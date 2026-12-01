"""المساءلات: التيم ليدر (أو المدير/الموارد البشرية) يفتح مساءلة ← الموظف يرد ← مدير الموارد البشرية يقرر.

- أرقام البصمة لليوم (التأخير، البريك، مرات الخروج…) تنحفظ مع المساءلة وقت إنشائها كإثبات.
- "مقترحات": المخالفات اللي صارت في اليوم (من البصمة) وما انفتح لها مساءلة، عشان التيم ليدر يفتحها بضغطة.
- القرار: حفظ (عذر مقبول) / تنبيه شفهي / إنذار كتابي / خصم (حتى 5 أيام للمخالفة الواحدة حسب نظام العمل).
- للموظف مهلة رد (الافتراضي 48 ساعة). بعدها ينبَّه المدير ويقدر يقرر بدون رد.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import db, notify, report
from .attendance import outside_intervals
from .deps import current_session, require_hr_manager, require_staff
from .hall import _in_scope
from .report import visible_department
from .workday import ABSENT, LEFT_SHORT, at

router = APIRouter()

CATEGORIES = {
    "late": "تأخير عن بداية الدوام",
    "break_over": "تجاوز وقت البريك",
    "exit_overdue": "تأخر في الرجوع للصالة",
    "absence": "غياب",
    "early_leave": "انصراف قبل إكمال الساعات",
    "behavior": "سلوك أو مخالفة تعليمات",
    "other": "أخرى",
}
DECISIONS = {
    "no_action": "حفظ — العذر مقبول",
    "verbal_warning": "تنبيه شفهي",
    "written_warning": "إنذار كتابي",
    "deduction": "خصم من الراتب",
}
STATUS = {"awaiting_reply": "بانتظار رد الموظف", "replied": "بانتظار القرار",
          "decided": "تم القرار", "cancelled": "ملغاة"}
REPLY_HOURS_DEFAULT = 48


def _mins(sec: float) -> str:
    m = max(0, round(sec / 60))
    if m < 60:
        return f"{m} دقيقة"
    h, r = divmod(m, 60)
    return f"{h} ساعة" + (f" و{r} دقيقة" if r else "")


def _reply_hours(conn) -> int:
    r = conn.execute("SELECT value FROM settings WHERE key = 'inquiry_reply_hours'").fetchone()
    return int(float(r["value"])) if r else REPLY_HOURS_DEFAULT


def _hr_managers(conn, exclude: int | None = None) -> list[int]:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM employees WHERE active = 1 AND role = 'hr' AND id != ?", (exclude or -1,))]


# ---------- أرقام اليوم ----------

def day_facts(conn, employee_id: int, d: date, now: datetime, entry: dict | None = None) -> dict:
    """أرقام البصمة ليوم واحد — تنحفظ مع المساءلة كإثبات."""
    if entry is None:
        rep = report.daily_report(conn, d, now)
        entry = next((e for e in rep["employees"] if e["id"] == employee_id), None) or {}
    alerts = {r["id"]: (r["alert_minutes"], bool(r["counts_as_work"]))
              for r in conn.execute("SELECT id, alert_minutes, counts_as_work FROM exit_reasons")}
    overdue = []
    for ev, end in outside_intervals(db.day_events(conn, employee_id, d)):
        limit, work = alerts.get(ev.reason_id, (15, False))
        minutes = ((end or now) - ev.ts).total_seconds() / 60
        if minutes > limit:
            overdue.append({"reason": ev.reason_name or "بريك", "minutes": round(minutes), "allowed": limit,
                            "at": ev.ts.isoformat(), "returned": end.isoformat() if end else None,
                            "counts_as_work": work})
    keys = ("status", "first_check_in", "last_check_out", "worked_seconds", "required_seconds", "late_seconds",
            "break_seconds", "break_over_seconds", "exit_count", "outside_seconds")
    facts = {k: entry.get(k) for k in keys}
    facts["shift_start"] = (entry.get("shift") or {}).get("start_time")
    facts["overdue_exits"] = overdue
    return facts


def _violations(facts: dict, d: date, today: date, now: datetime) -> list[tuple[str, str]]:
    """المخالفات المقترحة من أرقام اليوم: (التصنيف، النص)."""
    out = []
    if (facts.get("late_seconds") or 0) >= 60:
        out.append(("late", f"تأخر {_mins(facts['late_seconds'])} عن بداية الدوام ({facts['shift_start']})"))
    if (facts.get("break_over_seconds") or 0) >= 60:
        out.append(("break_over", f"تجاوز وقت البريك المسموح بـ {_mins(facts['break_over_seconds'])}"))
    over = [x for x in facts.get("overdue_exits", []) if not x["counts_as_work"]]
    if over:
        parts = "، ".join(f"{x['reason']} {x['minutes']} د (المسموح {x['allowed']})" for x in over)
        out.append(("exit_overdue", f"تأخر في الرجوع للصالة: {parts}"))
    if facts.get("status") == ABSENT:
        start = facts.get("shift_start")
        if d < today or (start and now >= at(d, start) + timedelta(hours=1)):
            out.append(("absence", "غياب بدون إجازة أو استئذان معتمد"))
    if facts.get("status") == LEFT_SHORT:
        out.append(("early_leave", f"انصرف بعد {_mins(facts['worked_seconds'] or 0)} عمل من أصل "
                                   f"{_mins(facts['required_seconds'] or 0)}"))
    return out


# ---------- العرض ----------

def _previous(conn, employee_id: int, category: str, before_id: int | None, ref: date) -> int:
    """كم مرة انعاقب على نفس المخالفة خلال آخر سنة (عشان التدرج في العقوبة)."""
    return conn.execute(
        "SELECT COUNT(*) FROM inquiries WHERE employee_id = ? AND category = ? AND status = 'decided'"
        " AND decision != 'no_action' AND work_date >= ? AND id != ?",
        (employee_id, category, (ref - timedelta(days=365)).isoformat(), before_id or -1)).fetchone()[0]


SELECT = ("SELECT q.*, e.name AS employee_name, e.code AS employee_code, e.department, e.job_title,"
          " c.name AS created_by_name, d.name AS decided_by_name"
          " FROM inquiries q JOIN employees e ON e.id = q.employee_id"
          " JOIN employees c ON c.id = q.created_by LEFT JOIN employees d ON d.id = q.decided_by")


def _out(conn, r, me=None, now: datetime | None = None) -> dict:
    o = dict(r)
    o["facts"] = json.loads(r["facts"]) if r["facts"] else {}
    o["category_label"] = CATEGORIES.get(r["category"], r["category"])
    o["status_label"] = STATUS[r["status"]]
    o["decision_label"] = DECISIONS.get(r["decision"]) if r["decision"] else None
    now = now or db.utcnow()
    o["reply_overdue"] = r["status"] == "awaiting_reply" and now.isoformat() > r["reply_due"]
    if me is not None:
        open_ = r["status"] in ("awaiting_reply", "replied")
        o["can_decide"] = me["role"] == "hr" and open_ and r["employee_id"] != me["id"]
        o["can_cancel"] = open_ and (me["id"] == r["created_by"] or me["role"] in db.HR_ROLES)
        o["previous_count"] = _previous(conn, r["employee_id"], r["category"], r["id"],
                                        date.fromisoformat(r["work_date"]))
    return o


# ---------- التيم ليدر / المدير / الموارد البشرية ----------

def _can_target(me, emp) -> bool:
    """التيم ليدر يفتح على الموظفين فقط، مو على المدراء والموارد البشرية. والأخصائي ما يفتح على مديره."""
    if emp["id"] == me["id"]:
        return False
    if me["role"] == "supervisor":
        return emp["role"] == "employee"
    if me["role"] == "hr_specialist":
        return emp["role"] != "hr"
    return True

class InquiryIn(BaseModel):
    employee_id: int
    work_date: date
    category: Literal["late", "break_over", "exit_overdue", "absence", "early_leave", "behavior", "other"]
    details: str = Field(min_length=3, max_length=1000)


@router.get("/api/inquiries/suggestions")
def suggestions(day: date | None = None, me=Depends(require_staff)):
    """مخالفات اليوم من البصمة اللي ما انفتح لها مساءلة."""
    now = db.utcnow()
    today = db.local_date(now)
    d = day or today
    if d > today:
        raise HTTPException(422, "التاريخ في المستقبل")
    with db.connect() as conn:
        rep = report.daily_report(conn, d, now, viewer=me)
        taken = {(r["employee_id"], r["category"]) for r in conn.execute(
            "SELECT employee_id, category FROM inquiries WHERE work_date = ? AND status != 'cancelled'",
            (d.isoformat(),))}
        out = []
        roles = {r["id"]: r for r in conn.execute("SELECT id, role FROM employees")}
        for e in rep["employees"]:
            if not _can_target(me, {"id": e["id"], "role": roles[e["id"]]["role"]}):
                continue
            facts = day_facts(conn, e["id"], d, now, entry=e)
            for cat, text in _violations(facts, d, today, now):
                if (e["id"], cat) in taken:
                    continue
                out.append({"employee_id": e["id"], "name": e["name"], "code": e["code"],
                            "job_title": e["job_title"], "category": cat, "category_label": CATEGORIES[cat],
                            "details": text, "previous_count": _previous(conn, e["id"], cat, None, d)})
    order = list(CATEGORIES)
    out.sort(key=lambda x: (order.index(x["category"]), x["name"]))
    return {"work_date": d, "suggestions": out, "categories": CATEGORIES}


@router.post("/api/inquiries")
def create(body: InquiryIn, me=Depends(require_staff)):
    now = db.utcnow()
    if body.work_date > db.local_date(now):
        raise HTTPException(422, "التاريخ في المستقبل")
    with db.connect() as conn:
        emp = _in_scope(conn, me, body.employee_id)
        if emp["id"] == me["id"]:
            raise HTTPException(403, "ما تقدر تفتح مساءلة على نفسك")
        if not _can_target(me, emp):
            raise HTTPException(403, "المساءلة على المدراء والموارد البشرية يفتحها مدير الموارد البشرية")
        dup = conn.execute("SELECT 1 FROM inquiries WHERE employee_id = ? AND work_date = ? AND category = ?"
                           " AND status != 'cancelled'",
                           (emp["id"], body.work_date.isoformat(), body.category)).fetchone()
        if dup and body.category not in ("behavior", "other"):
            raise HTTPException(409, f"فيه مساءلة مفتوحة على {emp['name']} لنفس المخالفة في هذا اليوم")
        facts = day_facts(conn, emp["id"], body.work_date, now)
        due = now + timedelta(hours=_reply_hours(conn))
        iid = conn.execute(
            "INSERT INTO inquiries (employee_id, work_date, category, details, facts, reply_due, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (emp["id"], body.work_date.isoformat(), body.category, body.details.strip(),
             json.dumps(facts, default=str, ensure_ascii=False), due.isoformat(), me["id"], now.isoformat())).lastrowid
        cat = CATEGORIES[body.category]
        notify.notify(conn, emp["id"], "inquiry_new", f"وصلتك مساءلة: {cat}",
                      f"{body.details.strip()} — الرد خلال {_reply_hours(conn)} ساعة", "/#inquiries",
                      f"inquiry_new:{iid}")
        notify.notify_many(conn, _hr_managers(conn, exclude=me["id"]), "inquiry_created",
                           f"مساءلة جديدة على {emp['name']}", f"{cat} — فتحها {me['name']}",
                           "/admin#inquiries", f"inquiry_created:{iid}")
        return _out(conn, conn.execute(SELECT + " WHERE q.id = ?", (iid,)).fetchone(), me, now)


@router.get("/api/inquiries")
def list_inquiries(status: Literal["open", "awaiting_reply", "replied", "decided", "all"] = Query(default="open"),
                   employee_id: int | None = None, me=Depends(require_staff)):
    dept = visible_department(me)
    sql, args = SELECT + " WHERE q.employee_id != ?", [me["id"]]
    if dept is not None:
        sql += " AND COALESCE(e.department, '') = ?"
        args.append(dept)
    if status == "open":
        sql += " AND q.status IN ('awaiting_reply', 'replied')"
    elif status != "all":
        sql += " AND q.status = ?"
        args.append(status)
    if employee_id:
        sql += " AND q.employee_id = ?"
        args.append(employee_id)
    sql += " ORDER BY q.created_at DESC LIMIT 300"
    now = db.utcnow()
    with db.connect() as conn:
        rows = [_out(conn, r, me, now) for r in conn.execute(sql, args)]
        counts = {k: v for k, v in conn.execute(
            "SELECT q.status, COUNT(*) FROM inquiries q JOIN employees e ON e.id = q.employee_id"
            " WHERE q.employee_id != ?" + (" AND COALESCE(e.department, '') = ?" if dept is not None else "") +
            " GROUP BY q.status", [me["id"]] + ([dept] if dept is not None else []))}
    return {"inquiries": rows, "counts": counts, "categories": CATEGORIES, "decisions": DECISIONS}


class DecisionIn(BaseModel):
    decision: Literal["no_action", "verbal_warning", "written_warning", "deduction"]
    deduction_days: float | None = Field(default=None, gt=0, le=5)
    note: str | None = Field(default=None, max_length=1000)


@router.post("/api/inquiries/{inquiry_id}/decide")
def decide(inquiry_id: int, body: DecisionIn, me=Depends(require_hr_manager)):
    if body.decision == "deduction":
        if not body.deduction_days:
            raise HTTPException(422, "حدد أيام الخصم (حتى 5 أيام للمخالفة الواحدة)")
        if body.deduction_days * 4 != int(body.deduction_days * 4):
            raise HTTPException(422, "الخصم بالأيام أو أجزائها: ربع، نص، يوم…")
    days = body.deduction_days if body.decision == "deduction" else None
    now = db.utcnow()
    with db.connect() as conn:
        r = conn.execute(SELECT + " WHERE q.id = ?", (inquiry_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "المساءلة غير موجودة")
        if r["employee_id"] == me["id"]:
            raise HTTPException(403, "ما تقدر تقرر في مساءلة عليك")
        if r["status"] not in ("awaiting_reply", "replied"):
            raise HTTPException(409, "تم البت في هذه المساءلة")
        note = (body.note or "").strip() or None
        conn.execute("UPDATE inquiries SET status = 'decided', decision = ?, deduction_days = ?, decision_note = ?,"
                     " decided_by = ?, decided_at = ? WHERE id = ?",
                     (body.decision, days, note, me["id"], now.isoformat(), inquiry_id))
        label = DECISIONS[body.decision] + (f" {days:g} يوم" if days else "")
        notify.notify(conn, r["employee_id"], "inquiry_decided", f"قرار المساءلة: {label}",
                      (CATEGORIES[r["category"]] + (f" — {note}" if note else "")), "/#inquiries",
                      f"inquiry_decided:{inquiry_id}")
        if r["created_by"] != me["id"]:
            notify.notify(conn, r["created_by"], "inquiry_decided", f"قرار مساءلة {r['employee_name']}: {label}",
                          note, "/supervisor#inquiries", f"inquiry_decided_tl:{inquiry_id}")
        return _out(conn, conn.execute(SELECT + " WHERE q.id = ?", (inquiry_id,)).fetchone(), me, now)


@router.post("/api/inquiries/{inquiry_id}/cancel")
def cancel(inquiry_id: int, me=Depends(require_staff)):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "المساءلة غير موجودة")
        _in_scope(conn, me, r["employee_id"])
        if r["status"] not in ("awaiting_reply", "replied"):
            raise HTTPException(409, "ما تنلغي بعد القرار")
        if me["id"] != r["created_by"] and me["role"] not in db.HR_ROLES:
            raise HTTPException(403, "يلغيها اللي فتحها أو الموارد البشرية")
        conn.execute("UPDATE inquiries SET status = 'cancelled', decided_by = ?, decided_at = ? WHERE id = ?",
                     (me["id"], db.utcnow().isoformat(), inquiry_id))
        notify.notify(conn, r["employee_id"], "inquiry_cancelled", "انلغت المساءلة",
                      CATEGORIES.get(r["category"]), "/#inquiries", f"inquiry_cancelled:{inquiry_id}")
    return {"ok": True}


# ---------- الموظف ----------

class ReplyIn(BaseModel):
    reply: str = Field(min_length=2, max_length=2000)


@router.get("/api/my/inquiries")
def my_inquiries(emp=Depends(current_session)):
    now = db.utcnow()
    with db.connect() as conn:
        rows = conn.execute(SELECT + " WHERE q.employee_id = ? AND q.status != 'cancelled'"
                                     " ORDER BY q.created_at DESC LIMIT 50", (emp["id"],)).fetchall()
        out = [_out(conn, r, None, now) for r in rows]
    for o in out:   # الموظف ما يحتاج أسماء ولا ملاحظات داخلية زيادة
        o.pop("previous_count", None)
    return {"inquiries": out, "awaiting": sum(1 for o in out if o["status"] == "awaiting_reply")}


@router.post("/api/my/inquiries/{inquiry_id}/reply")
def reply(inquiry_id: int, body: ReplyIn, emp=Depends(current_session)):
    if emp["session_device_id"] is not None:
        raise HTTPException(403, "الرد على المساءلة من جوالك، مو من جهاز البصمة")
    now = db.utcnow()
    with db.connect() as conn:
        r = conn.execute(SELECT + " WHERE q.id = ? AND q.employee_id = ?", (inquiry_id, emp["id"])).fetchone()
        if r is None:
            raise HTTPException(404, "المساءلة غير موجودة")
        if r["status"] != "awaiting_reply":
            raise HTTPException(409, "تم الرد أو البت في هذه المساءلة")
        conn.execute("UPDATE inquiries SET status = 'replied', reply = ?, replied_at = ? WHERE id = ?",
                     (body.reply.strip(), now.isoformat(), inquiry_id))
        to = set(_hr_managers(conn)) | {r["created_by"]}
        notify.notify_many(conn, to, "inquiry_replied", f"رد {emp['name']} على المساءلة",
                           f"{CATEGORIES[r['category']]}: {body.reply.strip()[:140]}", "/admin#inquiries",
                           f"inquiry_replied:{inquiry_id}")
        return _out(conn, conn.execute(SELECT + " WHERE q.id = ?", (inquiry_id,)).fetchone(), None, now)


# ---------- الفحص الدوري ----------

def check_overdue_replies(conn, now: datetime) -> int:
    """انتهت مهلة رد الموظف ← تنبيه مدير الموارد البشرية (مرة وحدة)."""
    sent = 0
    for r in conn.execute(SELECT + " WHERE q.status = 'awaiting_reply' AND q.reply_due < ?", (now.isoformat(),)):
        sent += notify.notify_many(conn, _hr_managers(conn, exclude=r["employee_id"]), "inquiry_no_reply",
                                   f"ما رد {r['employee_name']} على المساءلة",
                                   f"{CATEGORIES.get(r['category'])} — انتهت مهلة الرد، تقدر تقرر الحين",
                                   "/admin#inquiries", f"inquiry_no_reply:{r['id']}")
    return sent
