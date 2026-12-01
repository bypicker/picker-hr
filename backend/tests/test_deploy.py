"""جاهزية السيرفر: حد محاولات الدخول، أول حساب، الهيدرات، والوردية بعد منتصف الليل."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, db


@pytest.fixture
def tc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "d.sqlite3")
    db.init_db()
    with db.connect() as c:
        db.create_employee(c, "1", "موارد", "1234", role="hr")
        db.create_employee(c, "2", "عامل", "1234", department="الإنتاج")
        db.create_employee(c, "3", "مشرف", "1234", department="الإنتاج", role="supervisor")
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client


def login(tc, code, pin):
    return tc.post("/api/auth/login", json={"code": code, "pin": pin})


def test_pin_guessing_locks_the_code(tc):
    for _ in range(5):
        assert login(tc, "2", "0000").status_code == 401
    r = login(tc, "2", "1234")                       # حتى الرمز الصحيح يترفض وقت القفل
    assert r.status_code == 429 and "دقيقة" in r.json()["detail"]
    assert login(tc, "1", "1234").status_code == 200   # باقي الموظفين عادي


def test_success_resets_counter(tc):
    for _ in range(4):
        login(tc, "2", "0000")
    assert login(tc, "2", "1234").status_code == 200
    for _ in range(4):
        assert login(tc, "2", "0000").status_code == 401   # بدأ العد من جديد


def test_many_codes_from_one_address_locks_address(tc):
    for i in range(20):
        login(tc, str(100 + i), "0000")
    assert login(tc, "1", "1234").status_code == 429


def test_kiosk_failures_do_not_lock_quickly(tc):
    with db.connect() as c:
        _, token = db.create_device(c, "الباب", None)
    h = {"X-Device-Token": token}
    for _ in range(4):
        assert tc.post("/api/kiosk/login", json={"code": "2", "pin": "0000"}, headers=h).status_code == 401
    assert tc.post("/api/kiosk/login", json={"code": "1", "pin": "1234"}, headers=h).status_code == 200


def test_security_headers(tc):
    r = tc.get("/api/health")
    assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Cache-Control"] == "no-store"
    assert r.json()["has_employees"] is True


def test_bootstrap_admin_only_on_empty_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "b.sqlite3")
    monkeypatch.setattr(config, "BOOTSTRAP_CODE", "9001")
    monkeypatch.setattr(config, "BOOTSTRAP_PIN", "4826")
    monkeypatch.setattr(config, "BOOTSTRAP_NAME", "سارة")
    db.init_db()
    db.init_db()   # إعادة التشغيل ما تكرر
    with db.connect() as c:
        rows = c.execute("SELECT code, name, role, scope FROM employees").fetchall()
        assert [tuple(r) for r in rows] == [("9001", "سارة", "hr", "all")]
        assert db.verify_employee(c, "9001", "4826") is not None
    # رمز غلط: السيرفر ما يطيح، ويطلع تنبيه
    monkeypatch.setattr(config, "BOOTSTRAP_PIN", "12ab")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "c.sqlite3")
    db.init_db()
    assert db.BOOTSTRAP_ERROR and "PICKER_ADMIN_PIN" in db.BOOTSTRAP_ERROR and "2 حروف" in db.BOOTSTRAP_ERROR
    assert "12ab" not in db.BOOTSTRAP_ERROR                     # ما يكشف الرمز
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 0
    # أرقام عربية تنقبل، والدخول بأي نوع أرقام
    monkeypatch.setattr(config, "BOOTSTRAP_CODE", "٠٠٠١")
    monkeypatch.setattr(config, "BOOTSTRAP_PIN", '\u200f"٤٨٢٦١٥"\u00a0')   # علامة اتجاه + تنصيص + مسافة خاصة
    db.init_db()
    assert db.BOOTSTRAP_ERROR is None
    with db.connect() as c:
        assert db.verify_employee(c, "0001", "482615") is not None
        assert db.verify_employee(c, "٠٠٠١", "٤٨٢٦١٥") is not None


def test_admin_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "r.sqlite3")
    monkeypatch.setattr(config, "BOOTSTRAP_CODE", "0003")
    monkeypatch.setattr(config, "BOOTSTRAP_PIN", "111222")
    db.init_db()
    monkeypatch.setattr(config, "BOOTSTRAP_PIN", "482615")    # غيّر المتغير بعد الإنشاء: ما يأثر
    db.init_db()
    with db.connect() as c:
        assert db.verify_employee(c, "0003", "482615") is None
        c.execute("UPDATE employees SET role = 'employee', active = 0")
    monkeypatch.setattr(config, "BOOTSTRAP_RESET", True)       # طوارئ
    db.init_db()
    assert "احذف" in db.BOOTSTRAP_ERROR
    with db.connect() as c:
        e = db.verify_employee(c, "0003", "482615")
        assert e is not None and e["role"] == "hr"
        assert c.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 1


def test_board_after_midnight(tc, monkeypatch):
    """دخل 9 الليل، والحين 12:30 بعد منتصف الليل: هو داخل الصالة، مو "ما سجّل حضور"."""
    riyadh = timezone(timedelta(hours=3))
    now = datetime(2026, 11, 24, 0, 30, tzinfo=riyadh).astimezone(timezone.utc)
    with db.connect() as c:
        wid = c.execute("SELECT id FROM employees WHERE code = '2'").fetchone()[0]
        db.record_punch(c, wid, "check_in", now - timedelta(hours=3, minutes=30))
    monkeypatch.setattr(db, "utcnow", lambda: now)
    b = tc.get("/api/supervisor/board", headers={"Authorization": "Bearer " + login(tc, "3", "1234").json()["token"]}).json()
    assert [x["name"] for x in b["inside"]] == ["عامل"]
    assert b["not_in"] == [] and len(b["recent"]) == 1


def test_fresh_database_has_every_migrated_column(tmp_path, monkeypatch):
    """قاعدة جديدة (init_db مرة وحدة): كل أعمدة الترحيلات موجودة."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "fresh.sqlite3")
    db.init_db()
    with db.connect() as c:
        for table, column, _ in db.MIGRATIONS:
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            assert column in cols, f"{table}.{column}"
