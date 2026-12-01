"""اختبارات الربط مع أودو 18 حقيقي (تتخطى لو ما فيه أودو شغال).

    PICKER_TEST_ODOO=http://localhost:8069  PICKER_TEST_ODOO_DB=picker_test
"""
import os
import secrets
import urllib.request
from datetime import date, timedelta

import pytest

from app import db, odoo_sync
from tests.test_admin import auth, tc  # noqa: F401

URL = os.environ.get("PICKER_TEST_ODOO", "http://localhost:8069")
DB = os.environ.get("PICKER_TEST_ODOO_DB", "picker_test")
USER = os.environ.get("PICKER_TEST_ODOO_USER", "admin")
KEY = os.environ.get("PICKER_TEST_ODOO_KEY", "admin")


def _up():
    try:
        urllib.request.urlopen(f"{URL}/web/login", timeout=3)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _up(), reason="ما فيه أودو للاختبار")


@pytest.fixture
def odoo():
    o = odoo_sync.Odoo(URL, DB, USER, KEY)
    o.login()
    return o


def flexible_calendar(odoo):
    """الجدول اللي ننصح فيه: ساعات مرنة 10 ساعات — بدون استراحة غداء يخصمها أودو."""
    found = odoo.search_read("resource.calendar", [["name", "=", "Picker مرن 10"]], ["id"], limit=1)
    if found:
        return found[0]["id"]
    return odoo.call("resource.calendar", "create", {"name": "Picker مرن 10", "flexible_hours": True,
                                                     "hours_per_day": 10, "full_time_required_hours": 50,
                                                     "tz": "Asia/Riyadh"})


@pytest.fixture
def linked(tc, odoo):  # noqa: F811
    hr = auth(tc, "1")
    r = tc.put("/api/admin/odoo", json={"url": URL + "/odoo", "db": DB, "user": USER, "api_key": KEY}, headers=hr)
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] and r.json()["has_key"] and "api_key" not in r.json()
    return hr


def test_existing_platform_employees_created_in_odoo_on_link(tc, linked, odoo):  # noqa: F811
    with db.connect() as c:
        oid = c.execute("SELECT odoo_employee_id FROM employees WHERE code = '3'").fetchone()[0]
    assert oid is None   # قبل أول مزامنة
    tc.post("/api/admin/odoo/sync", headers=linked)
    with db.connect() as c:
        oid = c.execute("SELECT odoo_employee_id FROM employees WHERE code = '3'").fetchone()[0]
    assert oid and odoo.call("hr.employee", "read", [oid], ["name"])[0]["name"] == "عامل"
    # ما ينوقف بالغلط في نفس المزامنة، ولا في اللي بعدها
    tc.post("/api/admin/odoo/sync", headers=linked)
    assert tc.post("/api/auth/login", json={"code": "3", "pin": "1234"}).status_code == 200
    assert tc.get("/api/admin/settings", headers=linked).status_code == 200
    odoo.call("hr.employee", "unlink", [oid])   # تنظيف عشان ما يتعارض الرقم مع التشغيل الجاي


def test_wrong_key_rejected_and_not_saved(tc, odoo):  # noqa: F811
    hr = auth(tc, "1")
    r = tc.put("/api/admin/odoo", json={"url": URL, "db": DB, "user": USER, "api_key": "wrong"}, headers=hr)
    assert r.status_code == 502
    assert tc.get("/api/admin/odoo", headers=hr).json()["enabled"] is False
    assert tc.post("/api/admin/odoo/test", json={"url": URL, "db": DB, "user": USER, "api_key": KEY},
                   headers=hr).json()["version"].startswith("18")


