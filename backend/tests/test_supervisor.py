import sqlite3
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db, notify


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "s.sqlite3")
    db.init_db()
    with db.connect() as c:
        ids = {
            "hr": db.create_employee(c, "1", "موارد", "1234", department="الموارد البشرية", role="hr"),
            "sup": db.create_employee(c, "2", "مشرف الموظفين", "1234", department="الإنتاج", role="supervisor"),
            "w1": db.create_employee(c, "3", "عامل أول", "1234", department="الإنتاج"),
            "w2": db.create_employee(c, "4", "عامل ثاني", "1234", department="الإنتاج"),
            "w3": db.create_employee(c, "5", "عامل ثالث", "1234", department="الإنتاج"),
            "acc": db.create_employee(c, "6", "محاسب", "1234", department="المالية"),
        }
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
        r = {x["name"]: x["id"] for x in c.execute("SELECT id, name FROM exit_reasons")}
    from app.main import app
    with TestClient(app) as client:
        yield client, ids, r


def auth(tc, code):
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def test_supervisor_sees_only_board(setup):
    tc, ids, r = setup
    sup = auth(tc, "2")
    assert tc.get("/api/supervisor/board", headers=sup).status_code == 200
    assert tc.get("/api/admin/hall", headers=sup).status_code == 200
    for path in ("/api/admin/daily", "/api/admin/monthly", "/api/admin/settings", "/api/admin/employees"):
        assert tc.get(path, headers=sup).status_code == 403, path
    assert tc.get("/api/supervisor/board", headers=auth(tc, "3")).status_code == 403
    assert tc.get("/api/supervisor/board", headers=auth(tc, "1")).status_code == 200   # الموارد البشرية كمان


def test_board_and_punch_on_behalf(setup):
    tc, ids, r = setup
    sup = auth(tc, "2")
    now = db.utcnow()
    with db.connect() as c:
        db.record_punch(c, ids["w1"], "check_in", now - timedelta(hours=3))
        db.record_punch(c, ids["w1"], "break_start", now - timedelta(minutes=14), reason_id=r["دورة مياه"])
        db.record_punch(c, ids["w2"], "check_in", now - timedelta(hours=2))
        db.record_punch(c, ids["acc"], "check_in", now - timedelta(hours=2))
    b = tc.get("/api/supervisor/board", headers=sup).json()
    assert b["scope"] == "الإنتاج"
    assert [x["name"] for x in b["outside"]] == ["عامل أول"]
    assert b["outside"][0]["overdue"] and b["outside"][0]["reason"] == "دورة مياه"
    assert [x["name"] for x in b["inside"]] == ["عامل ثاني"]           # المحاسب خارج نطاقه
    assert {x["name"] for x in b["not_in"]} == {"عامل ثالث"}           # المشرف نفسه ما يطلع في لوحته
    assert b["totals"]["overdue"] == 1 and len(b["recent"]) == 3

    ok = lambda body: tc.post("/api/admin/punch", json=body, headers=sup)  # noqa: E731
    assert ok({"employee_id": ids["w1"], "action": "break_end"}).status_code == 200
    assert ok({"employee_id": ids["w2"], "action": "break_start", "reason_id": r["صلاة"], "note": "نسي يبصم"}).status_code == 200
    assert ok({"employee_id": ids["w3"], "action": "check_in"}).status_code == 200
    assert ok({"employee_id": ids["w3"], "action": "break_end"}).status_code == 409
    assert ok({"employee_id": ids["acc"], "action": "check_out"}).status_code == 404   # قسم ثاني

    b = tc.get("/api/supervisor/board", headers=sup).json()
    assert [x["name"] for x in b["outside"]] == ["عامل ثاني"]
    assert b["recent"][0]["recorded_by_name"] == "مشرف الموظفين"
    with db.connect() as c:
        ev = c.execute("SELECT source, recorded_by, note FROM attendance_events WHERE employee_id = ? ORDER BY id DESC",
                       (ids["w2"],)).fetchone()
    assert tuple(ev) == ("supervisor", ids["sup"], "نسي يبصم")


def test_supervisor_gets_overdue_alerts(setup):
    tc, ids, r = setup
    now = db.utcnow()
    with db.connect() as c:
        db.record_punch(c, ids["w1"], "check_in", now - timedelta(hours=2))
        db.record_punch(c, ids["w1"], "break_start", now - timedelta(minutes=20), reason_id=r["دورة مياه"])
    notify.run_checks(now)
    with db.connect() as c:
        to = {x[0] for x in c.execute("SELECT employee_id FROM notifications WHERE kind = 'exit_overdue'")}
    assert ids["sup"] in to and ids["w1"] in to


def test_hr_can_make_supervisor(setup):
    tc, ids, r = setup
    hr = auth(tc, "1")
    emp = next(e for e in tc.get("/api/admin/employees", headers=hr).json() if e["code"] == "4")
    assert tc.put(f"/api/admin/employees/{emp['id']}", json={**emp, "role": "supervisor", "scope": "all"},
                  headers=hr).status_code == 200
    b = tc.get("/api/supervisor/board", headers=auth(tc, "4")).json()
    assert b["scope"] == "all"


def test_old_database_migrated(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE employees (id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
          pin_salt TEXT NOT NULL, pin_hash TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'employee' CHECK (role IN ('employee','manager','hr')),
          active INTEGER NOT NULL DEFAULT 1);
        INSERT INTO employees (code, name, pin_salt, pin_hash, role) VALUES ('9', 'قديم', 's', 'h', 'manager');
    """)
    old.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db()
    with db.connect() as c:
        assert c.execute("SELECT name, role FROM employees").fetchone()["role"] == "manager"
        c.execute("UPDATE employees SET role = 'supervisor'")
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
