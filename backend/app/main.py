"""Picker HR — الواجهة البرمجية."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from fastapi.responses import Response

from . import absence, admin_api, assignments, attendance_requests, overtime, config, db, export, geo, hall, importer, inquiries, training, leaves, notify, odoo_sync, report, supervisor, throttle, workday
from .deps import bearer as _bearer, current_device, current_session, require_admin
from .attendance import ACTIONS, InvalidTransition, summarize

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"



@asynccontextmanager
async def lifespan(_app):
    import asyncio
    db.init_db()
    tasks = [asyncio.create_task(notify.scheduler_loop()),
             asyncio.create_task(odoo_sync.sync_loop())] if config.SCHEDULER_ENABLED else []
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Picker HR", version="0.3.0", lifespan=lifespan)


@app.middleware("http")
async def security_headers(request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


app.include_router(admin_api.router)
app.include_router(leaves.router)
app.include_router(notify.router)
app.include_router(hall.router)
app.include_router(supervisor.router)
app.include_router(inquiries.router)
app.include_router(absence.router)
app.include_router(attendance_requests.router)
app.include_router(overtime.router)
app.include_router(assignments.router)
app.include_router(importer.router)
app.include_router(training.router)


class LoginIn(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    pin: str = Field(min_length=4, max_length=12)


class PunchIn(BaseModel):
    action: str
    # من الجوال فقط
    lat: float | None = None
    lng: float | None = None
    accuracy: float | None = Field(default=None, ge=0)
    reason_id: int | None = None   # سبب الخروج (لحركة break_start)


def _employee_out(emp) -> dict:
    return {"id": emp["id"], "code": emp["code"], "name": emp["name"], "job_title": emp["job_title"],
            "role": emp["role"], "allow_mobile": bool(emp["allow_mobile"]),
            "department": emp["department"], "scope": emp["scope"], "email": emp["email"],
            "must_change_pin": bool(emp["must_change_pin"])}


def _today_payload(conn, emp) -> dict:
    now = db.utcnow()
    work_date = db.current_work_date(conn, emp["id"], now)
    ctx = workday.load_context(conn, work_date, work_date)
    req = workday.day_requirements(emp, work_date, ctx)
    summary = summarize(db.day_events(conn, emp["id"], work_date), now,
                        req["required"], ctx.rules["break_limit_seconds"])
    leave = req["leave"]
    return {
        "employee": _employee_out(emp),
        "server_time": now,
        "work_date": work_date,
        "timezone": str(config.TIMEZONE),
        "exit_reasons": hall.reasons(conn),
        "day": {
            "workday": req["workday"],
            "holiday": ctx.holidays.get(work_date),
            "leave": db.leave_type_labels(conn).get(leave["leave_type"]) if leave else None,
            "permissions": [{"from": p["from_time"], "to": p["to_time"]} for p in req["perms"]],
            "full_required_seconds": ctx.rules["required_seconds"],
        },
        **summary,
    }


# ---------- الدخول ----------

def _verify(conn, body: LoginIn, origin: tuple, origin_limit: int):
    """التحقق من الرمز مع حد المحاولات الغلط (للرقم الوظيفي وللجهاز/العنوان)."""
    code_key = ("code", body.code.strip())
    throttle.check([code_key, origin])
    emp = db.verify_employee(conn, body.code, body.pin)
    if emp is None:
        throttle.failed([(code_key, 5), (origin, origin_limit)])
        raise HTTPException(401, "الرقم الوظيفي أو الرمز غير صحيح")
    throttle.succeeded(code_key)
    return emp


@app.post("/api/auth/login")
def login(body: LoginIn, request: Request):
    with db.connect() as conn:
        emp = _verify(conn, body, ("ip", request.client.host if request.client else "?"), 20)
        token = db.create_session(conn, emp["id"])
    return {"token": token, "employee": _employee_out(emp)}


class PinChangeIn(BaseModel):
    current_pin: str = Field(min_length=4, max_length=12)
    new_pin: str = Field(min_length=4, max_length=12)


@app.post("/api/auth/pin")
def change_pin(body: PinChangeIn, request: Request, authorization: str = Header(default=""),
               emp=Depends(current_session)):
    """الموظف يغيّر رمزه (إجباري أول مرة بعد الاستيراد أو بعد ما تعيّنه الموارد البشرية)."""
    if emp["session_device_id"] is not None:
        raise HTTPException(403, "غيّر رمزك من جوالك، لا من جهاز البصمة")
    with db.connect() as conn:
        _verify(conn, LoginIn(code=emp["code"], pin=body.current_pin),
                ("ip", request.client.host if request.client else "?"), 20)
        body.new_pin = db.ascii_digits(body.new_pin)
        problem = db.pin_problem(emp, body.new_pin)
        if problem:
            raise HTTPException(422, problem)
        if body.new_pin == body.current_pin:
            raise HTTPException(422, "اختر رمزاً مختلفاً عن الرمز الحالي")
        conn.execute("BEGIN IMMEDIATE")
        try:
            db.set_pin(conn, emp["id"], body.new_pin)   # يطلع من كل الأجهزة
            if odoo_sync.enabled(conn):   # أودو هو المرجع: لو ما وصله الرمز، المزامنة ترجّع القديم
                odoo_sync.push_employee(conn, emp["id"], body.new_pin)
            token = db.create_session(conn, emp["id"])
            conn.execute("COMMIT")
        except odoo_sync.OdooError as exc:
            conn.execute("ROLLBACK")
            raise HTTPException(502, f"تعذّر حفظ الرمز في أودو: {exc}")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        fresh = conn.execute("SELECT * FROM employees WHERE id = ?", (emp["id"],)).fetchone()
    return {"token": token, "employee": _employee_out(fresh)}


@app.post("/api/auth/logout")
def logout(authorization: str = Header(default="")):
    with db.connect() as conn:
        db.delete_session(conn, _bearer(authorization))
    return {"ok": True}


# ---------- جهاز المصنع ----------

@app.get("/api/kiosk/me")
def kiosk_me(device=Depends(current_device)):
    return {"id": device["id"], "name": device["name"], "location": device["location_name"],
            "timezone": str(config.TIMEZONE), "server_time": db.utcnow()}


@app.post("/api/kiosk/login")
def kiosk_login(body: LoginIn, device=Depends(current_device)):
    """جلسة قصيرة للموظف على جهاز المصنع."""
    with db.connect() as conn:
        emp = _verify(conn, body, ("device", device["id"]), 60)   # كل موظفين الصالة على نفس الجهاز
        token = db.create_session(conn, emp["id"], device_id=device["id"])
        return {"token": token, **_today_payload(conn, emp)}


# ---------- البصمة ----------

@app.get("/api/attendance/today")
def today(emp=Depends(current_session)):
    with db.connect() as conn:
        return _today_payload(conn, emp)


@app.post("/api/attendance/punch")
def punch(body: PunchIn, background: BackgroundTasks, emp=Depends(current_session)):
    if body.action not in ACTIONS:
        raise HTTPException(422, "حركة غير معروفة")
    with db.connect() as conn:
        device_id = emp["session_device_id"]
        if device_id is not None:
            # جهاز المصنع: الموقع معروف من الجهاز نفسه
            device = conn.execute("SELECT location_id FROM devices WHERE id = ?", (device_id,)).fetchone()
            source, meta = "kiosk", {"device_id": device_id, "location_id": device["location_id"]}
        else:
            if not emp["allow_mobile"] and not emp["field_staff"]:
                raise HTTPException(403, "تسجيل بصمتك متاح من جهاز المصنع فقط")
            trip = assignments.active_today(conn, emp["id"], db.local_date(db.utcnow()))
            if trip is not None or emp["field_staff"]:
                # منتدب أو موظف ميدان: من أي مكان، لكن الموقع إلزامي ويُحفظ
                label = f"انتداب: {trip['destination']}" if trip is not None else "ميدان"
                if body.lat is None or body.lng is None or not (-90 <= body.lat <= 90 and -180 <= body.lng <= 180):
                    raise HTTPException(403, "فعّل الموقع لتسجيل البصمة (انتداب أو عمل ميداني)")
                source = "mobile"
                meta = {"lat": body.lat, "lng": body.lng, "accuracy_m": body.accuracy,
                        "note": label}
            else:
                check = geo.check_location(conn, body.lat, body.lng, body.accuracy, emp["id"])
                if not check.ok:
                    raise HTTPException(403, check.message)
                source = "mobile"
                meta = {"location_id": check.location_id, "lat": body.lat, "lng": body.lng,
                        "accuracy_m": body.accuracy, "distance_m": round(check.distance_m, 1)}
        if body.action == "break_start":
            meta["reason_id"] = hall.check_reason(conn, body.reason_id)
        try:
            event = db.record_punch(conn, emp["id"], body.action, db.utcnow(), source, **meta)
        except InvalidTransition as exc:
            raise HTTPException(409, str(exc))
        payload = _today_payload(conn, emp)
    background.add_task(odoo_sync.sync_day, emp["id"], event.work_date)
    return payload


# ---------- لوحة المدير ----------

@app.get("/api/admin/daily")
def admin_daily(day: date | None = Query(default=None, alias="date"), me=Depends(require_admin)):
    now = db.utcnow()
    with db.connect() as conn:
        return report.daily_report(conn, day or db.local_date(now), now, viewer=me)


def _month_arg(month: str | None) -> tuple[int, int]:
    if not month:
        t = db.local_date(db.utcnow())
        return t.year, t.month
    try:
        y, m = map(int, month.split("-"))
        date(y, m, 1)
        return y, m
    except ValueError:
        raise HTTPException(422, "يجب أن تكون صيغة الشهر YYYY-MM")


@app.get("/api/admin/monthly")
def admin_monthly(month: str | None = None, me=Depends(require_admin)):
    y, m = _month_arg(month)
    with db.connect() as conn:
        return report.monthly_report(conn, y, m, db.utcnow(), viewer=me)


@app.get("/api/admin/monthly/employee/{employee_id}")
def admin_monthly_employee(employee_id: int, month: str | None = None, me=Depends(require_admin)):
    """أيام موظف واحد في الشهر (لتفاصيل التقرير)."""
    y, m = _month_arg(month)
    with db.connect() as conn:
        rep = report.monthly_report(conn, y, m, db.utcnow(), viewer=me, with_days=True)
    row = next((e for e in rep["employees"] if e["id"] == employee_id), None)
    if row is None:
        raise HTTPException(404, "الموظف غير موجود ضمن نطاقك")
    return {**{k: v for k, v in rep.items() if k != "employees"}, "employee": row}


@app.get("/api/admin/monthly.xlsx")
def admin_monthly_xlsx(month: str | None = None, me=Depends(require_admin)):
    y, m = _month_arg(month)
    with db.connect() as conn:
        rep = report.monthly_report(conn, y, m, db.utcnow(), viewer=me, with_days=True)
    name = f"picker-attendance-{y}-{m:02d}.xlsx"
    return Response(export.monthly_xlsx(rep),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/health")
def health():
    with db.connect() as conn:
        out = {"ok": True, "odoo_enabled": odoo_sync.enabled(conn),
               "has_employees": conn.execute("SELECT 1 FROM employees").fetchone() is not None}
    if config.EPHEMERAL_DISK:
        out["warning"] = "قاعدة البيانات على قرص مؤقت — اربط وحدة تخزين دائمة (Volume) وإلا ستُفقد البيانات مع كل تحديث"
    elif db.BOOTSTRAP_ERROR:
        out["warning"] = db.BOOTSTRAP_ERROR
    return out


# ---------- الصفحات ----------
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/kiosk")
def kiosk_page():
    return FileResponse(FRONTEND_DIR / "kiosk.html")


@app.get("/admin")
def admin_page():
    return FileResponse(FRONTEND_DIR / "admin.html")


@app.get("/supervisor")
def supervisor_page():
    return FileResponse(FRONTEND_DIR / "supervisor.html")


@app.get("/training")
def training_page():
    return FileResponse(FRONTEND_DIR / "training.html", headers={"Cache-Control": "no-cache"})
