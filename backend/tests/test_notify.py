from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import link_managers
from app import config, db, notify
from app.workday import at

D = date(2026, 10, 12)  # الاثنين — يوم دوام


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "n.sqlite3")
    db.init_db()
    with db.connect() as c:
        ids = {
            "hr": db.create_employee(c, "1", "موارد", "1234", department="الموارد البشرية", role="hr"),
            "mgr": db.create_employee(c, "2", "مدير الإنتاج", "1234", department="الإنتاج", role="manager"),
            "fin_mgr": db.create_employee(c, "5", "مدير المالية", "1234", department="المالية", role="manager"),
            "emp": db.create_employee(c, "3", "عامل", "1234", department="الإنتاج"),
            "acc": db.create_employee(c, "4", "محاسب", "1234", department="المالية"),
        }
        link_managers(c)
    from app.main import app
    with TestClient(app) as client:
        yield client, ids


def auth(tc, code):
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def inbox(employee_id, kind=None):
    with db.connect() as c:
        sql = "SELECT * FROM notifications WHERE employee_id = ?" + (" AND kind = ?" if kind else "")
        return c.execute(sql, (employee_id, kind) if kind else (employee_id,)).fetchall()


def future_sunday(days=10):
    d = db.local_date(db.utcnow()) + timedelta(days=days)
    while d.weekday() != 6:
        d += timedelta(days=1)
    return d.isoformat()


# ---------- الطلبات ----------

def test_new_request_goes_to_department_manager_and_hr(setup):
    tc, ids = setup
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": future_sunday()}, headers=auth(tc, "3")).json()
    assert len(inbox(ids["mgr"], "request_new")) == 1       # أولاً: المدير المباشر
    assert inbox(ids["hr"], "request_new") == []              # الموارد البشرية بعد موافقته
    assert inbox(ids["fin_mgr"]) == [] and inbox(ids["emp"]) == []
    assert "عامل" in inbox(ids["mgr"])[0]["title"]
    # القرار يوصل للموظف
    tc.post(f"/api/admin/leaves/{r['id']}/decision", json={"decision": "rejected", "note": "ضغط عمل"}, headers=auth(tc, "2"))
    got = inbox(ids["emp"], "request_rejected")
    assert len(got) == 1 and "ضغط عمل" in got[0]["body"]


def test_notifications_api_and_mark_read(setup):
    tc, ids = setup
    with db.connect() as c:
        notify.notify(c, ids["emp"], "x", "أول")
        notify.notify(c, ids["emp"], "x", "ثاني")
        assert notify.notify(c, ids["emp"], "x", "مكرر", dedupe_key="k") and not notify.notify(c, ids["emp"], "x", "مكرر", dedupe_key="k")
    h = auth(tc, "3")
    r = tc.get("/api/notifications", headers=h).json()
    assert r["unread"] == 3 and r["items"][0]["title"] == "مكرر"
    tc.post("/api/notifications/read", json={"ids": [r["items"][0]["id"]]}, headers=h)
    assert tc.get("/api/notifications", headers=h).json()["unread"] == 2
    tc.post("/api/notifications/read", json={}, headers=h)
    assert tc.get("/api/notifications", headers=h).json()["unread"] == 0
    # ما يشوف إشعارات غيره
    assert tc.get("/api/notifications", headers=auth(tc, "4")).json()["items"] == []


def test_requests_notifications_can_be_disabled(setup):
    tc, ids = setup
    hr = auth(tc, "1")
    assert tc.put("/api/admin/notifications", json={"requests": False}, headers=hr).status_code == 200
    tc.post("/api/leaves", json={"kind": "leave", "start_date": future_sunday()}, headers=auth(tc, "3"))
    assert inbox(ids["mgr"]) == []


# ---------- الفحوصات الدورية ----------

