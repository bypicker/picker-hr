"""الغياب: إشعار الغياب، وخصم اليوم، والجزاء حسب اللائحة أو مبلغ ثابت أو بدون جزاء.

القواعد (كلها من الإعدادات):
- غياب بإشعار وبدون اعتماد إجازة: خصم يوم واحد، بدون جزاء.
- غياب بدون إشعار: أجر اليوم + الجزاء بحسب قرار المدير:
    regulation = الجزاء المتدرج من لائحة الجزاءات (بند absence_1: 50% ثم يوم ثم يومان …)
    fixed      = إجمالي ثابت (الافتراضي 1.5 يوم)
    none       = أجر اليوم فقط
- الإشعار من الموظف مقبول حتى مضي ساعة (قابلة للتعديل) على بداية الوردية؛
  ومن المدير أو الموارد البشرية في أي وقت.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import db
from .deps import current_session, require_admin, require_hr
from .workday import at

router = APIRouter()

MODES = {"regulation": "حسب اللائحة", "fixed": "مبلغ ثابت", "none": "بدون جزاء (أجر اليوم فقط)"}
REPEAT_DAYS = 180


def settings(conn) -> dict:
    v = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings WHERE key LIKE 'absence_%'")}
    mode = v.get("absence_default_mode", "regulation")
    return {"cutoff_minutes": int(float(v.get("absence_cutoff_minutes", "60"))),
            "fixed_total": float(v.get("absence_fixed_total", "1.5")),
            "default_mode": mode if mode in MODES else "regulation"}


def notices(conn, start: date, end: date) -> dict:
    return {(r["employee_id"], r["date"]): r for r in conn.execute(
        "SELECT * FROM absence_notices WHERE date BETWEEN ? AND ?", (start.isoformat(), end.isoformat()))}


def rulings(conn, start: date, end: date) -> dict:
    return {(r["employee_id"], r["date"]): r["mode"] for r in conn.execute(
        "SELECT * FROM absence_rulings WHERE date BETWEEN ? AND ?", (start.isoformat(), end.isoformat()))}


def regulation_penalty(conn, occurrence: int) -> float:
    """جزاء المرة رقم occurrence من بند الغياب في اللائحة، بالأيام (الجزاءات غير المالية = 0)."""
    from .inquiries import rule_penalty
    rule = conn.execute("SELECT * FROM violation_rules WHERE auto_key = 'absence_1' AND active = 1").fetchone()
    p = rule_penalty(rule, occurrence) if rule else None
    return float(p["days"]) if p and p["decision"] == "deduction" and p["days"] else 0.0


def day_charge(conn, cfg: dict, has_notice: bool, mode: str | None, occurrence: int) -> dict:
    """خصم يوم غياب واحد. occurrence = رقم الغياب بدون إشعار (1 للأول)."""
    if has_notice:
        return {"notice": True, "mode": None, "penalty_days": 0.0, "deduction_days": 1.0,
                "label": "غياب بإشعار: خصم يوم"}
    mode = mode or cfg["default_mode"]
    if mode == "none":
        pen = 0.0
    elif mode == "fixed":
        pen = max(cfg["fixed_total"] - 1, 0.0)
    else:
        pen = regulation_penalty(conn, occurrence)
    total = round(1.0 + pen, 2)
    return {"notice": False, "mode": mode, "penalty_days": round(pen, 2), "deduction_days": total,
            "label": f"غياب بدون إشعار ({MODES[mode]}): خصم {total:g} يوم"}


def notice_deadline(shift_start: str | None, d: date, cfg: dict) -> datetime | None:
    return at(d, shift_start) + timedelta(minutes=cfg["cutoff_minutes"]) if shift_start else None


# ---------- واجهات ----------

class NoticeIn(BaseModel):
    date: date
    note: str | None = Field(default=None, max_length=300)


class StaffNoticeIn(NoticeIn):
    employee_id: int


class RulingIn(BaseModel):
    employee_id: int
    date: date
    mode: Literal["regulation", "fixed", "none"]


def _shift_start(conn, emp) -> str | None:
    row = None
    if emp["shift_id"]:
        row = conn.execute("SELECT start_time FROM shifts WHERE id = ?", (emp["shift_id"],)).fetchone()
    if row is None:
        row = conn.execute("SELECT start_time FROM shifts WHERE is_default = 1 AND active = 1").fetchone()
    return row["start_time"] if row else None


def _in_scope(conn, me, emp_id: int) -> dict:
    from .report import visible_ids
    ids = visible_ids(conn, me)
    emp = conn.execute("SELECT * FROM employees WHERE id = ? AND active = 1", (emp_id,)).fetchone()
    if emp is None or (ids is not None and emp_id not in ids):
        raise HTTPException(404, "الموظف غير موجود ضمن نطاقك")
    return emp


def _save(conn, emp_id: int, d: date, note, source: str, by: int) -> None:
    conn.execute(
        "INSERT INTO absence_notices (employee_id, date, note, source, recorded_by, created_at) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(employee_id, date) DO UPDATE SET note = excluded.note",
        (emp_id, d.isoformat(), note, source, by, db.utcnow().isoformat()))


@router.get("/api/absence/settings")
def get_settings(emp=Depends(current_session)):
    with db.connect() as conn:
        return {**settings(conn), "modes": MODES}


@router.post("/api/my/absence-notices")
def employee_notice(body: NoticeIn, emp=Depends(current_session)):
    """الموظف يبلّغ بغيابه: اليوم (حتى مضي الساعة على بداية الدوام) أو أيام قادمة."""
    with db.connect() as conn:
        now = db.utcnow()
        today = db.local_date(now)
        if body.date < today:
            raise HTTPException(422, "لا يمكن الإبلاغ عن يوم مضى. تواصل مع مديرك ليسجّل الإشعار.")
        if body.date > today + timedelta(days=30):
            raise HTTPException(422, "الإبلاغ المسبق لا يتجاوز 30 يوماً")
        if body.date == today:
            cfg = settings(conn)
            dl = notice_deadline(_shift_start(conn, emp), today, cfg)
            if dl and now > dl:
                raise HTTPException(422, f"انتهت مهلة الإبلاغ (حتى {cfg['cutoff_minutes']} دقيقة بعد بداية الدوام). "
                                         "تواصل مع مديرك ليسجّل الإشعار.")
        _save(conn, emp["id"], body.date, body.note, "employee", emp["id"])
        from .notify import managers_of, notify_many
        notify_many(conn, managers_of(conn, emp), "absence_notice", f"إشعار غياب: {emp['name']}",
                    f"{body.date.isoformat()}" + (f" — {body.note}" if body.note else ""), "/admin")
    return {"ok": True}


@router.post("/api/admin/absence-notices")
def staff_notice(body: StaffNoticeIn, me=Depends(require_admin)):
    """المدير أو الموارد البشرية يسجّلان إشعار غياب بالنيابة (في أي وقت)."""
    with db.connect() as conn:
        emp = _in_scope(conn, me, body.employee_id)
        _save(conn, emp["id"], body.date, body.note, "staff", me["id"])
    return {"ok": True}


@router.delete("/api/admin/absence-notices")
def remove_notice(employee_id: int, date: date, me=Depends(require_admin)):
    with db.connect() as conn:
        _in_scope(conn, me, employee_id)
        conn.execute("DELETE FROM absence_notices WHERE employee_id = ? AND date = ?", (employee_id, date.isoformat()))
    return {"ok": True}


@router.put("/api/admin/absence-rulings")
def set_ruling(body: RulingIn, me=Depends(require_admin)):
    """المدير يختار طريقة جزاء الغياب بدون إشعار: اللائحة | ثابت | أجر اليوم فقط."""
    with db.connect() as conn:
        emp = _in_scope(conn, me, body.employee_id)
        if emp["id"] == me["id"]:
            raise HTTPException(403, "لا يمكنك تحديد جزاء غيابك")
        conn.execute(
            "INSERT INTO absence_rulings (employee_id, date, mode, decided_by, decided_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(employee_id, date) DO UPDATE SET mode = excluded.mode, decided_by = excluded.decided_by,"
            " decided_at = excluded.decided_at",
            (emp["id"], body.date.isoformat(), body.mode, me["id"], db.utcnow().isoformat()))
    return {"ok": True}


class AbsenceSettingsIn(BaseModel):
    cutoff_minutes: int = Field(ge=0, le=480)
    fixed_total: float = Field(ge=1, le=10)
    default_mode: Literal["regulation", "fixed", "none"]


@router.put("/api/admin/absence-settings")
def put_settings(body: AbsenceSettingsIn, me=Depends(require_hr)):
    with db.connect() as conn:
        db.set_setting(conn, "absence_cutoff_minutes", body.cutoff_minutes)
        db.set_setting(conn, "absence_fixed_total", body.fixed_total)
        db.set_setting(conn, "absence_default_mode", body.default_mode)
    return {"ok": True}
