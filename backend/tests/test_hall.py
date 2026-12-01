from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import link_managers
from app import config, db, notify
from app.attendance import summarize
from app.workday import at

D = date(2026, 10, 12)  # الاثنين


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "h.sqlite3")
    db.init_db()
    with db.connect() as c:
        ids = {
            "hr": db.create_employee(c, "1", "موارد", "1234", department="الموارد البشرية", role="hr"),
            "sup": db.create_employee(c, "2", "مشرف الإنتاج", "1234", department="الإنتاج", role="manager"),
            "w": db.create_employee(c, "3", "عامل", "1234", department="الإنتاج"),
            "acc": db.create_employee(c, "4", "محاسب", "1234", department="المالية"),
        }
        r = {x["name"]: x["id"] for x in c.execute("SELECT id, name FROM exit_reasons")}
        link_managers(c)
    from app.main import app
    with TestClient(app) as client:
        yield client, ids, r


def auth(tc, code):
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def day(emp_id):
    with db.connect() as c:
        return db.day_events(c, emp_id, D)


def test_default_reasons_seeded(setup):
    tc, ids, r = setup
    assert set(r) == {"استراحة", "دورة مياه", "صلاة", "استلام مواد", "مهمة من قائد الفريق"}
    lst = tc.get("/api/exit-reasons", headers=auth(tc, "3")).json()
    assert next(x for x in lst if x["name"] == "استلام مواد")["counts_as_work"] is True
    assert next(x for x in lst if x["is_default"])["name"] == "استراحة"


def test_work_exit_not_deducted_personal_exit_deducted(setup):
    tc, ids, r = setup
    w = ids["w"]
    with db.connect() as c:
        p = lambda a, t, **m: db.record_punch(c, w, a, at(D, t), "kiosk", **m)  # noqa: E731
        p("check_in", "08:00")
        p("break_start", "10:00", reason_id=r["دورة مياه"]); p("break_end", "10:12")      # 12 د تنخصم
        p("break_start", "11:00", reason_id=r["استلام مواد"]); p("break_end", "11:30")   # 30 د عمل
        p("break_start", "13:00"); p("break_end", "13:40")                                 # بريك افتراضي
        p("check_out", "18:00")
    s = summarize(day(w), at(D, "19:00"), 36000, 3600)
    assert s["worked_seconds"] == 10 * 3600 - (12 + 40) * 60
    assert s["break_seconds"] == (12 + 40) * 60
    assert s["outside_seconds"] == (12 + 30 + 40) * 60
    assert s["exit_count"] == 3
    reasons = [e["reason"] for e in s["events"] if e["action"] == "break_start"]
    assert reasons == ["دورة مياه", "استلام مواد", "استراحة"]


def test_odoo_segments_continue_through_work_exit(setup):
    from app.attendance import work_segments
    tc, ids, r = setup
    w = ids["w"]
    with db.connect() as c:
        db.record_punch(c, w, "check_in", at(D, "08:00"))
        db.record_punch(c, w, "break_start", at(D, "09:00"), reason_id=r["مهمة من قائد الفريق"])
        db.record_punch(c, w, "break_end", at(D, "09:20"))
        db.record_punch(c, w, "break_start", at(D, "12:00"))
        db.record_punch(c, w, "break_end", at(D, "13:00"))
        db.record_punch(c, w, "check_out", at(D, "18:00"))
    segs = work_segments(day(w))
    assert [(s.start.astimezone(config.TIMEZONE).strftime("%H:%M"), s.end.astimezone(config.TIMEZONE).strftime("%H:%M"))
            for s in segs] == [("08:00", "12:00"), ("13:00", "18:00")]


def test_kiosk_exit_with_reason_and_invalid_reason(setup):
    tc, ids, r = setup
    with db.connect() as c:
        _, tok = db.create_device(c, "باب الصالة", None)
    dev = {"X-Device-Token": tok}
    s = tc.post("/api/kiosk/login", json={"code": "3", "pin": "1234"}, headers=dev).json()["token"]
    h = {**dev, "Authorization": f"Bearer {s}"}
    tc.post("/api/attendance/punch", json={"action": "check_in"}, headers=h)
    assert tc.post("/api/attendance/punch", json={"action": "break_start", "reason_id": 999}, headers=h).status_code == 422
    out = tc.post("/api/attendance/punch", json={"action": "break_start", "reason_id": r["صلاة"]}, headers=h).json()
    assert out["current_exit"]["reason"] == "صلاة"


