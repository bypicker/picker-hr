"""الإضافي الشهري: لا يُحتسب إلا بعد اعتماد المدير المباشر ثم الموارد البشرية."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, db, report


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "o.sqlite3")
    db.init_db()
    with db.connect() as c:
        hr = db.create_employee(c, "1", "مدير الموارد", "1234", role="hr")
        mgr = db.create_employee(c, "2", "المدير", "1234", role="manager")
        w = db.create_employee(c, "3", "عامل", "1234", department="الإنتاج")
        c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mgr, w))
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
        for d in ("2026-11-10", "2026-11-11"):
            for a, t in (("check_in", "07:00"), ("check_out", "19:00")):
                ts = datetime.fromisoformat(f"{d}T{t}:00+03:00").astimezone(timezone.utc)
                c.execute("INSERT INTO attendance_events (employee_id, action, ts, work_date, source) VALUES (?,?,?,?,?)",
                          (w, a, ts.isoformat(), d, "mobile"))
    from app.main import app
    with TestClient(app) as client:
        yield client, {"hr": hr, "mgr": mgr, "w": w}


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def row(w):
    with db.connect() as c:
        r = report.monthly_report(c, 2026, 11, datetime(2026, 12, 2, tzinfo=timezone.utc))
    return next(x for x in r["employees"] if x["id"] == w)


def test_overtime_counts_only_after_both_approvals(env):
    tc, ids = env
    m, h = auth(tc, "2"), auth(tc, "1")
    r = row(ids["w"])
    assert r["overtime_seconds"] > 0 and r["overtime_approved_seconds"] == 0 and r["overtime_status"] == "unreviewed"
    lst = tc.get("/api/admin/overtime?month=2026-11", headers=m).json()
    assert lst["closed"] and [x["name"] for x in lst["rows"]] == ["عامل"] and lst["rows"][0]["can_decide"]
    body = {"employee_id": ids["w"], "month": "2026-11", "decision": "approved", "approved_minutes": 60}
    assert tc.post("/api/admin/overtime/decide", json=body, headers=m).json()["stage"] == "hr"
    assert row(ids["w"])["overtime_approved_seconds"] == 0                 # لم يُعتمد نهائياً
    assert tc.post("/api/admin/overtime/decide", json=body, headers=m).status_code == 403
    assert tc.get("/api/admin/overtime?month=2026-11", headers=h).json()["rows"][0]["can_decide"]
    r = tc.post("/api/admin/overtime/decide", json={**body, "approved_minutes": 30}, headers=h).json()
    assert r["approved_seconds"] == 1800
    assert row(ids["w"])["overtime_approved_seconds"] == 1800
    assert tc.post("/api/admin/overtime/decide", json=body, headers=h).status_code == 409


def test_open_month_and_rejection(env):
    tc, ids = env
    h = auth(tc, "1")
    cur = db.local_date(db.utcnow()).strftime("%Y-%m")
    assert tc.post("/api/admin/overtime/decide", json={"employee_id": ids["w"], "month": cur, "decision": "approved"}, headers=h).status_code == 422
    assert tc.post("/api/admin/overtime/decide", json={"employee_id": ids["w"], "month": "2026-11", "decision": "rejected"}, headers=h).status_code == 200
    r = row(ids["w"])
    assert r["overtime_approved_seconds"] == 0 and r["overtime_status"] == "rejected"