def test_absent_alert_after_threshold_once_with_manager_digest(setup):
    tc, ids = setup
    before = at(D, "08:40")   # 08:00 + سماح 15 + 30 = 08:45
    after = at(D, "08:50")
    assert notify.run_checks(before)["absent"] == 0
    s = notify.run_checks(after)
    assert s["absent"] == 5 and s["absent_digest"] >= 1
    digest = inbox(ids["mgr"], "absent_digest")
    text = digest[0]["title"] + " " + digest[0]["body"]
    assert len(digest) == 1 and "عامل" in text and "محاسب" not in text
    assert notify.run_checks(after + timedelta(minutes=5))["absent"] == 0    # بدون تكرار


def test_absent_alert_skips_attended_leave_and_holiday(setup):
    tc, ids = setup
    with db.connect() as c:
        db.record_punch(c, ids["emp"], "check_in", at(D, "07:58"))
        c.execute("INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, status, created_at)"
                  " VALUES (?, 'leave', 'annual', ?, ?, 'approved', '2026-10-01')", (ids["acc"], D.isoformat(), D.isoformat()))
    notify.run_checks(at(D, "09:00"))
    assert inbox(ids["emp"], "absent") == [] and inbox(ids["acc"], "absent") == []
    assert len(inbox(ids["mgr"], "absent")) == 1     # المدير نفسه ما بصم
    with db.connect() as c:
        c.execute("INSERT INTO holidays (date, name) VALUES (?, 'عطلة')", ((D + timedelta(days=1)).isoformat(),))
    assert notify.run_checks(at(D + timedelta(days=1), "09:00"))["absent"] == 0


def test_break_over_and_forgot_checkout(setup):
    tc, ids = setup
    with db.connect() as c:
        db.record_punch(c, ids["emp"], "check_in", at(D, "08:00"))
        db.record_punch(c, ids["emp"], "break_start", at(D, "12:00"))
    assert notify.run_checks(at(D, "12:50"))["break_over"] == 0
    assert notify.run_checks(at(D, "13:05"))["break_over"] == 1
    with db.connect() as c:
        db.record_punch(c, ids["emp"], "break_end", at(D, "13:10"))
    # 08:00 + 10 ساعات + ساعة بريك + ساعتين مهلة = 21:00
    assert notify.run_checks(at(D, "20:30"))["forgot_checkout"] == 0
    assert notify.run_checks(at(D, "21:05"))["forgot_checkout"] == 1
    assert notify.run_checks(at(D, "22:00"))["forgot_checkout"] == 0


# ---------- الإيميل ----------

def test_email_sent_when_configured(setup, monkeypatch):
    tc, ids = setup
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None): sent.append(("connect", host, port))
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): sent.append(("tls",))
        def login(self, u, p): sent.append(("login", u))
        def send_message(self, m): sent.append(("msg", m["To"], m["Subject"]))

    class SyncThread:
        def __init__(self, target, args, daemon=None): self.t, self.a = target, args
        def start(self): self.t(*self.a)

    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "SMTP_USER", "hr@example.com")
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.threading, "Thread", SyncThread)
    with db.connect() as c:
        c.execute("UPDATE employees SET email = 'worker@example.com' WHERE id = ?", (ids["emp"],))
        nid = notify.notify(c, ids["emp"], "x", "تم اعتماد طلبك", "إجازة")
        notify.notify(c, ids["acc"], "x", "بدون إيميل")
    assert ("msg", "worker@example.com", "بيكر · تم اعتماد طلبك") in sent and ("tls",) in sent
    assert sum(1 for s in sent if s[0] == "msg") == 1
    with db.connect() as c:
        assert c.execute("SELECT emailed_at FROM notifications WHERE id = ?", (nid,)).fetchone()[0]


def test_employee_email_validation(setup):
    tc, ids = setup
    hr = auth(tc, "1")
    emp = next(e for e in tc.get("/api/admin/employees", headers=hr).json() if e["code"] == "3")
    body = {k: emp[k] for k in ("code", "name", "role", "allow_mobile", "scope", "active")}
    assert tc.put(f"/api/admin/employees/{emp['id']}", json={**body, "email": "bad"}, headers=hr).status_code == 422
    assert tc.put(f"/api/admin/employees/{emp['id']}", json={**body, "email": "a@b.co"}, headers=hr).json()["email"] == "a@b.co"
