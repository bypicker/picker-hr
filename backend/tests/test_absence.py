"""الغياب: بإشعار = يوم، وبدون إشعار = أجر اليوم + جزاء (اللائحة/ثابت/بدون)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, db, report


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "a.sqlite3")
    db.init_db()
    with db.connect() as c:
        hr = db.create_employee(c, "1", "مدير الموارد", "1234", role="hr")
        mgr = db.create_employee(c, "2", "المدير", "1234", role="manager")
        w = db.create_employee(c, "3", "عامل", "1234", department="الإنتاج")
        c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mgr, w))
        c.execute("UPDATE employees SET hire_date = '2026-11-25' WHERE id = ?", (w,))
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client, {"hr": hr, "mgr": mgr, "w": w}


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def month_row(w):
    now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
    with db.connect() as c:
        r = report.monthly_report(c, 2026, 11, now)
    return next(x for x in r["employees"] if x["id"] == w)


def test_regulation_escalation_and_options(env):
    tc, ids = env
    m = auth(tc, "2")
    assert tc.post("/api/admin/absence-notices", json={"employee_id": ids["w"], "date": "2026-11-25"}, headers=m).status_code == 200
    r = month_row(ids["w"])
    # 25 بإشعار=1 ؛ 26..29 بدون إشعار حسب اللائحة: 1.5 + 2 + 3 + 4
    assert (r["notice_days"], r["no_notice_days"], r["absence_deduction_days"]) == (1, 4, 11.5)
    assert tc.put("/api/admin/absence-rulings", json={"employee_id": ids["w"], "date": "2026-11-29", "mode": "none"}, headers=m).status_code == 200
    assert tc.put("/api/admin/absence-rulings", json={"employee_id": ids["w"], "date": "2026-11-28", "mode": "fixed"}, headers=m).status_code == 200
    assert month_row(ids["w"])["absence_deduction_days"] == 1 + 1.5 + 2 + 1.5 + 1


def test_employee_notice_deadline(env, monkeypatch):
    tc, ids = env
    e = auth(tc, "3")
    shift = None
    with db.connect() as c:
        shift = c.execute("SELECT start_time FROM shifts WHERE is_default = 1").fetchone()["start_time"]
    h, mi = map(int, shift.split(":"))
    riyadh = timezone(timedelta(hours=3))
    day = datetime(2026, 11, 30, tzinfo=riyadh)
    ok = (day.replace(hour=h, minute=mi) + timedelta(minutes=30)).astimezone(timezone.utc)
    late = (day.replace(hour=h, minute=mi) + timedelta(minutes=90)).astimezone(timezone.utc)
    body = {"date": "2026-11-30", "note": "مريض"}
    monkeypatch.setattr(db, "utcnow", lambda: ok)
    assert tc.post("/api/my/absence-notices", json=body, headers=e).status_code == 200
    monkeypatch.setattr(db, "utcnow", lambda: late)
    with db.connect() as c:
        c.execute("DELETE FROM absence_notices")
    r = tc.post("/api/my/absence-notices", json=body, headers=e)
    assert r.status_code == 422 and "مهلة" in r.json()["detail"]
    assert tc.post("/api/my/absence-notices", json={"date": "2026-11-29"}, headers=e).status_code == 422   # يوم مضى
    # المدير يسجّل بالنيابة بعد المهلة
    assert tc.post("/api/admin/absence-notices", json={"employee_id": ids["w"], "date": "2026-11-30"}, headers=auth(tc, "2")).status_code == 200
