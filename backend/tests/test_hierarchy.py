"""المدير المباشر: كل مدير يشوف من تحته في التسلسل فقط، وقائد الفريق يشوف الصالة كلها."""
import pytest
from fastapi.testclient import TestClient

from app import config, db, notify


@pytest.fixture
def tc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "h.sqlite3")
    db.init_db()
    with db.connect() as c:
        mk = lambda code, name, **kw: db.create_employee(c, code, name, "1234", **kw)  # noqa: E731
        ids = {
            "hr": mk("1", "مدير الموارد", role="hr"),
            "ops": mk("2", "مدير التشغيل", role="manager"),
            "sales": mk("3", "مدير المبيعات", role="manager"),
            "tl": mk("4", "قائد الفريق", role="supervisor", department="صالة الإنتاج"),
            "w1": mk("5", "عامل 1", department="صالة الإنتاج"),
            "w2": mk("6", "عامل 2", department="صالة الإنتاج"),
            "rep": mk("7", "مندوب", department="المبيعات"),
        }
        link = lambda e, m: c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (ids[m], ids[e]))  # noqa: E731
        link("tl", "ops"); link("w1", "tl"); link("w2", "tl"); link("rep", "sales")
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client, ids


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def names(tc, code):
    return {e["name"] for e in tc.get("/api/admin/daily", headers=auth(tc, code)).json()["employees"]}


def test_managers_see_their_tree_only(tc):
    tc, ids = tc
    assert names(tc, "2") == {"مدير التشغيل", "قائد الفريق", "عامل 1", "عامل 2"}      # كل من تحته
    assert names(tc, "3") == {"مدير المبيعات", "مندوب"}
    assert len(names(tc, "1")) == 7                                                  # الموارد البشرية: الكل
    r = tc.get("/api/admin/daily", headers=auth(tc, "2")).json()
    assert r["scope"] == "فريقي"


def test_team_leader_sees_whole_hall(tc):
    tc, ids = tc
    with db.connect() as c:   # عامل في الصالة مديره المباشر شخص ثاني: قائد الفريق يشوفه بعد
        c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (ids["ops"], ids["w2"]))
    b = tc.get("/api/supervisor/board", headers=auth(tc, "4")).json()
    assert {x["name"] for x in b["not_in"]} == {"عامل 1", "عامل 2"}


def test_scope_on_actions(tc):
    tc, ids = tc
    sales = auth(tc, "3")
    assert tc.post("/api/admin/punch", json={"employee_id": ids["w1"], "action": "check_in"}, headers=sales).status_code == 404
    assert tc.post("/api/admin/punch", json={"employee_id": ids["rep"], "action": "check_in"}, headers=sales).status_code == 200


def test_requests_go_to_direct_manager_and_hr(tc):
    tc, ids = tc
    with db.connect() as c:
        assert notify.approvers_for(c, ids["w1"]) == [ids["tl"], ids["hr"]]
        assert notify.approvers_for(c, ids["rep"]) == [ids["sales"], ids["hr"]]
        emp = c.execute("SELECT * FROM employees WHERE id = ?", (ids["rep"],)).fetchone()
        assert notify.managers_of(c, emp) == [ids["sales"]]


def test_manager_field_validation(tc):
    tc, ids = tc
    hr = auth(tc, "1")
    emps = {e["code"]: e for e in tc.get("/api/admin/employees", headers=hr).json()}
    assert emps["5"]["manager_id"] == ids["tl"]
    put = lambda code, **kw: tc.put(f"/api/admin/employees/{emps[code]['id']}", json={**emps[code], "pin": None, **kw}, headers=hr)  # noqa: E731
    assert put("2", manager_id=ids["w1"]).status_code == 422          # تسلسل دائري: العامل تحت مدير التشغيل
    assert put("2", manager_id=ids["ops"]).status_code == 422         # نفسه
    assert put("2", manager_id=99999).status_code == 422
    assert put("7", manager_id=ids["ops"]).status_code == 200
    assert "مندوب" in names(tc, "2") and "مندوب" not in names(tc, "3")
