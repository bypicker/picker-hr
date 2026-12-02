"""طلبات الحضور: نسيان بصمة، تصحيح، عمل خارج الموقع — مرحلتان ثم تُسجَّل في الحضور."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, db


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "r.sqlite3")
    db.init_db()
    with db.connect() as c:
        hr = db.create_employee(c, "1", "مدير الموارد", "1234", role="hr")
        mgr = db.create_employee(c, "2", "المدير", "1234", role="manager")
        w = db.create_employee(c, "3", "عامل", "1234", department="الإنتاج")
        c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mgr, w))
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client, {"hr": hr, "mgr": mgr, "w": w}


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def yesterday():
    return (db.local_date(db.utcnow()) - timedelta(days=1)).isoformat()


def events(w):
    with db.connect() as c:
        return [(r["action"], r["source"]) for r in c.execute(
            "SELECT * FROM attendance_events WHERE employee_id = ? ORDER BY ts", (w,))]


def test_forgot_checkout_two_steps(env):
    tc, ids = env
    d = yesterday()
    with db.connect() as c:
        ts = datetime.fromisoformat(d + "T08:00:00+03:00").astimezone(timezone.utc)
        db.record_punch(c, ids["w"], "check_in", ts)
    e = auth(tc, "3")
    r = tc.post("/api/my/attendance-requests", json={"kind": "forgot_out", "work_date": d, "time_from": "17:00", "reason": "نسيت"}, headers=e)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    assert tc.post("/api/my/attendance-requests", json={"kind": "forgot_out", "work_date": d, "time_from": "17:00", "reason": "نسيت"}, headers=e).status_code == 409
    # الموارد البشرية لا تستطيع تجاوز المدير؟ تستطيع (نهائي)، لكن نبدأ بالمدير
    m = auth(tc, "2")
    assert tc.post(f"/api/admin/attendance-requests/{rid}/decide", json={"decision": "approved"}, headers=m).json()["stage"] == "hr"
    assert [x[0] for x in events(ids["w"])] == ["check_in"]            # لم تُسجَّل بعد
    assert tc.post(f"/api/admin/attendance-requests/{rid}/decide", json={"decision": "approved"}, headers=m).status_code == 403
    h = auth(tc, "1")
    assert tc.post(f"/api/admin/attendance-requests/{rid}/decide", json={"decision": "approved"}, headers=h).status_code == 200
    assert events(ids["w"]) == [("check_in", "mobile"), ("check_out", "request")]
    assert tc.get("/api/my/attendance-requests", headers=e).json()["month_count"] >= 1


def test_offsite_and_validation(env):
    tc, ids = env
    e, h = auth(tc, "3"), auth(tc, "1")
    d = yesterday()
    future = (db.local_date(db.utcnow()) + timedelta(days=1)).isoformat()
    assert tc.post("/api/my/attendance-requests", json={"kind": "offsite", "work_date": future, "time_from": "08:00", "time_to": "16:00", "reason": "مهمة"}, headers=e).status_code == 422
    assert tc.post("/api/my/attendance-requests", json={"kind": "forgot_out", "work_date": d, "time_from": "17:00", "reason": "نسيت"}, headers=e).status_code == 422   # لا حضور
    rid = tc.post("/api/my/attendance-requests", json={"kind": "offsite", "work_date": d, "time_from": "08:00", "time_to": "16:00", "reason": "مهمة"}, headers=e).json()["id"]
    # HR تعتمد مباشرة تجاوزاً للمدير
    assert tc.post(f"/api/admin/attendance-requests/{rid}/decide", json={"decision": "approved"}, headers=h).status_code == 200
    assert [x[0] for x in events(ids["w"])] == ["check_in", "check_out"]


def test_correct_time_and_reject(env):
    tc, ids = env
    d = yesterday()
    with db.connect() as c:
        db.record_punch(c, ids["w"], "check_in", datetime.fromisoformat(d + "T09:30:00+03:00").astimezone(timezone.utc))
    e, h = auth(tc, "3"), auth(tc, "1")
    rid = tc.post("/api/my/attendance-requests", json={"kind": "correct", "action": "check_in", "work_date": d, "time_from": "08:00", "reason": "الجهاز تأخر"}, headers=e).json()["id"]
    assert tc.post(f"/api/admin/attendance-requests/{rid}/decide", json={"decision": "approved"}, headers=h).status_code == 200
    with db.connect() as c:
        r = c.execute("SELECT ts, source FROM attendance_events").fetchone()
    assert r["source"] == "request" and "05:00" in r["ts"]            # 08:00 الرياض = 05:00 UTC
    rid2 = tc.post("/api/my/attendance-requests", json={"kind": "forgot_in", "work_date": d, "time_from": "06:00", "reason": "x y z"}, headers=e).json()["id"]
    assert tc.post(f"/api/admin/attendance-requests/{rid2}/decide", json={"decision": "rejected", "note": "لا"}, headers=h).status_code == 200
    assert len(events(ids["w"])) == 1
