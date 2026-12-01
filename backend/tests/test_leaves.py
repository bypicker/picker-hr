import io
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from tests.conftest import link_managers
from app import config, db, report
from app.workday import at


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "l.sqlite3")
    db.init_db()
    with db.connect() as c:
        ids = {
            "hr": db.create_employee(c, "1", "موارد", "1234", department="الموارد البشرية", role="hr"),
            "mgr": db.create_employee(c, "2", "مدير الإنتاج", "1234", department="الإنتاج", role="manager"),
            "emp": db.create_employee(c, "3", "عامل", "1234", department="الإنتاج"),
            "other": db.create_employee(c, "4", "محاسب", "1234", department="المالية"),
        }
        link_managers(c)
    from app.main import app
    with TestClient(app) as client:
        yield client, ids


def auth(tc, code):
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def future(days):
    """أول أحد بعد (days) يوم — عشان الاختبار ما يعتمد على يوم التشغيل."""
    d = db.local_date(db.utcnow()) + timedelta(days=days)
    while d.weekday() != 6:
        d += timedelta(days=1)
    return d.isoformat()


def plus(iso, n):
    return (date.fromisoformat(iso) + timedelta(days=n)).isoformat()


# ---------- الطلبات ----------

def test_request_and_approval_flow(setup):
    tc, ids = setup
    emp, mgr = auth(tc, "3"), auth(tc, "2")
    # السنوية تُقدَّم قبل 7 أيام على الأقل
    soon = (db.local_date(db.utcnow()) + timedelta(days=3)).isoformat()
    r = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "annual", "start_date": soon}, headers=emp)
    assert r.status_code == 422 and "7 أيام" in r.json()["detail"]
    start = future(10)
    r = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "annual", "start_date": start,
                                      "end_date": plus(start, 2), "reason": "سفر"}, headers=emp)
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["days"] == 3
    assert r.json()["stage"] == "manager" and r.json()["status_label"] == "بانتظار المدير المباشر"
    rid = r.json()["id"]
    # تداخل
    assert tc.post("/api/leaves", json={"kind": "leave", "start_date": plus(start, 2)}, headers=emp).status_code == 409
    # المدير يشوف طلبات قسمه فقط
    pend = tc.get("/api/admin/leaves", headers=mgr).json()
    assert pend["pending_count"] == 1 and pend["requests"][0]["employee_name"] == "عامل"
    other_mgr_view = tc.get("/api/admin/leaves", headers=auth(tc, "1")).json()
    assert other_mgr_view["pending_count"] == 1
    # المدير المباشر يوافق ← ينتقل للموارد البشرية
    r = tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "approved"}, headers=mgr)
    assert r.status_code == 200 and r.json()["stage"] == "hr"
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "rejected"}, headers=mgr).status_code == 403
    assert tc.get("/api/admin/leaves", headers=mgr).json()["pending_count"] == 0
    assert tc.get("/api/leaves", headers=emp).json()["requests"][0]["status_label"] == "بانتظار الموارد البشرية"
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "approved"}, headers=auth(tc, "1")).status_code == 200
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "rejected"}, headers=auth(tc, "1")).status_code == 409
    mine = tc.get("/api/leaves", headers=emp).json()["requests"][0]
    assert mine["status"] == "approved" and mine["status_label"] == "معتمد"
    # المعتمد المستقبلي يقدر الموظف يلغيه
    assert tc.post(f"/api/leaves/{rid}/cancel", headers=emp).status_code == 200


def test_manager_cannot_approve_own_or_other_department(setup):
    tc, ids = setup
    mgr = auth(tc, "2")
    own = tc.post("/api/leaves", json={"kind": "leave", "start_date": future(10)}, headers=mgr).json()
    assert tc.post(f"/api/admin/leaves/{own['id']}/decision", json={"decision": "approved"}, headers=mgr).status_code == 403
    acc = tc.post("/api/leaves", json={"kind": "leave", "start_date": future(10)}, headers=auth(tc, "4")).json()
    assert tc.post(f"/api/admin/leaves/{acc['id']}/decision", json={"decision": "approved"}, headers=mgr).status_code == 404
    # الموارد البشرية تعتمد طلب المدير
    assert tc.post(f"/api/admin/leaves/{own['id']}/decision", json={"decision": "approved"}, headers=auth(tc, "1")).status_code == 200


