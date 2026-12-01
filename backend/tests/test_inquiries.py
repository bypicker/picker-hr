"""الأدوار الثلاثة (مدير الموارد البشرية، الأخصائي، التيم ليدر) والمساءلات."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import config, db, inquiries
from app.workday import at

D = date.today() - timedelta(days=7)   # قريب: المساءلة ما تنفتح على مخالفة أقدم من 30 يوم


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "q.sqlite3")
    db.init_db()
    with db.connect() as c:
        ids = {
            "mgr": db.create_employee(c, "1", "مدير الموارد", "1234", role="hr", department="الموارد البشرية"),
            "spec": db.create_employee(c, "2", "أخصائي", "1234", role="hr_specialist", department="الموارد البشرية"),
            "tl": db.create_employee(c, "3", "تيم ليدر", "1234", role="supervisor", department="الإنتاج"),
            "w1": db.create_employee(c, "4", "عامل أول", "1234", department="الإنتاج"),
            "w2": db.create_employee(c, "5", "عامل ثاني", "1234", department="الإنتاج"),
            "acc": db.create_employee(c, "6", "محاسب", "1234", department="المالية"),
        }
        db.set_setting(c, "work_days", "0,1,2,3,4,5,6")
        c.execute("UPDATE employees SET hire_date = '2026-01-01'")
        db.record_punch(c, ids["w1"], "check_in", at(D, "08:40"))
        db.record_punch(c, ids["w1"], "break_start", at(D, "10:00"))
        db.record_punch(c, ids["w1"], "break_end", at(D, "11:20"))
        db.record_punch(c, ids["w1"], "check_out", at(D, "15:00"))
    from app.main import app
    with TestClient(app) as client:
        yield client, ids


def auth(tc, code):
    return {"Authorization": "Bearer " + tc.post("/api/auth/login", json={"code": code, "pin": "1234"}).json()["token"]}


def kinds(emp_id):
    with db.connect() as c:
        return [r[0] for r in c.execute("SELECT kind FROM notifications WHERE employee_id = ? ORDER BY id", (emp_id,))]


# ---------- الأدوار ----------

def test_specialist_runs_operations_but_cannot_approve(setup):
    tc, ids = setup
    spec, mgr = auth(tc, "2"), auth(tc, "1")
    assert tc.get("/api/admin/employees", headers=spec).status_code == 200
    assert tc.get("/api/admin/settings", headers=spec).status_code == 200
    assert tc.get("/api/admin/monthly", headers=spec).status_code == 200

    start = (date.today() + timedelta(days=30)).isoformat()
    r = tc.post("/api/admin/leaves", json={"employee_id": ids["w1"], "kind": "leave", "leave_type": "sick",
                                           "start_date": start, "end_date": start}, headers=spec)
    assert r.status_code == 200 and r.json()["status"] == "pending"           # يروح للمدير
    assert "request_new" in kinds(ids["mgr"])
    req = tc.get("/api/admin/leaves", headers=spec).json()["requests"][0]
    assert req["can_decide"] is False
    assert tc.post(f"/api/admin/leaves/{req['id']}/decision", json={"decision": "approved"}, headers=spec).status_code == 403
    assert tc.get("/api/admin/leaves", headers=mgr).json()["requests"][0]["can_decide"] is True
    assert tc.post(f"/api/admin/leaves/{req['id']}/decision", json={"decision": "approved"}, headers=mgr).status_code == 200

    r = tc.post("/api/admin/leaves", json={"employee_id": ids["w2"], "kind": "leave", "leave_type": "sick",
                                           "start_date": start, "end_date": start}, headers=mgr)
    assert r.json()["status"] == "approved"                                  # المدير: معتمد مباشرة


def test_specialist_cannot_escalate(setup):
    tc, ids = setup
    spec = auth(tc, "2")
    emps = {e["code"]: e for e in tc.get("/api/admin/employees", headers=spec).json()}
    assert tc.post("/api/admin/employees", json={"code": "90", "name": "x", "pin": "1234", "role": "hr"},
                   headers=spec).status_code == 403
    assert tc.put(f"/api/admin/employees/{ids['w1']}", json={**emps["4"], "role": "hr", "pin": None},
                  headers=spec).status_code == 403
    assert tc.put(f"/api/admin/employees/{ids['mgr']}", json={**emps["1"], "pin": "0000"},
                  headers=spec).status_code == 403                             # ما يغيّر رمز المدير
    assert tc.put(f"/api/admin/employees/{ids['spec']}", json={**emps["2"], "role": "hr", "pin": None},
                  headers=spec).status_code == 400
    # يقدر يسوي تيم ليدر أو أخصائي ثاني
    assert tc.put(f"/api/admin/employees/{ids['w2']}", json={**emps["5"], "role": "supervisor", "pin": None},
                  headers=spec).status_code == 200
    assert tc.get("/api/admin/employees", headers=auth(tc, "3")).status_code == 403   # التيم ليدر


# ---------- المساءلات ----------

def test_suggestions_from_punches(setup):
    tc, ids = setup
    s = tc.get(f"/api/inquiries/suggestions?day={D}", headers=auth(tc, "3")).json()["suggestions"]
    got = {(x["name"], x["category"]) for x in s}
    assert {("عامل أول", "late"), ("عامل أول", "break_over"), ("عامل أول", "early_leave"),
            ("عامل ثاني", "absence")} <= got
    assert not any(x["name"] in ("محاسب", "تيم ليدر") for x in s)              # خارج نطاقه / نفسه
    late = next(x for x in s if x["category"] == "late")
    assert "40 دقيقة" in late["details"] or "25 دقيقة" in late["details"]


def test_full_cycle(setup):
    tc, ids = setup
    tl, mgr, spec, w1 = auth(tc, "3"), auth(tc, "1"), auth(tc, "2"), auth(tc, "4")
    body = {"employee_id": ids["w1"], "work_date": str(D), "category": "break_over",
            "details": "تجاوز وقت البريك المسموح بـ 20 دقيقة"}
    r = tc.post("/api/inquiries", json=body, headers=tl)
    assert r.status_code == 200, r.text
    q = r.json()
    assert q["status"] == "awaiting_reply" and q["facts"]["break_over_seconds"] == 20 * 60
    assert q["can_decide"] is False and q["can_cancel"] is True
    assert tc.post("/api/inquiries", json=body, headers=tl).status_code == 409          # مكررة
    assert "inquiry_new" in kinds(ids["w1"]) and "inquiry_created" in kinds(ids["mgr"])
    s = tc.get(f"/api/inquiries/suggestions?day={D}", headers=tl).json()["suggestions"]
    assert not any(x["category"] == "break_over" and x["employee_id"] == ids["w1"] for x in s)

    mine = tc.get("/api/my/inquiries", headers=w1).json()
    assert mine["awaiting"] == 1 and mine["inquiries"][0]["created_by_name"] == "تيم ليدر"
    assert tc.post(f"/api/my/inquiries/{q['id']}/reply", json={"reply": "كان عندي ظرف طارئ"}, headers=w1).status_code == 200
    assert tc.post(f"/api/my/inquiries/{q['id']}/reply", json={"reply": "مرة ثانية"}, headers=w1).status_code == 409
    assert "inquiry_replied" in kinds(ids["tl"]) and "inquiry_replied" in kinds(ids["mgr"])

    dec = {"decision": "deduction", "deduction_days": 0.5, "note": "تكرر التأخير"}
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json=dec, headers=tl).status_code == 403
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json=dec, headers=spec).status_code == 403
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json={**dec, "deduction_days": 6}, headers=mgr).status_code == 422
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json={**dec, "deduction_days": 0.333}, headers=mgr).status_code == 422
    r = tc.post(f"/api/inquiries/{q['id']}/decide", json=dec, headers=mgr)
    assert r.status_code == 200 and r.json()["decision_label"] == "خصم 50% من أجر يوم" and r.json()["deduction_days"] == 0.5
    assert "inquiry_decided" in kinds(ids["w1"]) and "inquiry_decided" in kinds(ids["tl"])
    assert tc.post(f"/api/inquiries/{q['id']}/cancel", headers=tl).status_code == 409

    # المرة الثانية: تظهر "سبق" عشان التدرج في العقوبة
    with db.connect() as c:
        db.record_punch(c, ids["w1"], "check_in", at(D + timedelta(days=1), "08:00"))
        db.record_punch(c, ids["w1"], "break_start", at(D + timedelta(days=1), "10:00"))
        db.record_punch(c, ids["w1"], "break_end", at(D + timedelta(days=1), "11:30"))
    s = tc.get(f"/api/inquiries/suggestions?day={D + timedelta(days=1)}", headers=tl).json()["suggestions"]
    assert next(x for x in s if x["category"] == "break_over")["previous_count"] == 1
    lst = tc.get("/api/inquiries?status=all", headers=mgr).json()
    assert lst["counts"]["decided"] == 1


def test_scope_and_self(setup):
    tc, ids = setup
    tl = auth(tc, "3")
    base = {"work_date": str(D), "category": "behavior", "details": "ما التزم بالتعليمات"}
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["acc"]}, headers=tl).status_code == 404
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["tl"]}, headers=tl).status_code == 403
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["w1"],
                                           "work_date": str(date.today() + timedelta(days=2))}, headers=tl).status_code == 422
    assert tc.get("/api/inquiries", headers=auth(tc, "4")).status_code == 403
    # التيم ليدر ما يفتح على المدراء والموارد البشرية، والأخصائي ما يفتح على مديره
    with db.connect() as c:
        c.execute("UPDATE employees SET department = 'الإنتاج', role = 'manager' WHERE id = ?", (ids["acc"],))
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["acc"]}, headers=tl).status_code == 403
    s = tc.get(f"/api/inquiries/suggestions?day={D}", headers=tl).json()["suggestions"]
    assert not any(x["employee_id"] == ids["acc"] for x in s)
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["mgr"]}, headers=auth(tc, "2")).status_code == 403
    assert tc.post("/api/inquiries", json={**base, "employee_id": ids["acc"]}, headers=auth(tc, "2")).status_code == 200
    # الموظف ما يشوف إلا مساءلاته
    tc.post("/api/inquiries", json={**base, "employee_id": ids["w2"]}, headers=tl)
    assert tc.get("/api/my/inquiries", headers=auth(tc, "4")).json()["inquiries"] == []
    q = tc.get("/api/my/inquiries", headers=auth(tc, "5")).json()["inquiries"][0]
    assert tc.post(f"/api/my/inquiries/{q['id']}/reply", json={"reply": "x" * 5}, headers=auth(tc, "4")).status_code == 404


def test_no_reply_alerts_manager_once(setup):
    tc, ids = setup
    q = tc.post("/api/inquiries", json={"employee_id": ids["w2"], "work_date": str(D), "category": "absence",
                                        "details": "غياب بدون عذر"}, headers=auth(tc, "3")).json()
    later = db.utcnow() + timedelta(days=10)   # 3 أيام عمل + العطل
    with db.connect() as c:
        assert inquiries.check_overdue_replies(c, db.utcnow()) == 0
        assert inquiries.check_overdue_replies(c, later) == 1
        assert inquiries.check_overdue_replies(c, later) == 0
    lst = tc.get("/api/inquiries", headers=auth(tc, "1")).json()["inquiries"]
    assert lst[0]["id"] == q["id"]



# ---------- لائحة الجزاءات ----------

def test_rules_seeded_and_penalties(setup):
    from app.inquiries import parse_penalty, rule_penalty
    tc, ids = setup
    rules = tc.get("/api/violation-rules", headers=auth(tc, "3")).json()
    assert len(rules["rules"]) == 50 and rules["reply_workdays"] == 3 and rules["repeat_days"] == 180
    late15 = next(r for r in rules["rules"] if r["auto_key"] == "late_15")
    assert late15["steps"] == ["إنذار كتابي", "5%", "10%", "20%"]
    assert [rule_penalty(late15, n)["label"] for n in (1, 2, 4, 7)] == \
        ["إنذار كتابي", "خصم 5% من أجر يوم", "خصم 20% من أجر يوم", "خصم 20% من أجر يوم"]
    assert parse_penalty("يومان") == {"decision": "deduction", "days": 2.0, "label": "خصم أجر يومين"}
    fire = next(r for r in rules["rules"] if r["auto_key"] == "absence_over_15")
    assert rule_penalty(fire, 3)["decision"] == "other_action" and rule_penalty(fire, 3)["step"] == 1


def test_suggestion_maps_to_rule_and_escalates(setup):
    tc, ids = setup
    tl, mgr = auth(tc, "3"), auth(tc, "1")
    s = tc.get(f"/api/inquiries/suggestions?day={D}", headers=tl).json()["suggestions"]
    late = next(x for x in s if x["category"] == "late")        # تأخر 40 دقيقة ← شريحة 30-60
    assert "أكثر من (30) دقيقة لغاية (60)" in late["rule_text"] and late["occurrence"] == 1
    assert late["suggested"]["label"] == "خصم 25% من أجر يوم"
    early = next(x for x in s if x["category"] == "early_leave")
    assert "يتجاوز (15) دقيقة" in early["rule_text"]
    absent = next(x for x in s if x["category"] == "absence")
    assert absent["suggested"]["label"] == "خصم 50% من أجر يوم"

    # المرة الأولى: ينقرر ← المرة الثانية بنفس البند يطلع لها الجزاء الثاني
    q = tc.post("/api/inquiries", json={"employee_id": ids["w1"], "work_date": str(D), "category": "late",
                                        "details": late["details"], "violation_rule_id": late["violation_rule_id"]},
                headers=tl).json()
    assert q["occurrence"] == 1 and q["rule"]["text"] == late["rule_text"]
    dq = tc.get("/api/inquiries?status=open", headers=mgr).json()["inquiries"][0]
    assert dq["suggested"]["days"] == 0.25 and dq["month_deductions"] == 0
    tc.post(f"/api/inquiries/{q['id']}/decide", json={"decision": "deduction", "deduction_days": 0.25}, headers=mgr)
    D2 = D + timedelta(days=2)
    with db.connect() as c:
        db.record_punch(c, ids["w1"], "check_in", at(D2, "08:50"))
    s2 = tc.get(f"/api/inquiries/suggestions?day={D2}", headers=tl).json()["suggestions"]
    late2 = next(x for x in s2 if x["category"] == "late" and x["employee_id"] == ids["w1"])
    assert late2["occurrence"] == 2 and late2["suggested"]["label"] == "خصم 50% من أجر يوم"
    pv = tc.get(f"/api/violation-rules/preview?employee_id={ids['w1']}&rule_id={late['violation_rule_id']}"
                f"&work_date={D2}", headers=tl).json()
    assert pv["occurrence"] == 2


def test_other_action_needs_note_and_old_violation_blocked(setup):
    tc, ids = setup
    tl, mgr = auth(tc, "3"), auth(tc, "1")
    old = date.today() - timedelta(days=45)
    r = tc.post("/api/inquiries", json={"employee_id": ids["w1"], "work_date": str(old), "category": "behavior",
                                        "details": "مخالفة قديمة"}, headers=tl)
    assert r.status_code == 422 and "30" in r.json()["detail"]
    q = tc.post("/api/inquiries", json={"employee_id": ids["w1"], "work_date": str(date.today()),
                                        "category": "behavior", "details": "تشاجر مع زميل"}, headers=tl).json()
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json={"decision": "other_action"}, headers=mgr).status_code == 422
    assert tc.post(f"/api/inquiries/{q['id']}/decide", json={"decision": "other_action", "note": "إحالة للتحقيق"},
                   headers=mgr).status_code == 200


def test_reply_due_is_three_workdays(setup):
    from app.inquiries import reply_due
    from datetime import datetime, timezone
    tc, ids = setup
    with db.connect() as c:
        db.set_setting(c, "work_days", "6,0,1,2,3")      # الأحد إلى الخميس
        wed = datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)   # الأربعاء
        due = reply_due(c, wed)
    assert due.astimezone(config.TIMEZONE).date() == date(2026, 10, 19)   # الخميس، الأحد، الاثنين
