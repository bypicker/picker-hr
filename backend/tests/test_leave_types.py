"""أنواع الإجازات من الإعدادات، الاضطرارية كامتياز، الاعتماد على مرحلتين، والمرفقات."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "lt.sqlite3")
    db.init_db()
    with db.connect() as c:
        mk = lambda code, name, **kw: db.create_employee(c, code, name, "1234", **kw)  # noqa: E731
        ids = {
            "hr": mk("1", "مدير الموارد", role="hr"),
            "spec": mk("2", "أخصائي", role="hr_specialist"),
            "mgr": mk("3", "مدير التشغيل", role="manager"),
            "w1": mk("4", "عامل بامتياز"),
            "w2": mk("5", "عامل عادي"),
            "solo": mk("6", "بدون مدير"),
            "big": mk("7", "المدير العام", role="manager"),
        }
        for e in ("w1", "w2"):
            c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (ids["mgr"], ids[e]))
        c.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (ids["big"], ids["mgr"]))
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
    from app.main import app
    with TestClient(app) as client:
        yield client, ids


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def day(n):
    return (db.local_date(db.utcnow()) + timedelta(days=n)).isoformat()


def kinds(eid):
    with db.connect() as c:
        return [r[0] for r in c.execute("SELECT kind FROM notifications WHERE employee_id = ?", (eid,))]


def grant_emergency(tc, ids, who="w1"):
    hr = auth(tc, "1")
    emp = next(e for e in tc.get("/api/admin/employees", headers=hr).json() if e["id"] == ids[who])
    r = tc.put(f"/api/admin/employees/{emp['id']}", json={**emp, "pin": None, "leave_privileges": ["emergency"]},
               headers=hr)
    assert r.status_code == 200 and r.json()["leave_privileges"] == ["emergency"]


def test_defaults_and_eligibility(setup):
    tc, ids = setup
    types = {t["code"]: t for t in tc.get("/api/admin/leave-types", headers=auth(tc, "1")).json()}
    assert types["annual"]["notice_days"] == 7 and types["annual"]["uses_annual"]
    assert types["emergency"]["yearly_limit"] == 9 and types["emergency"]["for_selected"]
    assert not types["emergency"]["needs_approval"] and types["sick"]["needs_attachment"]
    assert types["unpaid"]["deduct_percent"] == 100
    grant_emergency(tc, ids)
    w1 = {t["code"] for t in tc.get("/api/leaves", headers=auth(tc, "4")).json()["types"]}
    w2 = {t["code"] for t in tc.get("/api/leaves", headers=auth(tc, "5")).json()["types"]}
    assert "emergency" in w1 and "emergency" not in w2
    r = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "emergency", "start_date": day(0)},
                headers=auth(tc, "5"))
    assert r.status_code == 422                                   # مو له


def test_emergency_no_notice_no_approval_own_balance(setup):
    tc, ids = setup
    grant_emergency(tc, ids)
    w1 = auth(tc, "4")
    r = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "emergency", "start_date": day(0),
                                     "end_date": day(4)}, headers=w1)
    assert r.status_code == 200 and r.json()["status"] == "approved"        # اليوم نفسه، وبدون اعتماد
    assert "request_info" in kinds(ids["mgr"]) and "request_info" in kinds(ids["hr"])
    em = next(t for t in tc.get("/api/leaves", headers=w1).json()["types"] if t["code"] == "emergency")
    assert em["balance"]["remaining"] == 4                                  # 9 − 5
    annual = tc.get("/api/leaves", headers=w1).json()["annual_balance"]
    assert annual["used"] == 0                                              # رصيد مستقل عن السنوية
    over = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "emergency", "start_date": day(10),
                                        "end_date": day(14)}, headers=w1)
    assert over.status_code == 409 and "اضطرارية" in over.json()["detail"]


def test_two_step_approval_and_routing(setup):
    tc, ids = setup
    hr, mgr, big = auth(tc, "1"), auth(tc, "3"), auth(tc, "7")
    rid = tc.post("/api/leaves", json={"kind": "leave", "start_date": day(10)}, headers=auth(tc, "5")).json()["id"]
    assert "request_new" in kinds(ids["mgr"]) and "request_new" not in kinds(ids["hr"])
    # المدير الأعلى (مدير مديره) يقدر يوافق في مرحلة المدير
    assert next(x for x in tc.get("/api/admin/leaves", headers=big).json()["requests"] if x["id"] == rid)["can_decide"]
    # الموارد البشرية تشوفه وتقدر تعتمده نهائياً حتى قبل المدير
    pend = tc.get("/api/admin/leaves", headers=hr).json()
    assert pend["requests"][0]["can_decide"] and pend["requests"][0]["final"]
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "approved"}, headers=mgr).json()["stage"] == "hr"
    assert "request_new" in kinds(ids["hr"]) and "request_progress" in kinds(ids["w2"])
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "approved"},
                   headers=auth(tc, "2")).status_code == 403                # الأخصائي لا يعتمد
    assert tc.post(f"/api/admin/leaves/{rid}/decision", json={"decision": "approved"}, headers=hr).json()["stage"] is None
    # بدون مدير مباشر ← للموارد البشرية مباشرة
    r = tc.post("/api/leaves", json={"kind": "leave", "start_date": day(12)}, headers=auth(tc, "6")).json()
    assert r["stage"] == "hr"
    # الأخصائي يسجّل نيابة ← مرحلة الموارد البشرية، وبدون شرط الإشعار المسبق
    r = tc.post("/api/admin/leaves", json={"employee_id": ids["w1"], "kind": "leave", "start_date": day(1)},
                headers=auth(tc, "2")).json()
    assert r["status"] == "pending" and r["stage"] == "hr"


def test_hr_edits_leave_types(setup):
    tc, ids = setup
    hr = auth(tc, "1")
    t = tc.post("/api/admin/leave-types", json={"name": "إجازة زواج", "yearly_limit": 5, "notice_days": 14,
                                                "needs_attachment": True}, headers=hr).json()
    assert t["code"].startswith("t") and t["yearly_limit"] == 5
    assert any(x["code"] == t["code"] for x in tc.get("/api/leaves", headers=auth(tc, "5")).json()["types"])
    upd = tc.put(f"/api/admin/leave-types/{t['code']}", json={**t, "active": False}, headers=hr)
    assert upd.status_code == 200
    assert not any(x["code"] == t["code"] for x in tc.get("/api/leaves", headers=auth(tc, "5")).json()["types"])
    assert tc.put("/api/admin/leave-types/annual", json={"name": "سنوية", "active": False}, headers=hr).status_code == 400
    assert tc.get("/api/admin/leave-types", headers=auth(tc, "3")).status_code == 403


def test_attachments(setup):
    tc, ids = setup
    w2 = auth(tc, "5")
    rid = tc.post("/api/leaves", json={"kind": "leave", "leave_type": "sick", "start_date": day(0)}, headers=w2).json()["id"]
    pdf = b"%PDF-1.4 test report"
    up = lambda h, ctype="application/pdf", body=pdf: tc.post(  # noqa: E731
        f"/api/leaves/{rid}/attachments", content=body,
        headers={**h, "Content-Type": ctype, "X-Filename": "%D8%AA%D9%82%D8%B1%D9%8A%D8%B1.pdf"})
    assert up(w2, "text/html").status_code == 415
    assert up(w2, body=b"x" * (5 * 1024 * 1024 + 1)).status_code == 413
    assert up(auth(tc, "4")).status_code == 404                              # موظف ثاني
    r = up(w2)
    assert r.status_code == 200 and r.json()["attachments"][0]["filename"] == "تقرير.pdf"
    aid = r.json()["attachments"][0]["id"]
    for code, status in (("5", 200), ("3", 200), ("1", 200), ("4", 404), ("6", 404)):
        g = tc.get(f"/api/attachments/{aid}", headers=auth(tc, code))
        assert g.status_code == status, code
    assert tc.get(f"/api/attachments/{aid}", headers=auth(tc, "1")).content == pdf
    req = next(x for x in tc.get("/api/admin/leaves", headers=auth(tc, "1")).json()["requests"] if x["id"] == rid)
    assert req["needs_attachment"] and len(req["attachments"]) == 1
