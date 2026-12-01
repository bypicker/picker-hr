"""استيراد الموظفين من Excel + تغيير الرمز الإجباري (بيانات وهمية)."""
import io
from datetime import date, datetime

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app import config, db


def master_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "نشط"
    ws.append(["", "0000-0999\nالإدارة"])
    ws.append([])
    ws.append(["م", "الرقم الوظيفي", "اسم الموظف (بالعربية)", "رقم الواتساب", "الرقم الشخصي", "القسم",
               "المسمى الوظيفى ", "البريد الإلكتروني (الرسمي للعمل)", "تاريخ بداية العلاقة التعاقدية",
               "رصيد الإجازة السنوية"])
    ws.append([1, "0007", "سالم أحمد", "0500000001", "0551112233", "صالة الإنتاج", "خباز", "s@x.com",
               datetime(2024, 3, 1), 12.5])
    ws.append([2, 9009, "عامل بدون جوال", "", "", "صالة الإنتاج", "مساعد خط", "", "1445-02-01", None])
    ws.append([3, "90A", "رقم غلط", "", "0559998877", "", "", "", None, None])
    ws.append([4, "", "", "", "", "", "", "", None, None])              # صف فاضي
    ws2 = wb.create_sheet("غير نشط")
    ws2.append(["م", "الرقم الوظيفي", "اسم الموظف (بالعربية)", "الرقم الشخصي", "القسم"])
    ws2.append([1, "1002", "موظف سابق", "0567778899", "المبيعات"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def tc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "i.sqlite3")
    db.init_db()
    with db.connect() as c:
        db.create_employee(c, "1", "مدير الموارد", "4826", role="hr")
        db.create_employee(c, "2", "أخصائي", "4826", role="hr_specialist")
        db.create_employee(c, "3", "تيم ليدر", "4826", role="supervisor")
    from app.main import app
    with TestClient(app) as client:
        yield client


def auth(tc, code, pin="4826"):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": pin}).json()["token"]}


def test_preview_then_import(tc):
    h = auth(tc, "2")                                   # الأخصائي يقدر يستورد
    assert tc.post("/api/admin/import/employees", content=master_xlsx(), headers=auth(tc, "3")).status_code == 403
    p = tc.post("/api/admin/import/employees?dry_run=true", content=master_xlsx(), headers=h).json()
    assert p["totals"] == {"create": 3, "update": 0, "skip": 0, "error": 1, "archive": 1}
    rows = {r["code"] or r["name"]: r for r in p["rows"]}
    assert rows["0007"]["pin_source"] == "mobile" and rows["0007"]["mobile"] == "•••2233"   # الشخصي قبل الواتساب
    assert rows["9009"]["pin_source"] == "random" and "هجري" in " ".join(rows["9009"]["warnings"])
    assert rows["رقم غلط"]["action"] == "error"
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 3      # المعاينة ما تحفظ

    r = tc.post("/api/admin/import/employees?dry_run=false", content=master_xlsx(), headers=h).json()
    assert r["totals"]["create"] == 3 and len(r["random_pins"]) == 1
    rnd = r["random_pins"][0]
    with db.connect() as c:
        e = c.execute("SELECT * FROM employees WHERE code = '0007'").fetchone()
        assert (e["department"], e["job_title"], e["email"], e["hire_date"], e["must_change_pin"]) == \
            ("صالة الإنتاج", "خباز", "s@x.com", "2024-03-01", 1)
        old = c.execute("SELECT active FROM employees WHERE code = '1002'").fetchone()
        assert old["active"] == 0                                                    # أرشيف
    bal = tc.get(f"/api/admin/employees/{e['id']}/balance?year={date.today().year}", headers=auth(tc, "1")).json()
    assert bal["available"] == 12.5                                                   # الرصيد الافتتاحي
    assert tc.post("/api/auth/login", json={"code": "0007", "pin": "2233"}).status_code == 200
    assert tc.post("/api/auth/login", json={"code": "9009", "pin": rnd["pin"]}).status_code == 200
    assert tc.post("/api/auth/login", json={"code": "1002", "pin": "8899"}).status_code == 401   # مؤرشف

    # إعادة الاستيراد = تحديث بدون لمس الرمز
    r = tc.post("/api/admin/import/employees?dry_run=false", content=master_xlsx(), headers=h).json()
    assert r["totals"]["update"] == 3 and r["totals"]["create"] == 0
    assert tc.post("/api/auth/login", json={"code": "0007", "pin": "2233"}).status_code == 200


def test_include_inactive_off_and_bad_file(tc):
    h = auth(tc, "1")
    p = tc.post("/api/admin/import/employees?dry_run=true&include_inactive=false", content=master_xlsx(), headers=h).json()
    assert p["totals"]["skip"] == 1
    assert tc.post("/api/admin/import/employees", content=b"not excel", headers=h).status_code == 422
    assert tc.post("/api/admin/import/employees", content=b"", headers=h).status_code == 422


def test_forced_pin_change(tc):
    h = auth(tc, "1")
    emp = tc.post("/api/admin/employees", json={"code": "50", "name": "جديد", "pin": "7391", "mobile": "0551234567"},
                  headers=h).json()
    lg = tc.post("/api/auth/login", json={"code": "50", "pin": "7391"}).json()
    assert lg["employee"]["must_change_pin"] is True
    eh = {"Authorization": "Bearer " + lg["token"]}
    bad = lambda new, cur="7391": tc.post("/api/auth/pin", json={"current_pin": cur, "new_pin": new}, headers=eh)  # noqa: E731
    assert bad("4567").json()["detail"] == "لا تستخدم أرقاماً من رقم جوالك"
    assert bad("0000").status_code == 422 and bad("12a4").status_code == 422
    assert bad("7391").json()["detail"] == "اختر رمزاً مختلفاً عن الرمز الحالي"
    assert bad("9182", cur="0000").status_code == 401
    ok = bad("9182")
    assert ok.status_code == 200 and ok.json()["employee"]["must_change_pin"] is False
    assert tc.get("/api/attendance/today", headers=eh).status_code == 401              # الجلسات القديمة انتهت
    assert tc.get("/api/attendance/today", headers={"Authorization": "Bearer " + ok.json()["token"]}).status_code == 200
    # الموارد البشرية تعيد تعيين الرمز ← لازم يغيّره مرة ثانية
    tc.put(f"/api/admin/employees/{emp['id']}", json={**emp, "pin": "6655"}, headers=h)
    assert tc.post("/api/auth/login", json={"code": "50", "pin": "6655"}).json()["employee"]["must_change_pin"] is True


def test_cannot_archive_yourself_or_touch_manager(tc):
    with db.connect() as c:
        c.execute("UPDATE employees SET code = '1002' WHERE code = '2'")     # الأخصائي رقمه = موظف مؤرشف في الملف
        c.execute("UPDATE employees SET code = '0007' WHERE code = '1'")     # المدير رقمه = موظف في الملف
    p = tc.post("/api/admin/import/employees?dry_run=false", content=master_xlsx(), headers=auth(tc, "1002")).json()
    rows = {r["code"]: r for r in p["rows"] if r["code"]}
    assert rows["1002"]["action"] == "error" and "حسابك" in rows["1002"]["errors"][0]
    assert rows["0007"]["action"] == "error"
    assert tc.get("/api/admin/employees", headers=auth(tc, "1002")).status_code == 200   # ما انطرد


def test_import_links_direct_managers(tc):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "نشط"
    ws.append(["الرقم الوظيفي", "اسم الموظف (بالعربية)", "الرقم الشخصي", "المدير المباشر"])
    ws.append(["0003", "نورة سعد آل ماطر", "0551000001", "0001"])        # مديرها في صف بعدها
    ws.append(["9001", "عامل أول", "0551000002", "0003"])                  # بالرقم الوظيفي
    ws.append(["9002", "عامل ثاني", "0551000003", "نوره سعد ال ماطر"])     # بالاسم (بإملاء مختلف)
    ws.append(["9003", "عامل ثالث", "0551000004", "شخص غير موجود"])
    ws.append(["0001", "المدير التنفيذي", "0551000005", "0001"])           # نفسه
    buf = io.BytesIO()
    wb.save(buf)
    r = tc.post("/api/admin/import/employees?dry_run=false", content=buf.getvalue(), headers=auth(tc, "1")).json()
    warn = {x["code"]: " ".join(x["warnings"]) for x in r["rows"]}
    assert "غير موجود" in warn["9003"] and "نفسه" in warn["0001"]
    with db.connect() as c:
        m = {row["code"]: row["mgr"] for row in c.execute(
            "SELECT e.code, m.code AS mgr FROM employees e LEFT JOIN employees m ON m.id = e.manager_id")}
    assert (m["0003"], m["9001"], m["9002"], m["9003"], m["0001"]) == ("0001", "0003", "0003", None, None)