def test_employees_from_odoo(tc, linked, odoo):  # noqa: F811
    code = str(secrets.randbelow(10**8) + 10**8)
    dept = odoo.call("hr.department", "create", {"name": f"صالة {code}"})
    oid = odoo.call("hr.employee", "create", {"name": "موظف من أودو", "barcode": code, "pin": "5678",
                                              "department_id": dept, "job_title": "خباز"})
    res = tc.post("/api/admin/odoo/sync", headers=linked).json()
    assert "error" not in res["result"]["employees"], res
    emp = tc.post("/api/auth/login", json={"code": code, "pin": "5678"})
    assert emp.status_code == 200
    with db.connect() as c:
        row = c.execute("SELECT * FROM employees WHERE odoo_employee_id = ?", (oid,)).fetchone()
    assert row["department"] == f"صالة {code}" and row["job_title"] == "خباز"

    # تعديل في أودو (اسم + رمز) يوصل للمنصة
    odoo.call("hr.employee", "write", [oid], {"name": "اسم جديد", "pin": "9999"})
    tc.post("/api/admin/odoo/sync", headers=linked)
    assert tc.post("/api/auth/login", json={"code": code, "pin": "9999"}).status_code == 200
    # أرشفة في أودو = إيقاف في المنصة
    odoo.call("hr.employee", "write", [oid], {"active": False})
    tc.post("/api/admin/odoo/sync", headers=linked)
    assert tc.post("/api/auth/login", json={"code": code, "pin": "9999"}).status_code == 401


def test_employee_created_in_platform_goes_to_odoo(tc, linked, odoo):  # noqa: F811
    code = str(secrets.randbelow(10**8) + 2 * 10**8)
    r = tc.post("/api/admin/employees", json={"code": code, "name": "من المنصة", "pin": "4321",
                                              "department": "التغليف", "job_title": "مغلّف"}, headers=linked)
    assert r.status_code == 200, r.text
    found = odoo.search_read("hr.employee", [["barcode", "=", code]], ["name", "pin", "department_id", "job_title"])
    assert found and found[0]["pin"] == "4321" and found[0]["department_id"][1].endswith("التغليف")
    # التعديل كذلك
    body = {**r.json(), "name": "اسم معدّل", "pin": None}
    assert tc.put(f"/api/admin/employees/{body['id']}", json=body, headers=linked).status_code == 200
    assert odoo.call("hr.employee", "read", [found[0]["id"]], ["name"])[0]["name"] == "اسم معدّل"
    # المزامنة بعدها ما ترجّع شي قديم
    tc.post("/api/admin/odoo/sync", headers=linked)
    assert tc.post("/api/auth/login", json={"code": code, "pin": "4321"}).status_code == 200


def test_odoo_down_blocks_employee_save(tc, linked):  # noqa: F811
    with db.connect() as c:
        db.set_setting(c, "odoo_url", "http://127.0.0.1:9")   # ما فيه شي على هالمنفذ
    r = tc.post("/api/admin/employees", json={"code": "777", "name": "x", "pin": "1234"}, headers=linked)
    assert r.status_code == 502
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM employees WHERE code = '777'").fetchone() is None


def test_attendance_segments_pushed(tc, linked, odoo):  # noqa: F811
    code = str(secrets.randbelow(10**8) + 3 * 10**8)
    r = tc.post("/api/admin/employees", json={"code": code, "name": "حضور", "pin": "1234"}, headers=linked)
    eid, oid = r.json()["id"], None
    now = db.utcnow().replace(microsecond=0)
    t0 = now - timedelta(hours=6)
    with db.connect() as c:
        oid = c.execute("SELECT odoo_employee_id FROM employees WHERE id = ?", (eid,)).fetchone()[0]
        odoo.call("hr.employee", "write", [oid], {"resource_calendar_id": flexible_calendar(odoo)})
        db.record_punch(c, eid, "check_in", t0, source="kiosk")
        db.record_punch(c, eid, "break_start", t0 + timedelta(hours=2), source="kiosk")
        ev = db.record_punch(c, eid, "break_end", t0 + timedelta(hours=2, minutes=40), source="kiosk")
    odoo_sync.sync_day(eid, ev.work_date)
    recs = odoo.search_read("hr.attendance", [["employee_id", "=", oid]], ["check_in", "check_out", "in_mode"],
                            order="check_in")
    assert len(recs) == 2 and recs[0]["check_out"] and recs[1]["check_out"] is False
    assert recs[0]["in_mode"] == "kiosk"
    with db.connect() as c:
        db.record_punch(c, eid, "check_out", now - timedelta(minutes=5), source="kiosk")
    # فشل الإرسال الفوري؟ المزامنة الدورية تكمّل
    tc.post("/api/admin/odoo/sync", headers=linked)
    recs = odoo.search_read("hr.attendance", [["employee_id", "=", oid]], ["check_out", "worked_hours"])
    assert all(r["check_out"] for r in recs)
    total = sum(r["worked_hours"] for r in recs)
    assert abs(total - (6 - 40 / 60 - 5 / 60)) < 0.02   # البريك ما ينحسب


