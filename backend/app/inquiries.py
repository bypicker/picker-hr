"""المساءلات: التيم ليدر (أو المدير/الموارد البشرية) يفتح مساءلة ← الموظف يرد ← مدير الموارد البشرية يقرر.

مبنية على لائحة تنظيم العمل المعتمدة للشركة:
- كل مساءلة مربوطة ببند من "لائحة المخالفات والجزاءات" (violation_rules)، والجزاء المقترح حسب مرة التكرار
  (أول/ثاني/ثالث/رابع) خلال فترة التكرار (الافتراضي 180 يوم).
- أرقام البصمة لليوم تنحفظ مع المساءلة كإثبات، و"مقترحات" المخالفات تطلع من البصمة مربوطة بالبند المناسب
  (التأخير بشرائحه، الانصراف المبكر، الغياب، التواجد خارج مكان العمل).
- حق الرد خلال 3 أيام عمل، ولا تُفتح مساءلة على مخالفة مضى عليها أكثر من 30 يوم (المادة 71 من نظام العمل).
- الخصم بالأيام أو نسبة من أجر اليوم، ولا يتجاوز أجر 5 أيام للمخالفة الواحدة.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import config, db, notify, report
from .attendance import outside_intervals
from .deps import current_session, require_hr, require_hr_manager, require_staff
from .hall import _in_scope
from .report import visible_department
from .workday import ABSENT, LEFT_SHORT, at, is_workday, load_context

router = APIRouter()

CATEGORIES = {
    "late": "تأخير عن بداية الدوام",
    "break_over": "تجاوز وقت الاستراحة",
    "exit_overdue": "التأخر في العودة إلى الصالة",
    "absence": "غياب",
    "early_leave": "انصراف قبل الموعد",
    "behavior": "سلوك أو مخالفة تعليمات",
    "other": "أخرى",
}
DECISIONS = {
    "no_action": "حفظ — العذر مقبول",
    "verbal_warning": "إنذار شفوي",
    "written_warning": "إنذار كتابي",
    "deduction": "خصم من الراتب",
    "other_action": "إجراء آخر حسب اللائحة",
}
STATUS = {"awaiting_reply": "بانتظار رد الموظف", "replied": "بانتظار القرار",
          "decided": "تم القرار", "cancelled": "ملغاة"}
REPLY_WORKDAYS_DEFAULT = 3      # اللائحة: حق الرد خلال 3 أيام عمل
REPEAT_DAYS_DEFAULT = 180       # فترة احتساب التكرار
MAX_AGE_DAYS = 30               # المادة 71: لا اتهام بمخالفة مضى على كشفها أكثر من 30 يوم


def _mins(sec: float) -> str:
    m = max(0, round(sec / 60))
    if m < 60:
        return f"{m} دقيقة"
    h, r = divmod(m, 60)
    return f"{h} ساعة" + (f" و{r} دقيقة" if r else "")


def _setting(conn, key: str, default: int) -> int:
    r = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return int(float(r["value"])) if r else default


def reply_due(conn, now: datetime) -> datetime:
    """نهاية ثالث يوم عمل بعد اليوم (العطل الأسبوعية والرسمية ما تنحسب)."""
    n = _setting(conn, "inquiry_reply_workdays", REPLY_WORKDAYS_DEFAULT)
    d = db.local_date(now)
    ctx = load_context(conn, d, d + timedelta(days=n * 3 + 14))
    while n > 0:
        d += timedelta(days=1)
        if is_workday(ctx, d):
            n -= 1
    return datetime.combine(d, time(23, 59, 59), config.TIMEZONE).astimezone(now.tzinfo)


def _hr_managers(conn, exclude: int | None = None) -> list[int]:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM employees WHERE active = 1 AND role = 'hr' AND id != ?", (exclude or -1,))]


# ---------- لائحة الجزاءات ----------

_DAY_WORDS = {"يوم": 1, "يومان": 2, "يومين": 2, "ثلاثة أيام": 3, "أربعة أيام": 4, "خمسة أيام": 5}


def parse_penalty(text: str) -> dict:
    """نص الجزاء في اللائحة ← قرار مقترح. "5%" = 0.05 من أجر يوم، "يومان" = يومين، "يوم + إنذار كتابي" …"""
    t = (text or "").strip()
    if any(w in t for w in ("فصل", "تأجيل", "إيقاف", "تحقيق", "نقل", "الحرمان")):
        return {"decision": "other_action", "days": None, "label": t}
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", t)
    if m:
        return {"decision": "deduction", "days": round(float(m.group(1)) / 100, 2), "label": f"خصم {m.group(1)}% من أجر يوم"}
    base = t.split("+")[0].strip()
    if base in _DAY_WORDS:
        warn = "إنذار" in t
        days = _DAY_WORDS[base]
        return {"decision": "deduction", "days": float(days),
                "label": f"خصم أجر {base.replace('يومان', 'يومين')}" + (" + إنذار كتابي" if warn else "")}
    if "شفوي" in t or "شفهي" in t:
        return {"decision": "verbal_warning", "days": None, "label": "إنذار شفوي"}
    if "إنذار" in t:
        return {"decision": "written_warning", "days": None, "label": "إنذار كتابي"}
    return {"decision": "other_action", "days": None, "label": t or "حسب اللائحة"}


def rule_penalty(rule, occurrence: int) -> dict | None:
    """الجزاء للمرة رقم occurrence (بعد الرابعة: الرابعة). خانة فاضية ← آخر خانة فيها جزاء."""
    if rule is None:
        return None
    steps = [rule["p1"], rule["p2"], rule["p3"], rule["p4"]]
    i = min(max(occurrence, 1), 4) - 1
    while i > 0 and steps[i].strip() in ("", "——", "—"):
        i -= 1
    return {**parse_penalty(steps[i]), "text": steps[i], "step": i + 1}


def _rule(conn, rule_id: int | None):
    if not rule_id:
        return None
    return conn.execute("SELECT * FROM violation_rules WHERE id = ?", (rule_id,)).fetchone()


def _rule_by_key(conn, key: str | None):
    if not key:
        return None
    return conn.execute("SELECT * FROM violation_rules WHERE auto_key = ? AND active = 1", (key,)).fetchone()


def occurrence(conn, employee_id: int, rule_id: int | None, category: str, work_date: date,
               exclude_id: int | None = None) -> int:
    """رقم المرة: المخالفات السابقة بنفس البند (اللي انعاقب عليها) خلال فترة التكرار + 1."""
    days = _setting(conn, "inquiry_repeat_days", REPEAT_DAYS_DEFAULT)
    where, arg = ("violation_rule_id = ?", rule_id) if rule_id else ("category = ?", category)
    n = conn.execute(
        f"SELECT COUNT(*) FROM inquiries WHERE employee_id = ? AND {where} AND status = 'decided'"
        " AND decision != 'no_action' AND work_date >= ? AND work_date <= ? AND id != ?",
        (employee_id, arg, (work_date - timedelta(days=days)).isoformat(), work_date.isoformat(),
         exclude_id or -1)).fetchone()[0]
    return n + 1


def deduction_text(days: float | None) -> str:
    if not days:
        return ""
    if days < 1:
        return f"خصم {round(days * 100):g}% من أجر يوم"
    return f"خصم أجر {days:g} يوم" if days != 2 else "خصم أجر يومين"


def decision_text(decision: str | None, days: float | None) -> str | None:
    if not decision:
        return None
    return deduction_text(days) if decision == "deduction" else DECISIONS[decision]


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
            overdue.append({"reason": ev.reason_name or "استراحة", "minutes": round(minutes), "allowed": limit,
                            "at": ev.ts.isoformat(), "returned": end.isoformat() if end else None,
                            "counts_as_work": work})
    keys = ("status", "first_check_in", "last_check_out", "worked_seconds", "required_seconds", "late_seconds",
            "break_seconds", "break_over_seconds", "exit_count", "outside_seconds")
    facts = {k: entry.get(k) for k in keys}
    facts["shift_start"] = (entry.get("shift") or {}).get("start_time")
    facts["overdue_exits"] = overdue
    return facts


def _late_key(sec: float) -> str:
    m = sec / 60
    return "late_15" if m <= 15 else "late_30" if m <= 30 else "late_60" if m <= 60 else "late_over_60"


def _violations(facts: dict, d: date, today: date, now: datetime) -> list[tuple[str, str, str]]:
    """المخالفات المقترحة من أرقام اليوم: (التصنيف، النص، مفتاح البند في اللائحة)."""
    out = []
    late = facts.get("late_seconds") or 0
    if late >= 60:
        out.append(("late", f"تأخر {_mins(late)} عن بداية الدوام ({facts['shift_start']})", _late_key(late)))
    if (facts.get("break_over_seconds") or 0) >= 60:
        out.append(("break_over", f"تجاوز وقت الاستراحة المسموح بـ {_mins(facts['break_over_seconds'])}", "out_of_place"))
    over = [x for x in facts.get("overdue_exits", []) if not x["counts_as_work"]]
    if over:
        parts = "، ".join(f"{x['reason']} {x['minutes']} د (المسموح {x['allowed']})" for x in over)
        out.append(("exit_overdue", f"تأخر في العودة إلى الصالة: {parts}", "out_of_place"))
    if facts.get("status") == ABSENT:
        start = facts.get("shift_start")
        if d < today or (start and now >= at(d, start) + timedelta(hours=1)):
            out.append(("absence", "غياب يوم بدون إجازة أو استئذان معتمد", "absence_1"))
    if facts.get("status") == LEFT_SHORT:
        short = (facts.get("required_seconds") or 0) - (facts.get("worked_seconds") or 0)
        out.append(("early_leave", f"انصرف قبل إكمال الساعات: عمل {_mins(facts['worked_seconds'] or 0)} من أصل "
                                   f"{_mins(facts['required_seconds'] or 0)} (بنقص {_mins(short)})",
                    "early_15" if short <= 15 * 60 else "early_over_15"))
    return out


def _month_deductions(conn, employee_id: int, now: datetime, exclude_id: int | None = None) -> float:
    """مجموع أيام الخصم المقررة على الموظف هذا الشهر (الحد 5 أيام في الشهر)."""
    month = db.local_date(now).strftime("%Y-%m")
    rows = conn.execute("SELECT decided_at, deduction_days FROM inquiries WHERE employee_id = ? AND decision = 'deduction'"
                        " AND status = 'decided' AND id != ?", (employee_id, exclude_id or -1)).fetchall()
    return round(sum(r["deduction_days"] or 0 for r in rows
                     if db.local_date(datetime.fromisoformat(r["decided_at"])).strftime("%Y-%m") == month), 2)


# ---------- العرض ----------

SELECT = ("SELECT q.*, e.name AS employee_name, e.code AS employee_code, e.department, e.job_title,"
          " c.name AS created_by_name, d.name AS decided_by_name"
          " FROM inquiries q JOIN employees e ON e.id = q.employee_id"
          " JOIN employees c ON c.id = q.created_by LEFT JOIN employees d ON d.id = q.decided_by")


def _out(conn, r, me=None, now: datetime | None = None) -> dict:
    o = dict(r)
    o["facts"] = json.loads(r["facts"]) if r["facts"] else {}
    o["category_label"] = CATEGORIES.get(r["category"], r["category"])
    o["status_label"] = STATUS[r["status"]]
    o["decision_label"] = decision_text(r["decision"], r["deduction_days"])
    now = now or db.utcnow()
    o["reply_overdue"] = r["status"] == "awaiting_reply" and now.isoformat() > r["reply_due"]
    rule = _rule(conn, r["violation_rule_id"])
    o["rule"] = {"id": rule["id"], "grp": rule["grp"], "text": rule["text"],
                 "steps": [rule["p1"], rule["p2"], rule["p3"], rule["p4"]]} if rule else None
    if me is not None:
        open_ = r["status"] in ("awaiting_reply", "replied")
        o["can_decide"] = me["role"] == "hr" and open_ and r["employee_id"] != me["id"]
        o["can_cancel"] = open_ and (me["id"] == r["created_by"] or me["role"] in db.HR_ROLES)
        # رقم المرة محسوب الحين (ممكن انقرر في مخالفات قبلها بعد ما انفتحت)
        n = occurrence(conn, r["employee_id"], r["violation_rule_id"], r["category"],
                       date.fromisoformat(r["work_date"]), r["id"]) if open_ else r["occurrence"]
        o["occurrence"] = n
        o["previous_count"] = (n or 1) - 1
        o["suggested"] = rule_penalty(rule, n or 1) if rule else None
        o["repeat_days"] = _setting(conn, "inquiry_repeat_days", REPEAT_DAYS_DEFAULT)
        if o["can_decide"]:
            o["month_deductions"] = _month_deductions(conn, r["employee_id"], now)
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
    violation_rule_id: int | None = None      # البند من لائحة الجزاءات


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
            for cat, text, key in _violations(facts, d, today, now):
                if (e["id"], cat) in taken:
                    continue
                rule = _rule_by_key(conn, key)
                n = occurrence(conn, e["id"], rule["id"] if rule else None, cat, d)
                out.append({"employee_id": e["id"], "name": e["name"], "code": e["code"],
                            "job_title": e["job_title"], "category": cat, "category_label": CATEGORIES[cat],
                            "details": text, "violation_rule_id": rule["id"] if rule else None,
                            "rule_text": rule["text"] if rule else None, "occurrence": n,
                            "previous_count": n - 1, "suggested": rule_penalty(rule, n)})
    order = list(CATEGORIES)
    out.sort(key=lambda x: (order.index(x["category"]), x["name"]))
    return {"work_date": d, "suggestions": out, "categories": CATEGORIES}


@router.post("/api/inquiries")
def create(body: InquiryIn, me=Depends(require_staff)):
    now = db.utcnow()
    if body.work_date > db.local_date(now):
        raise HTTPException(422, "التاريخ في المستقبل")
    if body.work_date < db.local_date(now) - timedelta(days=MAX_AGE_DAYS):
        raise HTTPException(422, f"لا يجوز فتح مساءلة على مخالفة مضى عليها أكثر من {MAX_AGE_DAYS} يوماً (المادة 71 من نظام العمل)")
    with db.connect() as conn:
        rule = _rule(conn, body.violation_rule_id)
        if body.violation_rule_id and (rule is None or not rule["active"]):
            raise HTTPException(422, "البند غير موجود في لائحة الجزاءات")
        emp = _in_scope(conn, me, body.employee_id)
        if emp["id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك فتح مساءلة على نفسك")
        if not _can_target(me, emp):
            raise HTTPException(403, "المساءلة على المديرين وموظفي الموارد البشرية يفتحها مدير الموارد البشرية فقط")
        dup = conn.execute("SELECT 1 FROM inquiries WHERE employee_id = ? AND work_date = ? AND category = ?"
                           " AND status != 'cancelled'",
                           (emp["id"], body.work_date.isoformat(), body.category)).fetchone()
        if dup and body.category not in ("behavior", "other"):
            raise HTTPException(409, f"توجد مساءلة مفتوحة على {emp['name']} للمخالفة نفسها في هذا اليوم")
        facts = day_facts(conn, emp["id"], body.work_date, now)
        rule_id = body.violation_rule_id
        if rule_id is None:   # بدون بند: نحدده من نوع المخالفة وأرقام البصمة (مثلاً شريحة التأخير)
            for cat, _, key in _violations(facts, body.work_date, db.local_date(now), now):
                if cat == body.category and (r := _rule_by_key(conn, key)):
                    rule_id = r["id"]
                    break
        due = reply_due(conn, now)
        n = occurrence(conn, emp["id"], rule_id, body.category, body.work_date)
        iid = conn.execute(
            "INSERT INTO inquiries (employee_id, work_date, category, details, facts, reply_due, created_by, created_at,"
            " violation_rule_id, occurrence) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (emp["id"], body.work_date.isoformat(), body.category, body.details.strip(),
             json.dumps(facts, default=str, ensure_ascii=False), due.isoformat(), me["id"], now.isoformat(),
             rule_id, n)).lastrowid
        cat = CATEGORIES[body.category]
        due_txt = due.astimezone(config.TIMEZONE).strftime("%Y-%m-%d")
        notify.notify(conn, emp["id"], "inquiry_new", f"وصلتك مساءلة: {cat}",
                      f"{body.details.strip()} — لك حق الرد إلى نهاية يوم {due_txt}", "/#inquiries",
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
    decision: Literal["no_action", "verbal_warning", "written_warning", "deduction", "other_action"]
    deduction_days: float | None = Field(default=None, gt=0, le=5)
    note: str | None = Field(default=None, max_length=1000)


@router.post("/api/inquiries/{inquiry_id}/decide")
def decide(inquiry_id: int, body: DecisionIn, me=Depends(require_hr_manager)):
    if body.decision == "deduction":
        if not body.deduction_days:
            raise HTTPException(422, "حدد أيام الخصم (حتى 5 أيام للمخالفة الواحدة)")
        if abs(round(body.deduction_days * 100) - body.deduction_days * 100) > 1e-6:
            raise HTTPException(422, "يكون الخصم بالأيام أو بنسبة من أجر اليوم (مثلاً 0.05 = 5%)")
    if body.decision == "other_action" and not (body.note or "").strip():
        raise HTTPException(422, "اكتب الإجراء (مثلاً: تأجيل الترقية، أو الإحالة للتحقيق)")
    days = body.deduction_days if body.decision == "deduction" else None
    now = db.utcnow()
    with db.connect() as conn:
        r = conn.execute(SELECT + " WHERE q.id = ?", (inquiry_id,)).fetchone()
        if r is None:
            raise HTTPException(404, "المساءلة غير موجودة")
        if r["employee_id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك اتخاذ القرار في مساءلة مفتوحة عليك")
        if r["status"] not in ("awaiting_reply", "replied"):
            raise HTTPException(409, "تم البت في هذه المساءلة")
        note = (body.note or "").strip() or None
        conn.execute("UPDATE inquiries SET status = 'decided', decision = ?, deduction_days = ?, decision_note = ?,"
                     " decided_by = ?, decided_at = ? WHERE id = ?",
                     (body.decision, days, note, me["id"], now.isoformat(), inquiry_id))
        label = decision_text(body.decision, days)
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
            raise HTTPException(409, "لا يمكن إلغاء المساءلة بعد صدور القرار")
        if me["id"] != r["created_by"] and me["role"] not in db.HR_ROLES:
            raise HTTPException(403, "لا يلغي المساءلة إلا من فتحها أو الموارد البشرية")
        conn.execute("UPDATE inquiries SET status = 'cancelled', decided_by = ?, decided_at = ? WHERE id = ?",
                     (me["id"], db.utcnow().isoformat(), inquiry_id))
        notify.notify(conn, r["employee_id"], "inquiry_cancelled", "أُلغيت المساءلة",
                      CATEGORIES.get(r["category"]), "/#inquiries", f"inquiry_cancelled:{inquiry_id}")
    return {"ok": True}


# ---------- لائحة الجزاءات (عرض وتعديل) ----------

def _rule_out(r) -> dict:
    return {**dict(r), "active": bool(r["active"]), "steps": [r["p1"], r["p2"], r["p3"], r["p4"]]}


@router.get("/api/violation-rules")
def list_rules(include_inactive: bool = False, me=Depends(require_staff)):
    with db.connect() as conn:
        sql = "SELECT * FROM violation_rules" + ("" if include_inactive else " WHERE active = 1") + " ORDER BY sort, id"
        rules = [_rule_out(r) for r in conn.execute(sql)]
        return {"rules": rules,
                "repeat_days": _setting(conn, "inquiry_repeat_days", REPEAT_DAYS_DEFAULT),
                "reply_workdays": _setting(conn, "inquiry_reply_workdays", REPLY_WORKDAYS_DEFAULT)}


@router.get("/api/violation-rules/preview")
def preview_rule(employee_id: int, rule_id: int, work_date: date, me=Depends(require_staff)):
    """قبل فتح المساءلة: كم مرة هذي، والجزاء حسب اللائحة."""
    with db.connect() as conn:
        _in_scope(conn, me, employee_id)
        rule = _rule(conn, rule_id)
        if rule is None:
            raise HTTPException(404, "البند غير موجود")
        n = occurrence(conn, employee_id, rule_id, "other", work_date)
        return {"occurrence": n, "suggested": rule_penalty(rule, n),
                "repeat_days": _setting(conn, "inquiry_repeat_days", REPEAT_DAYS_DEFAULT)}


class RuleIn(BaseModel):
    grp: str = Field(min_length=2, max_length=80)
    text: str = Field(min_length=3, max_length=600)
    p1: str = Field(min_length=1, max_length=200)
    p2: str = Field(default="", max_length=200)
    p3: str = Field(default="", max_length=200)
    p4: str = Field(default="", max_length=200)
    active: bool = True


@router.post("/api/admin/violation-rules")
def create_rule(body: RuleIn, me=Depends(require_hr)):
    with db.connect() as conn:
        sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM violation_rules").fetchone()[0]
        rid = conn.execute("INSERT INTO violation_rules (grp, text, p1, p2, p3, p4, active, sort) VALUES (?,?,?,?,?,?,?,?)",
                           (body.grp.strip(), body.text.strip(), body.p1.strip(), body.p2.strip(), body.p3.strip(),
                            body.p4.strip(), 1 if body.active else 0, sort)).lastrowid
        return _rule_out(conn.execute("SELECT * FROM violation_rules WHERE id = ?", (rid,)).fetchone())


@router.put("/api/admin/violation-rules/{rule_id}")
def update_rule(rule_id: int, body: RuleIn, me=Depends(require_hr)):
    with db.connect() as conn:
        if _rule(conn, rule_id) is None:
            raise HTTPException(404, "البند غير موجود")
        conn.execute("UPDATE violation_rules SET grp = ?, text = ?, p1 = ?, p2 = ?, p3 = ?, p4 = ?, active = ? WHERE id = ?",
                     (body.grp.strip(), body.text.strip(), body.p1.strip(), body.p2.strip(), body.p3.strip(),
                      body.p4.strip(), 1 if body.active else 0, rule_id))
        return _rule_out(conn.execute("SELECT * FROM violation_rules WHERE id = ?", (rule_id,)).fetchone())


class InquirySettingsIn(BaseModel):
    repeat_days: int = Field(ge=30, le=730)
    reply_workdays: int = Field(ge=1, le=15)


@router.put("/api/admin/inquiry-settings")
def inquiry_settings(body: InquirySettingsIn, me=Depends(require_hr)):
    with db.connect() as conn:
        db.set_setting(conn, "inquiry_repeat_days", body.repeat_days)
        db.set_setting(conn, "inquiry_reply_workdays", body.reply_workdays)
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
        raise HTTPException(403, "الرد على المساءلة يكون من جوالك، لا من جهاز البصمة")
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
                                   f"لم يرد {r['employee_name']} على المساءلة",
                                   f"{CATEGORIES.get(r['category'])} — انتهت مهلة الرد، ويمكنك اتخاذ القرار الآن",
                                   "/admin#inquiries", f"inquiry_no_reply:{r['id']}")
    return sent