def test_permission_validation(setup):
    tc, _ = setup
    emp = auth(tc, "3")
    base = {"kind": "permission", "start_date": future(1)}
    assert tc.post("/api/leaves", json={**base, "from_time": "10:00", "to_time": "10:05"}, headers=emp).status_code == 422
    assert tc.post("/api/leaves", json={**base, "from_time": "08:00", "to_time": "17:00"}, headers=emp).status_code == 422
    assert tc.post("/api/leaves", json={**base, "from_time": "08:00", "to_time": "10:00"}, headers=emp).status_code == 200
    assert tc.post("/api/leaves", json={**base, "from_time": "09:30", "to_time": "11:00"}, headers=emp).status_code == 409


def test_kiosk_session_cannot_submit_requests(setup):
    tc, _ = setup
    with db.connect() as c:
        _, tok = db.create_device(c, "تابلت", None)
    s = tc.post("/api/kiosk/login", json={"code": "3", "pin": "1234"}, headers={"X-Device-Token": tok}).json()["token"]
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": future(2)}, headers={"Authorization": f"Bearer {s}"})
    assert r.status_code == 403


# ---------- أثرها على الحضور (شهر أكتوبر 2026 كامل في الماضي) ----------

def _approve(c, emp_id, kind, start, end, frm=None, to=None, leave_type="annual"):
    c.execute("INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, from_time, to_time,"
              " status, created_at) VALUES (?,?,?,?,?,?,?, 'approved', '2026-09-01')",
              (emp_id, kind, leave_type if kind == "leave" else "permission", start, end, frm, to))


def test_monthly_report_with_leave_permission_holiday_weekend(setup):
    tc, ids = setup
    e = ids["emp"]
    with db.connect() as c:
        c.execute("INSERT INTO holidays (date, name) VALUES ('2026-10-08', 'عطلة تجريبية')")
        _approve(c, e, "leave", "2026-10-05", "2026-10-06")
        _approve(c, e, "permission", "2026-10-07", "2026-10-07", "08:00", "10:00")
        punch = lambda d, a, t: db.record_punch(c, e, a, at(date(2026, 10, d), t))  # noqa: E731
        punch(1, "check_in", "08:00"); punch(1, "check_out", "18:00")      # الخميس: مكتمل
        punch(4, "check_in", "08:30"); punch(4, "check_out", "18:30")      # الأحد: متأخر 30 د
        punch(7, "check_in", "10:05"); punch(7, "check_out", "18:00")      # استئذان أول الدوام: غير متأخر، نقص 5 د
        punch(9, "check_in", "09:00"); punch(9, "check_out", "13:00")      # الجمعة: كله إضافي
        rep = report.monthly_report(c, 2026, 10, at(date(2026, 11, 29), "12:00"), with_days=True)
    row = next(r for r in rep["employees"] if r["id"] == e)
    sun_thu = sum(1 for i in range(31) if date(2026, 10, 1 + i).weekday() in (6, 0, 1, 2, 3))
    assert row["workdays"] == sun_thu - 1                       # ناقص العطلة الرسمية
    assert row["present_days"] == 4
    assert row["leave_days"] == 2
    assert row["absent_days"] == row["workdays"] - 3 - 2       # 3 أيام حضور في أيام الدوام + يومين إجازة
    assert (row["late_count"], row["late_seconds"]) == (1, 1800)
    assert (row["short_days"], row["short_seconds"]) == (1, 300)
    assert row["overtime_seconds"] == 4 * 3600
    assert row["permission_seconds"] == 2 * 3600
    days = {d["date"].day: d["status"] for d in row["days"]}
    assert days[2] == "off_day" and days[5] == "on_leave" and days[8] == "holiday" and days[12] == "absent"


def test_hire_date_excludes_earlier_days(setup):
    tc, ids = setup
    with db.connect() as c:
        c.execute("UPDATE employees SET hire_date = '2026-10-25' WHERE id = ?", (ids["other"],))
        rep = report.monthly_report(c, 2026, 10, at(date(2026, 11, 29), "12:00"))
    row = next(r for r in rep["employees"] if r["id"] == ids["other"])
    assert row["absent_days"] == sum(1 for d in range(25, 32) if date(2026, 10, d).weekday() in (6, 0, 1, 2, 3))


def test_daily_report_leave_is_not_absent(setup):
    tc, ids = setup
    with db.connect() as c:
        _approve(c, ids["emp"], "leave", "2026-10-12", "2026-10-12", leave_type="sick")
        rep = report.daily_report(c, date(2026, 10, 12), at(date(2026, 10, 12), "15:00"))
    by = {e["code"]: e for e in rep["employees"]}
    assert by["3"]["status"] == "on_leave"
    assert rep["totals"]["on_leave"] == 1 and rep["totals"]["absent"] == 3