def test_local_holidays_pushed_on_link(tc, odoo):  # noqa: F811
    d = date.today() + timedelta(days=150 + secrets.randbelow(40))
    with db.connect() as c:
        for i in range(3):
            c.execute("INSERT INTO holidays (date, name) VALUES (?, 'عيد قبل الربط')", ((d + timedelta(days=i)).isoformat(),))
    hr = auth(tc, "1")
    tc.put("/api/admin/odoo", json={"url": URL, "db": DB, "user": USER, "api_key": KEY}, headers=hr)
    tc.post("/api/admin/odoo/sync", headers=hr)
    with db.connect() as c:
        ids = {r[0] for r in c.execute("SELECT odoo_id FROM holidays WHERE name = 'عيد قبل الربط'")}
        assert c.execute("SELECT COUNT(*) FROM holidays WHERE name = 'عيد قبل الربط'").fetchone()[0] == 3
    assert len(ids) == 1 and None not in ids
    rec = odoo.call("resource.calendar.leaves", "read", list(ids), ["date_from", "date_to"])[0]
    odoo.call("resource.calendar.leaves", "unlink", list(ids))
    assert rec["date_from"].startswith((d - timedelta(days=1)).isoformat())   # منتصف الليل بتوقيت الرياض = 21:00 UTC


def test_holidays_both_ways(tc, linked, odoo):  # noqa: F811
    d = date.today() + timedelta(days=200 + secrets.randbelow(100))
    r = tc.post("/api/admin/holidays", json={"date": d.isoformat(), "name": "عطلة من المنصة", "days": 2},
                headers=linked)
    assert r.json()["added"] == 2
    with db.connect() as c:
        rows = c.execute("SELECT * FROM holidays WHERE name = 'عطلة من المنصة'").fetchall()
    assert len(rows) == 2 and rows[0]["odoo_id"] and rows[0]["odoo_id"] == rows[1]["odoo_id"]
    assert odoo.call("resource.calendar.leaves", "search_count", [["id", "=", rows[0]["odoo_id"]]]) == 1
    assert tc.delete(f"/api/admin/holidays/{rows[0]['id']}", headers=linked).status_code == 200
    assert odoo.call("resource.calendar.leaves", "search_count", [["id", "=", rows[0]["odoo_id"]]]) == 0
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM holidays WHERE name = 'عطلة من المنصة'").fetchone()[0] == 0

    # عطلة مضافة في أودو تنزل للمنصة
    with db.connect() as c:
        hid = odoo_sync.push_holiday(c, "اليوم الوطني (أودو)", d + timedelta(days=10), 1)
    tc.post("/api/admin/odoo/sync", headers=linked)
    with db.connect() as c:
        row = c.execute("SELECT * FROM holidays WHERE odoo_id = ?", (hid,)).fetchone()
    assert row and row["date"] == (d + timedelta(days=10)).isoformat() and row["source"] == "odoo"
    odoo.call("resource.calendar.leaves", "unlink", [hid])
    tc.post("/api/admin/odoo/sync", headers=linked)
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM holidays WHERE odoo_id = ?", (hid,)).fetchone() is None


