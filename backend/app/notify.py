"""الإشعارات: داخل النظام (الجرس) + إيميل اختياري + فحوصات تلقائية دورية.

- notify(...)         يضيف إشعار لموظف (ويرسل إيميل إذا مفعّل). dedupe_key يمنع التكرار.
- run_checks(now)     الفحوصات الدورية: ما بصم حضور، تجاوز البريك، نسيان الانصراف.
- approvers_for(...)  من يعتمد طلبات موظف: مديره (حسب النطاق) + الموارد البشرية.
"""
from __future__ import annotations

import logging
import smtplib
import sqlite3
import threading
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Iterable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import config, db
from .attendance import summarize
from .deps import current_session
from .workday import at, day_requirements, load_context

log = logging.getLogger("picker.notify")
router = APIRouter()


# ======================================================
# الإرسال
# ======================================================

def notify(conn, employee_id: int, kind: str, title: str, body: str | None = None,
           link: str | None = None, dedupe_key: str | None = None) -> int | None:
    """يضيف إشعار. يرجع رقمه، أو None إذا كان مكرراً."""
    try:
        nid = conn.execute(
            "INSERT INTO notifications (employee_id, kind, title, body, link, dedupe_key, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (employee_id, kind, title, body, link, dedupe_key, db.utcnow().isoformat()),
        ).lastrowid
    except sqlite3.IntegrityError:
        return None  # سبق إرساله
    if config.EMAIL_ENABLED:
        emp = conn.execute("SELECT name, email, active FROM employees WHERE id = ?", (employee_id,)).fetchone()
        if emp and emp["active"] and emp["email"]:
            threading.Thread(target=_send_email, args=(nid, emp["email"], emp["name"], title, body, link),
                             daemon=True).start()
    return nid


def notify_many(conn, employee_ids: Iterable[int], kind: str, title: str, body: str | None = None,
                link: str | None = None, dedupe_prefix: str | None = None) -> int:
    sent = 0
    for eid in set(employee_ids):
        key = f"{dedupe_prefix}:{eid}" if dedupe_prefix else None
        sent += 1 if notify(conn, eid, kind, title, body, link, key) else 0
    return sent


def _send_email(nid: int, to: str, name: str, title: str, body: str | None, link: str | None) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"بيكر · {title}"
    msg["From"] = config.SMTP_FROM
    msg["To"] = to
    url = f"{config.PUBLIC_URL}{link}" if (config.PUBLIC_URL and link) else ""
    text = f"مرحباً {name}،\n\n{title}\n{body or ''}\n\n{url}\n\n— نظام الموارد البشرية · بيكر"
    msg.set_content(text)
    html_body = (body or "").replace("&", "&amp;").replace("<", "&lt;")
    btn = (f'<p><a href="{url}" style="background:#0C527F;color:#fff;padding:10px 18px;border-radius:999px;'
           f'text-decoration:none;display:inline-block">فتح النظام</a></p>') if url else ""
    msg.add_alternative(
        f'<div dir="rtl" style="font-family:Tahoma,Arial,sans-serif;color:#000;background:#F4EFE8;padding:24px">'
        f'<div style="background:#fff;border-radius:16px;padding:24px;max-width:520px">'
        f'<p style="color:#0C527F;font-weight:bold;font-size:18px;margin:0 0 8px">{title}</p>'
        f'<p>{html_body}</p>{btn}<p style="color:#666;font-size:13px">نظام الموارد البشرية · بيكر</p></div></div>',
        subtype="html")
    try:
        cls = smtplib.SMTP_SSL if config.SMTP_SSL else smtplib.SMTP
        with cls(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            if not config.SMTP_SSL:
                s.starttls()
            if config.SMTP_USER:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)
        with db.connect() as conn:
            conn.execute("UPDATE notifications SET emailed_at = ? WHERE id = ?", (db.utcnow().isoformat(), nid))
    except Exception:
        log.exception("email failed for notification %s", nid)


# ======================================================
# من يستلم
# ======================================================

APPROVER_ROLES = ("manager", "hr", "hr_specialist", "supervisor")


def direct_manager(conn, employee_id: int):
    """المدير المباشر (لو موجود وفعّال)."""
    return conn.execute(
        "SELECT m.* FROM employees e JOIN employees m ON m.id = e.manager_id"
        " WHERE e.id = ? AND m.active = 1 AND m.id != e.id", (employee_id,)).fetchone()


def hr_managers(conn, exclude: int | None = None) -> list[int]:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM employees WHERE active = 1 AND role = 'hr' AND id != ?", (exclude or -1,))]


