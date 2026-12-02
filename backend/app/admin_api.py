"""إدارة النظام من لوحة التحكم (الموارد البشرية فقط):
الموظفين، قواعد الدوام، الورديات، مواقع العمل، أجهزة البصمة."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from urllib.parse import urlsplit
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import config, db, leaves, odoo_sync
from .balances import LeaveCalendar, balance
from .deps import require_hr

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_hr)])

HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


def _get(conn, table: str, item_id: int):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "العنصر غير موجود")
    return row


def _odoo(fn):
    """عملية على أودو؛ لو فشلت نرجع خطأ واضح ولا نحفظ شي في المنصة."""
    try:
        return fn()
    except odoo_sync.OdooError as exc:
        raise HTTPException(502, f"رفض أودو الحفظ: {exc}")


def _update(conn, table: str, item_id: int, values: dict) -> None:
    if values:
        cols = ", ".join(f"{k} = ?" for k in values)
        conn.execute(f"UPDATE {table} SET {cols} WHERE id = ?", (*values.values(), item_id))


# ---------- كل الإعدادات دفعة وحدة ----------

@router.get("/settings")
def get_settings():
    with db.connect() as conn:
        return {
            "rules": db.get_rules(conn),
            "email_enabled": config.EMAIL_ENABLED,
            "shifts": [dict(r) for r in conn.execute("SELECT * FROM shifts WHERE active = 1 ORDER BY start_time")],
            "locations": [dict(r) for r in conn.execute("SELECT * FROM work_locations WHERE active = 1 ORDER BY id")],
            "devices": [dict(r) | {"token_hash": None} for r in conn.execute(
                "SELECT d.*, l.name AS location_name FROM devices d"
                " LEFT JOIN work_locations l ON l.id = d.location_id ORDER BY d.active DESC, d.id")],
            "holidays": [dict(r) for r in conn.execute(
                "SELECT * FROM holidays WHERE date >= ? ORDER BY date",
                ((db.local_date(db.utcnow()) - timedelta(days=60)).isoformat(),))],
            "departments": [r[0] for r in conn.execute(
                "SELECT DISTINCT department FROM employees WHERE department IS NOT NULL AND department != ''"
                " ORDER BY department")],
        }


# ---------- قواعد الدوام ----------

class RulesIn(BaseModel):
    required_hours: float = Field(ge=1, le=24)
    break_limit_minutes: int = Field(ge=0, le=240)
    work_days: list[int] = Field(min_length=1, max_length=7)  # الاثنين=0 … الأحد=6
    annual_leave_days: float = Field(default=21, ge=0, le=90)
    leave_count_mode: Literal["workdays", "calendar"] = "workdays"


class NotifyIn(BaseModel):
    requests: bool = True
    absent: bool = True
    absent_after_minutes: int = Field(default=30, ge=5, le=240)
    break_over: bool = True
    forgot_checkout: bool = True
    forgot_after_hours: float = Field(default=2, ge=0.5, le=12)


@router.put("/rules")
def put_rules(body: RulesIn):
    if any(d < 0 or d > 6 for d in body.work_days):
        raise HTTPException(422, "أيام الأسبوع غير صحيحة")
    with db.connect() as conn:
        db.set_setting(conn, "required_hours", body.required_hours)
        db.set_setting(conn, "break_limit_minutes", body.break_limit_minutes)
        db.set_setting(conn, "work_days", ",".join(str(d) for d in sorted(set(body.work_days))))
        db.set_setting(conn, "annual_leave_days", body.annual_leave_days)
        db.set_setting(conn, "leave_count_mode", body.leave_count_mode)
        return db.get_rules(conn)


@router.put("/notifications")
def put_notify(body: NotifyIn):
    with db.connect() as conn:
        for key, val in (("notify_requests", body.requests), ("notify_absent", body.absent),
                         ("notify_break_over", body.break_over), ("notify_forgot_checkout", body.forgot_checkout)):
            db.set_setting(conn, key, "1" if val else "0")
        db.set_setting(conn, "notify_absent_after", body.absent_after_minutes)
        db.set_setting(conn, "notify_forgot_after", body.forgot_after_hours)
        return db.get_rules(conn)["notify"]


# ---------- العطل الرسمية ----------

class HolidayIn(BaseModel):
    date: date
    name: str = Field(min_length=1, max_length=80)
    days: int = Field(default=1, ge=1, le=30)   # عيد الفطر مثلاً عدة أيام


@router.post("/holidays")
def create_holidays(body: HolidayIn):
    with db.connect() as conn:
        odoo_id = _odoo(lambda: odoo_sync.push_holiday(conn, body.name.strip(), body.date, body.days))
        added = 0
        for i in range(body.days):
            d = (body.date + timedelta(days=i)).isoformat()
            added += conn.execute("INSERT OR IGNORE INTO holidays (date, name, source, odoo_id) VALUES (?,?,?,?)",
                                  (d, body.name.strip(), "odoo" if odoo_id else "local", odoo_id)).rowcount
    return {"added": added}


@router.delete("/holidays/{holiday_id}")
def delete_holiday(holiday_id: int):
    with db.connect() as conn:
        h = _get(conn, "holidays", holiday_id)
        if h["odoo_id"]:   # العطلة في أودو سجل واحد لكل أيامها
            _odoo(lambda: odoo_sync.delete_holiday(conn, h["odoo_id"]))
            conn.execute("DELETE FROM holidays WHERE odoo_id = ?", (h["odoo_id"],))
        conn.execute("DELETE FROM holidays WHERE id = ?", (holiday_id,))
    return {"ok": True}


# ---------- الورديات ----------

class ShiftIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    start_time: str = Field(pattern=HHMM)
    grace_minutes: int = Field(ge=0, le=180)
    is_default: bool = False


def _set_default(conn, shift_id: int) -> None:
    conn.execute("UPDATE shifts SET is_default = (id = ?)", (shift_id,))


@router.post("/shifts")
def create_shift(body: ShiftIn):
    with db.connect() as conn:
        sid = conn.execute("INSERT INTO shifts (name, start_time, grace_minutes) VALUES (?,?,?)",
                           (body.name, body.start_time, body.grace_minutes)).lastrowid
        if body.is_default:
            _set_default(conn, sid)
        return dict(_get(conn, "shifts", sid))


@router.put("/shifts/{shift_id}")
def update_shift(shift_id: int, body: ShiftIn):
    with db.connect() as conn:
        _get(conn, "shifts", shift_id)
        _update(conn, "shifts", shift_id, body.model_dump(exclude={"is_default"}))
        if body.is_default:
            _set_default(conn, shift_id)
        return dict(_get(conn, "shifts", shift_id))


@router.delete("/shifts/{shift_id}")
def delete_shift(shift_id: int):
    with db.connect() as conn:
        if _get(conn, "shifts", shift_id)["is_default"]:
            raise HTTPException(400, "لا يمكن حذف الوردية الافتراضية — اختر وردية افتراضية غيرها أولاً")
        conn.execute("UPDATE shifts SET active = 0 WHERE id = ?", (shift_id,))
        conn.execute("UPDATE employees SET shift_id = NULL WHERE shift_id = ?", (shift_id,))  # يرجعون للافتراضية
    return {"ok": True}


# ---------- مواقع العمل ----------

class LocationIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    radius_m: float = Field(ge=20, le=5000)


@router.post("/locations")
def create_location(body: LocationIn):
    with db.connect() as conn:
        lid = db.create_location(conn, body.name, body.lat, body.lng, body.radius_m)
        return dict(_get(conn, "work_locations", lid))


@router.put("/locations/{location_id}")
def update_location(location_id: int, body: LocationIn):
    with db.connect() as conn:
        _get(conn, "work_locations", location_id)
        _update(conn, "work_locations", location_id, body.model_dump())
        return dict(_get(conn, "work_locations", location_id))


@router.delete("/locations/{location_id}")
def delete_location(location_id: int):
    with db.connect() as conn:
        _get(conn, "work_locations", location_id)
        conn.execute("UPDATE work_locations SET active = 0 WHERE id = ?", (location_id,))
    return {"ok": True}


# ---------- أجهزة البصمة ----------

class DeviceIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    location_id: int | None = None
    active: bool = True


@router.post("/devices")
def create_device(body: DeviceIn):
    with db.connect() as conn:
        if body.location_id:
            _get(conn, "work_locations", body.location_id)
        did, token = db.create_device(conn, body.name, body.location_id)
        return {"id": did, "setup_token": token}


@router.put("/devices/{device_id}")
def update_device(device_id: int, body: DeviceIn):
    with db.connect() as conn:
        _get(conn, "devices", device_id)
        _update(conn, "devices", device_id, {"name": body.name, "location_id": body.location_id,
                                             "active": 1 if body.active else 0})
        if not body.active:
            conn.execute("DELETE FROM sessions WHERE device_id = ?", (device_id,))
    return {"ok": True}


@router.post("/devices/{device_id}/reset")
def reset_device(device_id: int):
    """رمز إعداد جديد — الجهاز القديم يتوقف فوراً."""
    with db.connect() as conn:
        _get(conn, "devices", device_id)
        token = db.reset_device_token(conn, device_id)
        conn.execute("UPDATE devices SET active = 1 WHERE id = ?", (device_id,))
        conn.execute("DELETE FROM sessions WHERE device_id = ?", (device_id,))
    return {"id": device_id, "setup_token": token}


# ---------- الموظفين ----------

EMP_FIELDS = ("id, code, name, job_title, department, role, allow_mobile, scope, shift_id,"
              " hire_date, annual_leave_days, email, mobile, manager_id, job_level, assignment_enabled, field_staff, odoo_employee_id, active")


class EmployeeIn(BaseModel):
    code: str = Field(min_length=1, max_length=32, pattern=r"^\d+$")
    name: str = Field(min_length=1, max_length=80)
    job_title: str | None = Field(default=None, max_length=80)
    department: str | None = Field(default=None, max_length=80)
    role: Literal["employee", "supervisor", "manager", "hr_specialist", "hr"] = "employee"
    allow_mobile: bool = True
    scope: Literal["department", "all"] = "department"
    shift_id: int | None = None
    hire_date: date | None = None
    annual_leave_days: float | None = Field(default=None, ge=0, le=90)   # فارغ = الافتراضي
    email: str | None = Field(default=None, max_length=120, pattern=r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$")
    mobile: str | None = Field(default=None, max_length=20, pattern=r"^$|^\+?[\d\s-]{7,20}$")
    manager_id: int | None = None        # المدير المباشر
    job_level: str | None = Field(default=None, max_length=40)   # مستوى الانتداب
    assignment_enabled: bool = False      # يحق له طلب انتداب
    field_staff: bool = False             # موظف ميدان: بصمة من أي مكان مع حفظ الموقع
    location_ids: list[int] | None = None  # مواقع البصمة المحددة. None = بدون تغيير، [] = كل المواقع
    leave_privileges: list[str] | None = None   # أنواع إجازات الامتياز (مثل الاضطرارية). None = بدون تغيير
    odoo_employee_id: int | None = None
    active: bool = True
    pin: str | None = Field(default=None, pattern=r"^\d{4,12}$")  # إجباري عند الإضافة فقط


def _emp_out(r) -> dict:
    d = dict(r)
    d["allow_mobile"], d["active"] = bool(d["allow_mobile"]), bool(d["active"])
    d["assignment_enabled"] = bool(d.get("assignment_enabled"))
    d["field_staff"] = bool(d.get("field_staff"))
    return d


@router.get("/employees")
def list_employees():
    with db.connect() as conn:
        cal = LeaveCalendar(conn)
        year = db.local_date(db.utcnow()).year
        out = []
        for r in conn.execute("SELECT * FROM employees ORDER BY active DESC, code").fetchall():
            row = _emp_out(conn.execute(f"SELECT {EMP_FIELDS} FROM employees WHERE id = ?", (r["id"],)).fetchone())
            b = balance(conn, r, year, cal)
            row["annual_balance"] = {"remaining": b["remaining"], "total": b["total"], "pending": b["pending"]}
            row["leave_privileges"] = sorted(leaves.privileges(conn, r["id"]))
            row["location_ids"] = _location_ids(conn, r["id"])
            out.append(row)
        return out


@router.get("/employees/{employee_id}/balance")
def employee_balance(employee_id: int, year: int | None = None):
    with db.connect() as conn:
        emp = _get(conn, "employees", employee_id)
        year = year or db.local_date(db.utcnow()).year
        adjustments = [dict(r) for r in conn.execute(
            "SELECT a.*, e.name AS created_by_name FROM leave_adjustments a"
            " LEFT JOIN employees e ON e.id = a.created_by WHERE a.employee_id = ? AND a.year = ?"
            " ORDER BY a.created_at DESC", (employee_id, year))]
        return {**balance(conn, emp, year), "adjustment_items": adjustments}


class AdjustmentIn(BaseModel):
    year: int = Field(ge=2000, le=2100)
    days: float = Field(ge=-90, le=90)
    note: str = Field(min_length=2, max_length=200)


@router.post("/employees/{employee_id}/adjustments")
def add_adjustment(employee_id: int, body: AdjustmentIn, me=Depends(require_hr)):
    if body.days == 0:
        raise HTTPException(422, "لا يمكن أن يكون عدد الأيام صفراً")
    if body.days * 2 != int(body.days * 2):
        raise HTTPException(422, "يجب أن يكون عدد الأيام أياماً كاملة أو أنصاف أيام")
    with db.connect() as conn:
        _get(conn, "employees", employee_id)
        conn.execute("INSERT INTO leave_adjustments (employee_id, year, days, note, created_by, created_at)"
                     " VALUES (?,?,?,?,?,?)", (employee_id, body.year, body.days, body.note.strip(), me["id"],
                                               db.utcnow().isoformat()))
    return employee_balance(employee_id, body.year)


def _location_ids(conn, employee_id: int) -> list[int]:
    return sorted(r["location_id"] for r in conn.execute(
        "SELECT location_id FROM employee_locations WHERE employee_id = ?", (employee_id,)))


def _set_locations(conn, employee_id: int, ids: list[int]) -> None:
    valid = {r["id"] for r in conn.execute("SELECT id FROM work_locations")}
    conn.execute("DELETE FROM employee_locations WHERE employee_id = ?", (employee_id,))
    conn.executemany("INSERT INTO employee_locations (employee_id, location_id) VALUES (?,?)",
                     [(employee_id, i) for i in set(ids) if i in valid])


def _check_manager(conn, employee_id: int | None, manager_id: int | None) -> None:
    """المدير المباشر موجود، ومو الموظف نفسه، وما يصير تسلسل دائري (أ مدير ب، وب مدير أ)."""
    if manager_id is None:
        return
    if manager_id == employee_id:
        raise HTTPException(422, "لا يمكن أن يكون الموظف مديراً لنفسه")
    if conn.execute("SELECT 1 FROM employees WHERE id = ?", (manager_id,)).fetchone() is None:
        raise HTTPException(422, "المدير المباشر غير موجود")
    if employee_id is not None:
        from .report import subordinates
        if manager_id in subordinates(conn, employee_id):
            raise HTTPException(422, "لا يمكن اختيار مدير يتبع هذا الموظف (تسلسل دائري)")


def _guard_roles(me, body: "EmployeeIn", current=None) -> None:
    """الأخصائي ما يقدر يعطي صلاحية مدير الموارد البشرية لأحد (ولا لنفسه)، ولا يعدّل حساب المدير."""
    if me["role"] == "hr":
        return
    if body.role == "hr":
        raise HTTPException(403, "صلاحية مدير الموارد البشرية يمنحها مدير الموارد البشرية فقط")
    if current is not None and current["role"] == "hr":
        raise HTTPException(403, "حساب مدير الموارد البشرية لا يعدّله إلا مدير الموارد البشرية")


@router.post("/employees")
def create_employee(body: EmployeeIn, me=Depends(require_hr)):
    _guard_roles(me, body)
    if not body.pin:
        raise HTTPException(422, "الرمز السري مطلوب (4 أرقام على الأقل)")
    with db.connect() as conn:
        if body.shift_id:
            _get(conn, "shifts", body.shift_id)
        conn.execute("BEGIN IMMEDIATE")
        try:
            eid = db.create_employee(
                conn, body.code, body.name.strip(), body.pin, body.job_title or None, body.odoo_employee_id,
                department=(body.department or "").strip() or None, role=body.role,
                allow_mobile=body.allow_mobile, scope=body.scope, shift_id=body.shift_id)
            _check_manager(conn, eid, body.manager_id)
            if body.leave_privileges is not None:
                leaves.set_privileges(conn, eid, body.leave_privileges)
            if body.location_ids is not None:
                _set_locations(conn, eid, body.location_ids)
            conn.execute("UPDATE employees SET field_staff = ? WHERE id = ?", (1 if body.field_staff else 0, eid))
            conn.execute("UPDATE employees SET hire_date = ?, annual_leave_days = ?, email = ?, mobile = ?,"
                         " manager_id = ?, job_level = ?, assignment_enabled = ?, must_change_pin = 1 WHERE id = ?",
                         (body.hire_date.isoformat() if body.hire_date else None, body.annual_leave_days,
                          (body.email or "").strip() or None, (body.mobile or "").strip() or None,
                          body.manager_id, (body.job_level or None), 1 if body.assignment_enabled else 0, eid))
            _odoo(lambda: odoo_sync.push_employee(conn, eid, body.pin))   # أودو أولاً، وإلا نلغي
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            raise HTTPException(409, f"الرقم الوظيفي {body.code} مستخدم لموظف آخر")
        except HTTPException:
            conn.execute("ROLLBACK")
            raise
        return _emp_out(conn.execute(f"SELECT {EMP_FIELDS} FROM employees WHERE id = ?", (eid,)).fetchone()) \
            | {"leave_privileges": sorted(leaves.privileges(conn, eid)), "location_ids": _location_ids(conn, eid)}


@router.put("/employees/{employee_id}")
def update_employee(employee_id: int, body: EmployeeIn, me=Depends(require_hr)):
    if employee_id == me["id"] and (body.role != me["role"] or not body.active):
        raise HTTPException(400, "لا يمكنك تغيير صلاحيتك أو إيقاف حسابك بنفسك")
    with db.connect() as conn:
        _guard_roles(me, body, _get(conn, "employees", employee_id))
        if body.shift_id:
            _get(conn, "shifts", body.shift_id)
        values = body.model_dump(exclude={"pin", "leave_privileges", "location_ids"})
        values["name"] = values["name"].strip()
        values["department"] = (values["department"] or "").strip() or None
        values["allow_mobile"] = 1 if body.allow_mobile else 0
        values["active"] = 1 if body.active else 0
        values["assignment_enabled"] = 1 if body.assignment_enabled else 0
        values["field_staff"] = 1 if body.field_staff else 0
        values["job_level"] = body.job_level or None
        values["hire_date"] = body.hire_date.isoformat() if body.hire_date else None
        values["email"] = (body.email or "").strip() or None
        values["mobile"] = (body.mobile or "").strip() or None
        _check_manager(conn, employee_id, body.manager_id)
        if values.get("odoo_employee_id") is None:
            values.pop("odoo_employee_id", None)   # لا نفك الربط بالغلط
        conn.execute("BEGIN IMMEDIATE")
        try:
            _update(conn, "employees", employee_id, values)
            if body.leave_privileges is not None:
                leaves.set_privileges(conn, employee_id, body.leave_privileges)
            if body.location_ids is not None:
                _set_locations(conn, employee_id, body.location_ids)
            if body.pin:   # رمز تعيّنه الموارد البشرية ← الموظف يغيّره أول ما يدخل
                db.set_pin(conn, employee_id, body.pin, must_change=employee_id != me["id"])
            _odoo(lambda: odoo_sync.push_employee(conn, employee_id, body.pin))
            conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            raise HTTPException(409, f"الرقم الوظيفي {body.code} مستخدم لموظف آخر")
        except HTTPException:
            conn.execute("ROLLBACK")
            raise
        if not body.active:
            conn.execute("DELETE FROM sessions WHERE employee_id = ?", (employee_id,))
        return _emp_out(conn.execute(f"SELECT {EMP_FIELDS} FROM employees WHERE id = ?", (employee_id,)).fetchone()) \
            | {"leave_privileges": sorted(leaves.privileges(conn, employee_id)), "location_ids": _location_ids(conn, employee_id)}


# ---------- الربط مع أودو ----------

class OdooIn(BaseModel):
    url: str = Field(max_length=200)
    db: str = Field(max_length=120)
    user: str = Field(max_length=120)
    api_key: str | None = Field(default=None, max_length=200)   # فاضي = يبقى المفتاح الحالي


def _odoo_values(conn, body: OdooIn) -> dict:
    url = body.url.strip()
    if url and not url.startswith(("https://", "http://")):
        url = "https://" + url
    if url:   # لصق الرابط من المتصفح كما هو: نأخذ العنوان فقط
        parts = urlsplit(url)
        url = f"{parts.scheme}://{parts.netloc}"
    current = odoo_sync.get_settings(conn)
    return {"url": url, "db": body.db.strip(), "user": body.user.strip(),
            "api_key": (body.api_key or "").strip() or current["api_key"]}


@router.get("/odoo")
def odoo_status():
    with db.connect() as conn:
        return odoo_sync.status(conn)


@router.post("/odoo/test")
def odoo_test(body: OdooIn):
    with db.connect() as conn:
        s = _odoo_values(conn, body)
    if not all(s.values()):
        raise HTTPException(422, "أدخل الرابط وقاعدة البيانات واسم المستخدم ومفتاح الـ API")
    try:
        with db.connect() as conn:
            return odoo_sync.test_connection(conn, s)
    except odoo_sync.OdooError as exc:
        raise HTTPException(502, str(exc))


@router.put("/odoo")
def odoo_save(body: OdooIn):
    with db.connect() as conn:
        s = _odoo_values(conn, body)
        if any(s.values()) and not all(s.values()):
            raise HTTPException(422, "أدخل الرابط وقاعدة البيانات واسم المستخدم ومفتاح الـ API")
        if all(s.values()):
            try:
                odoo_sync.test_connection(conn, s)
            except odoo_sync.OdooError as exc:
                raise HTTPException(502, f"لم يتم الحفظ — {exc}")
        for k in ("url", "db", "user", "api_key"):
            db.set_setting(conn, f"odoo_{k}", s[k])
        return odoo_sync.status(conn)


@router.delete("/odoo")
def odoo_disconnect():
    with db.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key IN ('odoo_url','odoo_db','odoo_user','odoo_api_key')")
        return odoo_sync.status(conn)


@router.post("/odoo/sync")
def odoo_sync_now():
    result = odoo_sync.full_sync()
    with db.connect() as conn:
        return {"result": result, **odoo_sync.status(conn)}
