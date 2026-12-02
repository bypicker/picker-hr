"""الانتداب: طلب الموظف (إن فُعِّل له) ← اعتماد المدير المباشر ← بصمة من أي مكان مع حفظ الموقع."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.sqlite3")
    db.init_db()
    with db.connect() as c:
        hr = db.create_employee(c, "1", "مدير الموارد", "1234", role="hr")
        mgr = db.create_employee(c, "2", "المدير", "1234", role="manager")
        w = db.create_employee(c, "3", "عامل", "1234", department="الإنتاج")
        other = db.create_employee(c, "4", "غير مفعّل", "1234")
        c.execute("UPDATE employees SET manager_id = ? WHERE id IN (?,?)", (mgr, w, other))
        c.execute("INSERT INTO assignment_levels (code, name, daily_allowance, sort) VALUES ('l1','مستوى 1',250,1)")
        c.execute("UPDATE employees SET job_level='l1', assignment_enabled=1 WHERE id = ?", (w,))
        c.execute("INSERT INTO work_locations (name, lat, lng, radius_m) VALUES ('المصنع', 24.7, 46.7, 100)")
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client, {"hr": hr, "mgr": mgr, "w": w, "o": other}


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def test_request_approve_and_punch_anywhere(env):
    tc, ids = env
    e, m = auth(tc, "3"), auth(tc, "2")
    today = db.local_date(db.utcnow())
    far = {"action": "check_in", "lat": 21.5, "lng": 39.2, "accuracy": 10}        # جدة، بعيد عن المصنع
    assert tc.post("/api/attendance/punch", json=far, headers=e).status_code == 403
    body = {"destination": "جدة", "start_date": today.isoformat(), "end_date": (today + timedelta(days=2)).isoformat(), "reason": "زيارة فرع"}
    r = tc.post("/api/my/assignments", json=body, headers=e)
    assert r.status_code == 200, r.text
    aid = r.json()["id"]
    assert tc.post("/api/my/assignments", json=body, headers=e).status_code == 409
    assert tc.post("/api/attendance/punch", json=far, headers=e).status_code == 403     # قبل الاعتماد
    lst = tc.get("/api/admin/assignments", headers=m).json()["requests"]
    assert lst[0]["total"] == 750 and lst[0]["can_decide"]
    assert tc.post(f"/api/admin/assignments/{aid}/decide", json={"decision": "approved"}, headers=m).status_code == 200
    assert tc.post("/api/attendance/punch", json={**far, "lat": None, "lng": None}, headers=e).status_code == 403   # الموقع إلزامي
    assert tc.post("/api/attendance/punch", json=far, headers=e).status_code == 200
    with db.connect() as c:
        ev = c.execute("SELECT lat, lng, note FROM attendance_events").fetchone()
    assert (ev["lat"], ev["lng"]) == (21.5, 39.2) and "جدة" in ev["note"]
    from app import report
    with db.connect() as c:
        rep = report.monthly_report(c, today.year, today.month, db.utcnow())
    row = next(x for x in rep["employees"] if x["id"] == ids["w"])
    assert row["assignment_days"] >= 1 and row["assignment_allowance"] >= 250


def test_not_enabled_and_no_level(env):
    tc, ids = env
    today = db.local_date(db.utcnow()).isoformat()
    body = {"destination": "جدة", "start_date": today, "end_date": today}
    assert tc.post("/api/my/assignments", json=body, headers=auth(tc, "4")).status_code == 403
    with db.connect() as c:
        c.execute("UPDATE employees SET job_level = NULL WHERE id = ?", (ids["w"],))
    assert tc.post("/api/my/assignments", json=body, headers=auth(tc, "3")).status_code == 422


def test_employee_locations_and_field_staff(env):
    tc, ids = env
    e, h = auth(tc, "4"), auth(tc, "1")
    with db.connect() as c:
        c.execute("INSERT INTO work_locations (name, lat, lng, radius_m) VALUES ('الفرع', 21.5, 39.2, 100)")
        branch = c.execute("SELECT id FROM work_locations WHERE name = 'الفرع'").fetchone()[0]
    at_branch = {"action": "check_in", "lat": 21.5, "lng": 39.2, "accuracy": 10}
    at_factory = {"action": "check_in", "lat": 24.7, "lng": 46.7, "accuracy": 10}
    assert tc.post("/api/attendance/punch", json=at_branch, headers=e).status_code == 200      # بلا تحديد: كل المواقع
    with db.connect() as c:
        c.execute("DELETE FROM attendance_events")
    emp = [x for x in tc.get("/api/admin/employees", headers=h).json() if x["id"] == ids["o"]][0]
    emp = {k: emp[k] for k in ("code", "name", "role", "scope", "active", "manager_id")} | {"location_ids": [branch + 100]}
    emp["location_ids"] = [next(l["id"] for l in tc.get("/api/admin/settings", headers=h).json()["locations"] if l["name"] == "المصنع")]
    assert tc.put(f"/api/admin/employees/{ids['o']}", json=emp, headers=h).status_code == 200
    assert tc.post("/api/attendance/punch", json=at_branch, headers=e).status_code == 403      # الفرع ليس من مواقعه
    assert tc.post("/api/attendance/punch", json=at_factory, headers=e).status_code == 200
    # موظف ميدان: من أي مكان والموقع يُحفظ ويظهر للمدير
    with db.connect() as c:
        c.execute("DELETE FROM attendance_events")
    emp["field_staff"] = True
    assert tc.put(f"/api/admin/employees/{ids['o']}", json=emp, headers=h).status_code == 200
    assert tc.post("/api/attendance/punch", json={"action": "check_in", "lat": 30.0, "lng": 35.0, "accuracy": 10}, headers=e).status_code == 200
    r = tc.get("/api/admin/field-punches", headers=auth(tc, "2")).json()["punches"]
    assert [(p["name"], p["lat"]) for p in r] == [("غير مفعّل", 30.0)]