def test_excel_export_and_scope(setup):
    tc, ids = setup
    r = tc.get("/api/admin/monthly.xlsx?month=2026-10", headers=auth(tc, "2"))
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["الملخص", "التفاصيل اليومية", "معلومات"]
    names = {row[1] for row in wb["الملخص"].iter_rows(min_row=2, values_only=True)}
    assert names == {"مدير الإنتاج", "عامل"}                    # المدير يصدّر قسمه فقط
    assert wb["الملخص"].sheet_view.rightToLeft
    assert tc.get("/api/admin/monthly.xlsx?month=2026-13", headers=auth(tc, "1")).status_code == 422


def test_employee_page_reflects_permission_today(setup):
    tc, ids = setup
    today = db.local_date(db.utcnow())
    with db.connect() as c:
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
        _approve(c, ids["emp"], "permission", today.isoformat(), today.isoformat(), "15:00", "17:00")
    t = tc.get("/api/attendance/today", headers=auth(tc, "3")).json()
    assert t["required_seconds"] == 8 * 3600
    assert t["day"]["permissions"] == [{"from": "15:00", "to": "17:00"}]


# ---------- رصيد الإجازة ----------

def test_annual_balance_counts_workdays_and_blocks_overdraw(setup):
    tc, ids = setup
    emp, hr = auth(tc, "3"), auth(tc, "1")
    start = future(7)                                    # أحد
    # أحد → السبت اللي بعده = 7 أيام تقويمية، 5 أيام دوام
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": start, "end_date": plus(start, 6)}, headers=emp).json()
    assert (r["calendar_days"], r["days"]) == (7, 5)
    year = int(start[:4])
    bal = tc.get("/api/leaves", headers=emp).json()["annual_balance"]
    if bal["year"] == year:
        assert (bal["total"], bal["pending"], bal["available"]) == (21, 5, 16)
    # 8 أسابيع = 40 يوم دوام: أكبر من المتاح حتى لو انقسمت على سنتين (16 + 21 = 37)
    s2 = plus(start, 14)
    over = tc.post("/api/leaves", json={"kind": "leave", "start_date": s2, "end_date": plus(s2, 55)}, headers=emp)
    assert over.status_code == 409 and "الرصيد المتاح" in over.json()["detail"]
    # الإجازة المرضية ما تنخصم من السنوية
    sick = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "sick", "start_date": s2, "end_date": plus(s2, 27)}, headers=emp)
    assert sick.status_code == 200
    # تعديل الرصيد من الموارد البشرية يفتح المجال
    adj = tc.post(f"/api/admin/employees/{ids['emp']}/adjustments",
                  json={"year": year, "days": 10, "note": "رصيد مرحّل"}, headers=hr)
    assert adj.status_code == 200 and adj.json()["adjustments"] == 10
    assert tc.post(f"/api/admin/employees/{ids['emp']}/adjustments",
                   json={"year": year, "days": 0.3, "note": "x"}, headers=hr).status_code == 422


def test_weekend_only_leave_rejected(setup):
    tc, _ = setup
    fri = plus(future(3), 5)
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": fri, "end_date": plus(fri, 1)}, headers=auth(tc, "3"))
    assert r.status_code == 422 and "عطلة" in r.json()["detail"]


def test_entitlement_prorated_in_hire_year_and_custom_days():
    from app.balances import entitlement
    rules = {"annual_leave_days": 21}
    emp = lambda days=None, hire=None: {"annual_leave_days": days, "hire_date": hire}  # noqa: E731
    assert entitlement(emp(), 2026, rules) == 21
    assert entitlement(emp(30), 2026, rules) == 30
    assert entitlement(emp(hire="2026-07-01"), 2026, rules) == 10.5      # 184/365 × 21 ≈ 10.6 → 10.5
    assert entitlement(emp(hire="2027-01-05"), 2026, rules) == 0
    assert entitlement(emp(hire="2020-03-01"), 2026, rules) == 21


def test_calendar_count_mode(setup):
    tc, ids = setup
    with db.connect() as c:
        db.set_setting(c, "leave_count_mode", "calendar")
    start = future(7)
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": start, "end_date": plus(start, 6)}, headers=auth(tc, "3")).json()
    assert r["days"] == 7