def approvers_for(conn, employee_id: int) -> list[int]:
    """من يوصله طلب الموظف: مديره المباشر + مدير الموارد البشرية — بدون الموظف نفسه."""
    out = []
    m = direct_manager(conn, employee_id)
    if m is not None:
        out.append(m["id"])
    out += [h for h in hr_managers(conn, exclude=employee_id) if h not in out]
    return out


def managers_of(conn, employee) -> list[int]:
    """للتنبيهات اليومية (ما بصم، طوّل خارج الصالة): المدير المباشر + قادة فريق الصالة،
    وإذا ما فيه أحد تروح لمدير الموارد البشرية."""
    out = []
    m = direct_manager(conn, employee["id"])
    if m is not None:
        out.append(m["id"])
    for r in conn.execute("SELECT id FROM employees WHERE active = 1 AND role = 'supervisor' AND id != ?"
                          " AND (scope = 'all' OR COALESCE(department, '') = ?)",
                          (employee["id"], employee["department"] or "")):
        if r["id"] not in out:
            out.append(r["id"])
    return out or hr_managers(conn, exclude=employee["id"])


# ======================================================
# الفحوصات الدورية
# ======================================================

def _fmt(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    return f"{h} س {m} د" if h and m else (f"{h} ساعة" if h else f"{m} دقيقة")


def run_checks(now: datetime | None = None) -> dict:
    """تُشغّل كل دقيقة. آمنة للتكرار بفضل dedupe_key."""
    now = now or db.utcnow()
    today = db.local_date(now)
    stats = {"absent": 0, "absent_digest": 0, "break_over": 0, "forgot_checkout": 0, "exit_overdue": 0,
             "inquiry_no_reply": 0}
    with db.connect() as conn:
        rules = db.get_rules(conn)
        n = rules["notify"]
        ctx = load_context(conn, today - timedelta(days=1), today)
        employees = conn.execute(
            "SELECT * FROM employees WHERE active = 1 AND (hire_date IS NULL OR hire_date <= ?)",
            (today.isoformat(),)).fetchall()

        digest: dict[tuple[int, int], list[str]] = {}   # (manager, shift) -> أسماء
        for emp in employees:
            state, last = db.current_state(conn, emp["id"])

            # 1) ما بصم حضور
            if n["absent"]:
                shift = ctx.shift_for(emp)
                req = day_requirements(emp, today, ctx)
                if shift and req["workday"] and not req["leave"]:
                    start = at(today, shift["start_time"])
                    for p in req["perms"]:     # استئذان أول الدوام يأخّر التنبيه
                        if p["from_time"] <= shift["start_time"] < p["to_time"]:
                            start = max(start, at(today, p["to_time"]))
                    alert_at = start + timedelta(minutes=shift["grace_minutes"] + n["absent_after_minutes"])
                    has_today = conn.execute("SELECT 1 FROM attendance_events WHERE employee_id = ? AND work_date = ?",
                                             (emp["id"], today.isoformat())).fetchone()
                    if alert_at <= now < start + timedelta(hours=12) and not has_today and state == "off":
                        if notify(conn, emp["id"], "absent", "لم تسجّل حضورك اليوم",
                                  f"يبدأ دوامك الساعة {shift['start_time']}. إذا كان لديك ظرف، فقدّم طلب إجازة أو استئذان.",
                                  "/", f"absent:{emp['id']}:{today}"):
                            stats["absent"] += 1
                        for mgr in managers_of(conn, emp):
                            digest.setdefault((mgr, shift["id"]), []).append(emp["name"])

            if state == "off" or last is None:
                continue
            events = db.day_events(conn, emp["id"], last.work_date)
            day_req = day_requirements(emp, last.work_date, ctx) if last.work_date >= today - timedelta(days=1) else None
            required = day_req["required"] if day_req else rules["required_seconds"]
            s = summarize(events, now, required, rules["break_limit_seconds"])

            # 2) تجاوز البريك
            if n["break_over"] and state == "on_break" and s["break_over_seconds"] > 0:
                if notify(conn, emp["id"], "break_over", "تجاوزت الحد المسموح للاستراحة",
                          f"الحد المسموح {_fmt(rules['break_limit_seconds'] // 60)} في اليوم. سجّل العودة من الاستراحة.",
                          "/", f"break_over:{emp['id']}:{last.work_date}"):
                    stats["break_over"] += 1

            # 3) نسيان الانصراف: ما زال داخل بعد اكتمال الساعات + البريك + المهلة
            if n["forgot_checkout"] and s["first_check_in"]:
                limit = s["first_check_in"] + timedelta(seconds=required + rules["break_limit_seconds"]) \
                    + timedelta(hours=n["forgot_after_hours"])
                if now >= limit:
                    if notify(conn, emp["id"], "forgot_checkout", "نسيت تسجيل الانصراف؟",
                              f"سجّلت حضورك الساعة {s['first_check_in'].astimezone(config.TIMEZONE):%H:%M} وما زلت مسجّلاً داخل الدوام."
                              " إذا كنت قد انصرفت، فسجّل الانصراف أو أبلغ مديرك لتصحيح الوقت.",
                              "/", f"forgot:{emp['id']}:{last.work_date}"):
                        stats["forgot_checkout"] += 1

        # 4) خروج طويل من الصالة (حسب وقت التنبيه لكل سبب) — للموظف ولمديره
        from .hall import overdue_exits
        names = {r["id"]: r["name"] for r in employees}
        for x in overdue_exits(conn, now):
            emp_row = next((e for e in employees if e["id"] == x["employee_id"]), None)
            if emp_row is None:
                continue
            key = f"exit_overdue:{x['event_id']}"
            if notify(conn, x["employee_id"], "exit_overdue", f"تجاوزت الوقت المسموح خارج الصالة ({x['reason']})",
                      f"مضى على خروجك {_fmt(x['minutes'])} والمسموح {_fmt(x['alert_minutes'])}. سجّل عودتك فور رجوعك.",
                      "/", key):
                stats["exit_overdue"] = stats.get("exit_overdue", 0) + 1
                notify_many(conn, managers_of(conn, emp_row), "exit_overdue",
                            f"{names[x['employee_id']]} خارج الصالة منذ {_fmt(x['minutes'])}",
                            f"السبب: {x['reason']} · المسموح {_fmt(x['alert_minutes'])}", "/admin#hall", key)

        # ملخص المدير: مرة وحدة لكل وردية في اليوم
        for (mgr, shift_id), names in digest.items():
            shown = "، ".join(names[:8]) + (f" و{len(names) - 8} آخرون" if len(names) > 8 else "")
            title = f"{names[0]} لم يسجل حضوره بعد" if len(names) == 1 else (
                "موظفان لم يسجّلا حضورهما بعد" if len(names) == 2 else f"{len(names)} موظفين لم يسجلوا حضورهم بعد"
                if len(names) <= 10 else f"{len(names)} موظفاً لم يسجلوا حضورهم بعد")
            if notify(conn, mgr, "absent_digest", title,
                      shown if len(names) > 1 else "يمكنك المتابعة من لوحة الحضور", "/admin",
                      f"absent_digest:{mgr}:{today}:{shift_id}"):
                stats["absent_digest"] += 1

        # مساءلات انتهت مهلة الرد عليها
        from .inquiries import check_overdue_replies
        stats["inquiry_no_reply"] = check_overdue_replies(conn, now)
    return stats


# ======================================================
# الواجهة البرمجية
# ======================================================

def _no_kiosk(emp):
    if emp["session_device_id"] is not None:
        raise HTTPException(403, "الإشعارات متاحة من صفحة الموظف وليس من جهاز المصنع")


@router.get("/api/notifications")
def my_notifications(emp=Depends(current_session)):
    _no_kiosk(emp)
    with db.connect() as conn:
        rows = conn.execute("SELECT id, kind, title, body, link, created_at, read_at FROM notifications"
                            " WHERE employee_id = ? ORDER BY created_at DESC, id DESC LIMIT 30", (emp["id"],)).fetchall()
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE employee_id = ? AND read_at IS NULL",
                              (emp["id"],)).fetchone()[0]
    return {"unread": unread, "items": [dict(r) for r in rows]}


class ReadIn(BaseModel):
    ids: list[int] | None = None   # فارغ = الكل


@router.post("/api/notifications/read")
def mark_read(body: ReadIn, emp=Depends(current_session)):
    _no_kiosk(emp)
    now = db.utcnow().isoformat()
    with db.connect() as conn:
        if body.ids:
            marks = ",".join("?" * len(body.ids))
            conn.execute(f"UPDATE notifications SET read_at = ? WHERE employee_id = ? AND read_at IS NULL"
                         f" AND id IN ({marks})", (now, emp["id"], *body.ids))
        else:
            conn.execute("UPDATE notifications SET read_at = ? WHERE employee_id = ? AND read_at IS NULL",
                         (now, emp["id"]))
    return {"ok": True}


# ======================================================
# المُجدوِل
# ======================================================

async def scheduler_loop(interval: int = 60):
    import asyncio
    while True:
        try:
            await asyncio.to_thread(run_checks)
        except Exception:
            log.exception("notification checks failed")
        await asyncio.sleep(interval)

