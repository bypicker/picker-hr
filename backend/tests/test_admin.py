from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import link_managers
from app import config, db, report


@pytest.fixture
def tc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "a.sqlite3")
    db.init_db()
    with db.connect() as c:
        db.create_employee(c, "1", "موارد", "1234", department="الموارد البشرية", role="hr")
        db.create_employee(c, "2", "مدير إنتاج", "1234", department="الإنتاج", role="manager")
        db.create_employee(c, "3", "عامل", "1234", department="الإنتاج")
        db.create_employee(c, "4", "محاسب", "1234", department="المالية")
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")  # الاختبارات ما تعتمد على يوم التشغيل
        link_managers(c)
    from app.main import app
    with TestClient(app) as client:
        yield client


def auth(tc, code):
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def test_only_hr_can_manage(tc):
    assert tc.get("/api/admin/settings", headers=auth(tc, "2")).status_code == 403
    assert tc.get("/api/admin/employees", headers=auth(tc, "3")).status_code == 403
    s = tc.get("/api/admin/settings", headers=auth(tc, "1")).json()
    assert s["rules"]["required_hours"] == 10 and s["rules"]["break_limit_minutes"] == 60
    assert s["shifts"][0]["is_default"] == 1


def test_rules_change_applies_to_employees(tc):
    hr = auth(tc, "1")
    assert tc.put("/api/admin/rules", json={"required_hours": 9, "break_limit_minutes": 45, "work_days": [0, 1, 2, 3, 4, 5, 6]}, headers=hr).status_code == 200
    today = tc.get("/api/attendance/today", headers=auth(tc, "3")).json()
    assert today["required_seconds"] == 9 * 3600 and today["break_limit_seconds"] == 45 * 60


def test_manager_scope_department_vs_all(tc):
    names = lambda h: {e["name"] for e in tc.get("/api/admin/daily", headers=h).json()["employees"]}  # noqa: E731
    assert names(auth(tc, "2")) == {"مدير إنتاج", "عامل"}
    hr = auth(tc, "1")
    emps = {e["code"]: e for e in tc.get("/api/admin/employees", headers=hr).json()}
    body = {**emps["2"], "scope": "all"}
    assert tc.put(f"/api/admin/employees/{body['id']}", json=body, headers=hr).status_code == 200
    assert len(names(auth(tc, "2"))) == 4
    assert len(names(hr)) == 4


def test_create_employee_and_pin_reset(tc):
    hr = auth(tc, "1")
    r = tc.post("/api/admin/employees", json={"code": "50", "name": "جديد", "pin": "4321", "allow_mobile": False}, headers=hr)
    assert r.status_code == 200 and r.json()["allow_mobile"] is False
    assert tc.post("/api/admin/employees", json={"code": "50", "name": "مكرر", "pin": "1111"}, headers=hr).status_code == 409
    assert tc.post("/api/admin/employees", json={"code": "51", "name": "بدون رمز"}, headers=hr).status_code == 422
    emp = r.json()
    old = tc.post("/api/auth/login", json={"code": "50", "pin": "4321"}).json()["token"]
    tc.put(f"/api/admin/employees/{emp['id']}", json={**emp, "pin": "9999"}, headers=hr)
    assert tc.get("/api/attendance/today", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    assert tc.post("/api/auth/login", json={"code": "50", "pin": "9999"}).status_code == 200


def test_hr_cannot_lock_themselves_out(tc):
    hr = auth(tc, "1")
    me = next(e for e in tc.get("/api/admin/employees", headers=hr).json() if e["code"] == "1")
    assert tc.put(f"/api/admin/employees/{me['id']}", json={**me, "role": "employee"}, headers=hr).status_code == 400
    assert tc.put(f"/api/admin/employees/{me['id']}", json={**me, "active": False}, headers=hr).status_code == 400


def test_shift_lateness_per_employee(tc):
    hr = auth(tc, "1")
    night = tc.post("/api/admin/shifts", json={"name": "ليلي", "start_time": "20:00", "grace_minutes": 10}, headers=hr).json()
    emps = {e["code"]: e for e in tc.get("/api/admin/employees", headers=hr).json()}
    tc.put(f"/api/admin/employees/{emps['3']['id']}", json={**emps["3"], "shift_id": night["id"]}, headers=hr)
    d = db.local_date(db.utcnow())
    with db.connect() as c:
        db.record_punch(c, emps["3"]["id"], "check_in", report.shift_start_at(d, "20:05"))  # داخل سماح الليلي
        db.record_punch(c, emps["4"]["id"], "check_in", report.shift_start_at(d, "08:30"))  # متأخر عن 08:00
        rep = report.daily_report(c, d, report.shift_start_at(d, "23:00"))
    by = {e["code"]: e for e in rep["employees"]}
    assert by["3"]["late_seconds"] == 0 and by["3"]["shift"]["name"] == "ليلي"
    assert by["4"]["late_seconds"] == 30 * 60
    # حذف الوردية يرجّع موظفيها للافتراضية
    assert tc.delete(f"/api/admin/shifts/{night['id']}", headers=hr).status_code == 200
    default_id = next(s["id"] for s in tc.get("/api/admin/settings", headers=hr).json()["shifts"] if s["is_default"])
    assert tc.delete(f"/api/admin/shifts/{default_id}", headers=hr).status_code == 400


def test_locations_and_devices(tc):
    hr = auth(tc, "1")
    loc = tc.post("/api/admin/locations", json={"name": "المصنع", "lat": 24.7, "lng": 46.6, "radius_m": 200}, headers=hr).json()
    assert tc.post("/api/admin/locations", json={"name": "x", "lat": 99, "lng": 0, "radius_m": 200}, headers=hr).status_code == 422
    dev = tc.post("/api/admin/devices", json={"name": "تابلت", "location_id": loc["id"]}, headers=hr).json()
    assert tc.get("/api/kiosk/me", headers={"X-Device-Token": dev["setup_token"]}).json()["location"] == "المصنع"
    new = tc.post(f"/api/admin/devices/{dev['id']}/reset", headers=hr).json()["setup_token"]
    assert tc.get("/api/kiosk/me", headers={"X-Device-Token": dev["setup_token"]}).status_code == 401
    assert tc.get("/api/kiosk/me", headers={"X-Device-Token": new}).status_code == 200
    tc.put(f"/api/admin/devices/{dev['id']}", json={"name": "تابلت", "location_id": loc["id"], "active": False}, headers=hr)
    assert tc.get("/api/kiosk/me", headers={"X-Device-Token": new}).status_code == 401
    settings = tc.get("/api/admin/settings", headers=hr).json()
    assert all(d["token_hash"] is None for d in settings["devices"])  # الرمز ما يطلع أبداً
