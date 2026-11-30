from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, db, geo, report
from app.attendance import BREAK_END, BREAK_START, CHECK_IN, Event, summarize

FACTORY = (24.7136, 46.6753)
NEAR = {"lat": 24.7140, "lng": 46.6756, "accuracy": 20}   # ~50 م
FAR = {"lat": 24.7500, "lng": 46.7000, "accuracy": 20}    # ~4.7 كم


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.sqlite3")
    db.init_db()
    with db.connect() as c:
        loc = db.create_location(c, "المصنع", *FACTORY, 200)
        db.create_employee(c, "100", "موظف جوال", "1234")
        db.create_employee(c, "200", "عامل مصنع", "1234", allow_mobile=False)
        db.create_employee(c, "900", "مدير", "1234", role="manager")
        _, device_token = db.create_device(c, "تابلت البوابة", loc)
    with TestClient(app_module()) as tc:
        tc.device_token = device_token
        yield tc


def app_module():
    from app.main import app
    return app


def login(tc, code):
    r = tc.post("/api/auth/login", json={"code": code, "pin": "1234"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ---------- الموقع ----------

def test_distance():
    assert 40 < geo.distance_m(*FACTORY, NEAR["lat"], NEAR["lng"]) < 60


def test_mobile_punch_requires_location_inside_range(client):
    h = login(client, "100")
    r = client.post("/api/attendance/punch", json={"action": "check_in"}, headers=h)
    assert r.status_code == 403 and "موقع" in r.json()["detail"]
    r = client.post("/api/attendance/punch", json={"action": "check_in", **FAR}, headers=h)
    assert r.status_code == 403 and "خارج نطاق" in r.json()["detail"]
    r = client.post("/api/attendance/punch", json={"action": "check_in", **NEAR, "accuracy": 500}, headers=h)
    assert r.status_code == 403 and "دقة" in r.json()["detail"]
    r = client.post("/api/attendance/punch", json={"action": "check_in", **NEAR}, headers=h)
    assert r.status_code == 200 and r.json()["state"] == "working"
    with db.connect() as c:
        ev = c.execute("SELECT * FROM attendance_events").fetchone()
    assert ev["source"] == "mobile" and ev["location_id"] == 1 and ev["distance_m"] < 200


def test_kiosk_only_employee_cannot_punch_from_mobile(client):
    h = login(client, "200")
    r = client.post("/api/attendance/punch", json={"action": "check_in", **NEAR}, headers=h)
    assert r.status_code == 403 and "جهاز المصنع" in r.json()["detail"]


# ---------- جهاز المصنع ----------

def test_kiosk_flow_without_gps(client):
    dev = {"X-Device-Token": client.device_token}
    assert client.get("/api/kiosk/me", headers=dev).json()["location"] == "المصنع"
    r = client.post("/api/kiosk/login", json={"code": "200", "pin": "1234"}, headers=dev)
    assert r.status_code == 200
    h = {**dev, "Authorization": f"Bearer {r.json()['token']}"}
    r = client.post("/api/attendance/punch", json={"action": "check_in"}, headers=h)
    assert r.status_code == 200, r.text
    with db.connect() as c:
        ev = c.execute("SELECT * FROM attendance_events").fetchone()
    assert ev["source"] == "kiosk" and ev["device_id"] == 1 and ev["lat"] is None


def test_kiosk_rejects_unknown_device(client):
    r = client.post("/api/kiosk/login", json={"code": "200", "pin": "1234"}, headers={"X-Device-Token": "nope"})
    assert r.status_code == 401


def test_kiosk_session_expires_quickly(client, monkeypatch):
    dev = {"X-Device-Token": client.device_token}
    monkeypatch.setattr(config, "KIOSK_SESSION_SECONDS", -1)
    tok = client.post("/api/kiosk/login", json={"code": "200", "pin": "1234"}, headers=dev).json()["token"]
    r = client.post("/api/attendance/punch", json={"action": "check_in"}, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


# ---------- البريك ----------

def test_break_limit_one_hour_total():
    t0 = datetime(2026, 11, 29, 5, 0, tzinfo=timezone.utc)
    d = date(2026, 11, 29)
    evs = [Event(1, CHECK_IN, t0, d), Event(2, BREAK_START, t0 + timedelta(hours=3), d),
           Event(3, BREAK_END, t0 + timedelta(hours=3, minutes=40), d),
           Event(4, BREAK_START, t0 + timedelta(hours=6), d)]
    s = summarize(evs, t0 + timedelta(hours=6, minutes=35), 36000, 3600)
    assert s["break_seconds"] == 75 * 60
    assert s["break_remaining_seconds"] == 0
    assert s["break_over_seconds"] == 15 * 60


# ---------- لوحة المدير ----------

def test_admin_requires_manager_role(client):
    assert client.get("/api/admin/daily", headers=login(client, "100")).status_code == 403
    assert client.get("/api/admin/daily", headers=login(client, "900")).status_code == 200


def test_daily_report_statuses_and_lateness(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "r.sqlite3")
    db.init_db()
    d = date(2026, 11, 29)
    shift = report.shift_start_at(d)                       # 08:00 الرياض
    now = shift + timedelta(hours=12)
    with db.connect() as c:
        ontime = db.create_employee(c, "1", "a", "1234")
        late = db.create_employee(c, "2", "b", "1234")
        db.create_employee(c, "3", "c", "1234")            # غائب
        db.record_punch(c, ontime, "check_in", shift + timedelta(minutes=10))   # داخل السماح
        db.record_punch(c, ontime, "check_out", shift + timedelta(hours=10, minutes=10))
        db.record_punch(c, late, "check_in", shift + timedelta(minutes=40))
        db.record_punch(c, late, "check_out", shift + timedelta(hours=6))
        rep = report.daily_report(c, d, now)
    by = {e["code"]: e for e in rep["employees"]}
    assert by["1"]["status"] == "left_complete" and by["1"]["late_seconds"] == 0
    assert by["2"]["status"] == "left_short" and by["2"]["late_seconds"] == 40 * 60
    assert by["3"]["status"] == "absent"
    t = rep["totals"]
    assert (t["present"], t["absent"], t["late"], t["left_short"], t["completed"]) == (2, 1, 1, 1, 1)