def test_schedule_with_lunch_is_flagged(tc, linked, odoo):  # noqa: F811
    code = str(secrets.randbelow(10**8) + 4 * 10**8)
    r = tc.post("/api/admin/employees", json={"code": code, "name": "جدول", "pin": "1234"}, headers=linked)
    with db.connect() as c:
        oid = c.execute("SELECT odoo_employee_id FROM employees WHERE id = ?", (r.json()["id"],)).fetchone()[0]
    std = odoo.search_read("resource.calendar", [["flexible_hours", "=", False]], ["id"], limit=1)[0]["id"]
    others = [e["id"] for e in odoo.search_read("hr.employee", [["id", "!=", oid]], ["id"])]
    odoo.call("hr.employee", "write", others, {"resource_calendar_id": flexible_calendar(odoo)})
    odoo.call("hr.employee", "write", [oid], {"resource_calendar_id": std})
    res = tc.post("/api/admin/odoo/sync", headers=linked).json()
    assert res["result"]["schedule"]["lunch"] >= 1
    assert res["log"][0]["kind"] == "schedule" and not res["log"][0]["ok"]
    # ما يتكرر نفس التنبيه كل مزامنة
    tc.post("/api/admin/odoo/sync", headers=linked)
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM sync_log WHERE kind = 'schedule'").fetchone()[0] == 1
    odoo.call("hr.employee", "write", [oid], {"resource_calendar_id": flexible_calendar(odoo)})
    res = tc.post("/api/admin/odoo/sync", headers=linked).json()
    assert res["result"]["schedule"]["lunch"] == 0 and res["log"][0]["ok"]


def test_pin_change_reaches_odoo_and_survives_sync(tc, linked, odoo):  # noqa: F811
    code = str(secrets.randbelow(10**8) + 5 * 10**8)
    r = tc.post("/api/admin/employees", json={"code": code, "name": "رمز", "pin": "7391", "mobile": "0551234567"},
                headers=linked)
    assert r.status_code == 200, r.text
    oid = odoo.search_read("hr.employee", [["barcode", "=", code]], ["id", "mobile_phone"])[0]
    assert oid["mobile_phone"] == "0551234567"
    tok = tc.post("/api/auth/login", json={"code": code, "pin": "7391"}).json()["token"]
    ch = tc.post("/api/auth/pin", json={"current_pin": "7391", "new_pin": "9182"},
                 headers={"Authorization": f"Bearer {tok}"})
    assert ch.status_code == 200, ch.text
    assert odoo.call("hr.employee", "read", [oid["id"]], ["pin"])[0]["pin"] == "9182"
    tc.post("/api/admin/odoo/sync", headers=linked)          # المزامنة ما ترجّع الرمز القديم
    assert tc.post("/api/auth/login", json={"code": code, "pin": "9182"}).status_code == 200
    assert tc.post("/api/auth/login", json={"code": code, "pin": "7391"}).status_code == 401


def test_direct_manager_syncs_both_ways(tc, linked, odoo):  # noqa: F811
    base = secrets.randbelow(10**7) + 6 * 10**8
    hr = linked
    boss = tc.post("/api/admin/employees", json={"code": str(base), "name": "مدير", "pin": "7391", "role": "manager"},
                   headers=hr).json()
    w = tc.post("/api/admin/employees", json={"code": str(base + 1), "name": "عامل", "pin": "7391",
                                              "manager_id": boss["id"]}, headers=hr)
    assert w.status_code == 200, w.text
    o = {e["barcode"]: e for e in odoo.search_read("hr.employee", [["barcode", "in", [str(base), str(base + 1)]]],
                                                    ["id", "barcode", "parent_id"])}
    assert o[str(base + 1)]["parent_id"][0] == o[str(base)]["id"]               # المنصة ← أودو
    other = tc.post("/api/admin/employees", json={"code": str(base + 2), "name": "مدير ثاني", "pin": "7391",
                                                  "role": "manager"}, headers=hr).json()
    oid_other = odoo.search_read("hr.employee", [["barcode", "=", str(base + 2)]], ["id"])[0]["id"]
    odoo.call("hr.employee", "write", [o[str(base + 1)]["id"]], {"parent_id": oid_other})   # تغيّر في أودو
    tc.post("/api/admin/odoo/sync", headers=hr)
    with db.connect() as c:
        assert c.execute("SELECT manager_id FROM employees WHERE code = ?", (str(base + 1),)).fetchone()[0] == other["id"]