def test_hall_board_and_supervisor_manual_punch(setup):
    tc, ids, r = setup
    sup, hr = auth(tc, "2"), auth(tc, "1")
    # المشرف يسجل حضور ثم خروج بالنيابة
    assert tc.post("/api/admin/punch", json={"employee_id": ids["w"], "action": "check_in"}, headers=sup).status_code == 200
    assert tc.post("/api/admin/punch", json={"employee_id": ids["w"], "action": "break_start",
                                             "reason_id": r["دورة مياه"], "note": "طلع بدون تسجيل"}, headers=sup).status_code == 200
    # حركة غلط
    assert tc.post("/api/admin/punch", json={"employee_id": ids["w"], "action": "check_out"}, headers=sup).status_code == 409
    # خارج نطاقه
    assert tc.post("/api/admin/punch", json={"employee_id": ids["acc"], "action": "check_in"}, headers=sup).status_code == 404
    # لنفسه لا
    assert tc.post("/api/admin/punch", json={"employee_id": ids["sup"], "action": "check_in"}, headers=sup).status_code == 403
    board = tc.get("/api/admin/hall", headers=sup).json()
    assert board["totals"]["outside"] == 1 and board["outside"][0]["reason"] == "دورة مياه"
    with db.connect() as c:
        ev = c.execute("SELECT * FROM attendance_events WHERE action='break_start'").fetchone()
    assert ev["source"] == "supervisor" and ev["recorded_by"] == ids["sup"] and ev["note"] == "طلع بدون تسجيل"
    # الموظف العادي ما يشوف الشاشة
    assert tc.get("/api/admin/hall", headers=auth(tc, "3")).status_code == 403


def test_overdue_exit_notifies_worker_and_supervisor_once(setup):
    tc, ids, r = setup
    w = ids["w"]
    with db.connect() as c:
        db.record_punch(c, w, "check_in", at(D, "07:55"))
        db.record_punch(c, w, "break_start", at(D, "10:00"), reason_id=r["دورة مياه"])  # تنبيه بعد 10 د
    assert notify.run_checks(at(D, "10:08"))["exit_overdue"] == 0
    assert notify.run_checks(at(D, "10:11"))["exit_overdue"] == 1
    assert notify.run_checks(at(D, "10:20"))["exit_overdue"] == 0
    with db.connect() as c:
        kinds = [(x["employee_id"], x["kind"]) for x in c.execute("SELECT * FROM notifications WHERE kind='exit_overdue'")]
    assert (w, "exit_overdue") in kinds and (ids["sup"], "exit_overdue") in kinds
    assert (ids["acc"], "exit_overdue") not in kinds


def test_reason_admin(setup):
    tc, ids, r = setup
    hr = auth(tc, "1")
    assert tc.post("/api/admin/exit-reasons", json={"name": "عيادة", "alert_minutes": 45}, headers=hr).status_code == 200
    assert tc.delete(f"/api/admin/exit-reasons/{r['استراحة']}", headers=hr).status_code == 400   # الافتراضي
    assert tc.delete(f"/api/admin/exit-reasons/{r['صلاة']}", headers=hr).status_code == 200
    names = [x["name"] for x in tc.get("/api/exit-reasons", headers=auth(tc, "3")).json()]
    assert "عيادة" in names and "صلاة" not in names
    assert tc.post("/api/admin/exit-reasons", json={"name": "x", "alert_minutes": 5}, headers=auth(tc, "2")).status_code == 403


def test_monthly_counts_exits(setup):
    from app import report
    tc, ids, r = setup
    with db.connect() as c:
        db.record_punch(c, ids["w"], "check_in", at(D, "08:00"))
        db.record_punch(c, ids["w"], "break_start", at(D, "10:00"), reason_id=r["صلاة"])
        db.record_punch(c, ids["w"], "break_end", at(D, "10:15"))
        db.record_punch(c, ids["w"], "check_out", at(D, "18:15"))
        rep = report.monthly_report(c, 2026, 10, at(date(2026, 11, 29), "12:00"))
    row = next(x for x in rep["employees"] if x["id"] == ids["w"])
    assert row["exit_count"] == 1 and row["outside_seconds"] == 15 * 60
