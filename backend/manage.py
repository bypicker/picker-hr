"""أدوات الإدارة من سطر الأوامر.

كل هذه الأمور تُدار من لوحة التحكم (/admin). سطر الأوامر للتجهيز الأول فقط:
إنشاء أول حساب موارد بشرية يدخل اللوحة:
    python manage.py add-employee 1 "اسم الموظف" 1234 --role hr

    python manage.py demo
    python manage.py add-location "المصنع" 24.7136 46.6753 --radius 200
    python manage.py add-employee 1050 "اسم الموظف" 4821 --title "مشغل خط" --dept "الإنتاج" --kiosk-only
    python manage.py add-employee 2001 "اسم المدير" 4821 --role manager
    python manage.py add-kiosk "المصنع - البوابة الرئيسية" --location 1
    python manage.py list
"""
import argparse

from app import db


def add_employee(conn, a):
    if conn.execute("SELECT 1 FROM employees WHERE code = ?", (a.code,)).fetchone():
        print(f"موجود مسبقاً: {a.code}")
        return
    db.create_employee(conn, a.code, a.name, a.pin, a.title, a.odoo_id, department=a.dept,
                       role=a.role, allow_mobile=not a.kiosk_only, scope=a.scope)
    print(f"تمت إضافة الموظف {a.code} — {a.name}" + (" (جهاز المصنع فقط)" if a.kiosk_only else ""))


def add_location(conn, a):
    lid = db.create_location(conn, a.name, a.lat, a.lng, a.radius)
    print(f"تمت إضافة الموقع #{lid}: {a.name} — نطاق {a.radius:.0f} م")


def add_kiosk(conn, a):
    did, token = db.create_device(conn, a.name, a.location)
    print(f"تم تسجيل جهاز البصمة #{did}: {a.name}")
    print("رمز إعداد الجهاز (يظهر مرة واحدة فقط — أدخله في صفحة /kiosk على الجهاز):")
    print(f"\n    {token}\n")


def list_all(conn, _):
    print("— مواقع العمل —")
    for r in conn.execute("SELECT * FROM work_locations"):
        print(f"  #{r['id']} {r['name']}  ({r['lat']}, {r['lng']})  نطاق {r['radius_m']:.0f} م")
    print("— أجهزة البصمة —")
    for r in conn.execute("SELECT * FROM devices"):
        print(f"  #{r['id']} {r['name']}  موقع #{r['location_id']}  {'فعال' if r['active'] else 'موقوف'}")
    print("— الموظفون —")
    for r in conn.execute("SELECT * FROM employees ORDER BY code"):
        mode = "جوال + مصنع" if r["allow_mobile"] else "مصنع فقط"
        print(f"  {r['code']}  {r['name']}  [{r['role']}]  {mode}  {r['department'] or ''}")


DEMO_EMPLOYEES = [
    # code, name, title, dept, role, allow_mobile
    ("1001", "أحمد العتيبي", "مدير الإنتاج", "الإنتاج", "manager", True),
    ("1002", "سارة القحطاني", "أخصائية موارد بشرية", "الموارد البشرية", "hr", True),
    ("1003", "خالد الشهري", "مشرف إنتاج", "الإنتاج", "employee", True),
    ("1004", "فهد الدوسري", "مشغل خط", "الإنتاج", "employee", False),
    ("1005", "نورة الحربي", "مراقبة جودة", "الجودة", "employee", False),
    ("1006", "عبدالله الزهراني", "خباز", "الإنتاج", "employee", False),
    ("1007", "ريم المطيري", "محاسبة", "المالية", "employee", True),
    ("1008", "ماجد السبيعي", "سائق توصيل", "اللوجستيات", "employee", True),
]


def demo(conn, _):
    if not conn.execute("SELECT 1 FROM work_locations").fetchone():
        add_location(conn, argparse.Namespace(name="المصنع (موقع تجريبي — عدّله)", lat=24.7136, lng=46.6753, radius=200))
    for code, name, title, dept, role, mobile in DEMO_EMPLOYEES:
        add_employee(conn, argparse.Namespace(code=code, name=name, pin="1234", title=title, dept=dept,
                                              role=role, kiosk_only=not mobile, odoo_id=None, scope="department"))
    print("الرمز السري لكل الموظفين التجريبيين: 1234")


def demo_history(conn, _):
    """سجل حضور تجريبي من بداية الشهر لليوم + طلبات — لتجربة التقرير الشهري."""
    import random
    from datetime import timedelta

    from app.workday import at

    rnd = random.Random(7)
    today = db.local_date(db.utcnow())
    start = today.replace(day=1)
    emps = conn.execute("SELECT * FROM employees WHERE active = 1").fetchall()
    rules = db.get_rules(conn)
    if conn.execute("SELECT 1 FROM attendance_events WHERE work_date >= ?", (start.isoformat(),)).fetchone():
        print("يوجد سجل حضور لهذا الشهر مسبقاً — لم يتم إنشاء بيانات")
        return
    conn.execute("INSERT OR IGNORE INTO holidays (date, name) VALUES (?, ?)",
                 ((start + timedelta(days=10)).isoformat(), "عطلة تجريبية"))
    holidays = {r["date"] for r in conn.execute("SELECT date FROM holidays")}
    now_iso = db.utcnow().isoformat()

    def hm(minutes):
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    for e in emps:
        src = "mobile" if e["allow_mobile"] else "kiosk"
        absent_day = start + timedelta(days=rnd.randint(2, 20))
        leave_day = start + timedelta(days=rnd.randint(3, 22))
        while leave_day.weekday() not in rules["work_days"] or leave_day.isoformat() in holidays:
            leave_day += timedelta(days=1)   # الإجازة التجريبية على يوم دوام
        if rnd.random() < 0.4:
            conn.execute("INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, status,"
                         " created_at) VALUES (?, 'leave', ?, ?, ?, 'approved', ?)",
                         (e["id"], rnd.choice(["annual", "sick"]), leave_day.isoformat(), leave_day.isoformat(), now_iso))
        d = start
        while d < today:
            if d.weekday() in rules["work_days"] and d.isoformat() not in holidays and d != absent_day:
                on_leave = conn.execute("SELECT 1 FROM leave_requests WHERE employee_id = ? AND status = 'approved'"
                                        " AND start_date <= ? AND end_date >= ?", (e["id"], d.isoformat(), d.isoformat())).fetchone()
                if not on_leave:
                    cin = 8 * 60 + rnd.choice([-10, -5, 0, 3, 8, 12, 25, 40] if rnd.random() < 0.3 else [-8, -3, 0, 5])
                    brk = 12 * 60 + rnd.randint(0, 60)
                    brk_len = rnd.choice([30, 45, 55, 60, 75]) if rnd.random() < 0.85 else 0
                    work = rules["required_seconds"] // 60 + rnd.choice([-50, -20, 0, 5, 15, 40, 90])
                    out = cin + work + brk_len
                    db.record_punch(conn, e["id"], "check_in", at(d, hm(cin)), src)
                    if brk_len:
                        db.record_punch(conn, e["id"], "break_start", at(d, hm(brk)), src)
                        db.record_punch(conn, e["id"], "break_end", at(d, hm(brk + brk_len)), src)
                    if out < 24 * 60:
                        db.record_punch(conn, e["id"], "check_out", at(d, hm(out)), src)
            d += timedelta(days=1)
    # طلبات معلقة للتجربة
    for e in emps[2:5]:
        if e["role"] == "employee":
            conn.execute("INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, from_time,"
                         " to_time, reason, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                         (e["id"], "leave", "annual", (today + timedelta(days=5)).isoformat(),
                          (today + timedelta(days=7)).isoformat(), None, None, "ظرف عائلي", now_iso))
            break
    emp = next(e for e in emps if e["role"] == "employee" and e["department"] == "الإنتاج")
    conn.execute("INSERT INTO leave_requests (employee_id, kind, leave_type, start_date, end_date, from_time, to_time,"
                 " reason, created_at) VALUES (?, 'permission', 'permission', ?, ?, '08:00', '10:00', ?, ?)",
                 (emp["id"], (today + timedelta(days=1)).isoformat(), (today + timedelta(days=1)).isoformat(),
                  "موعد مستشفى", now_iso))
    print(f"تم إنشاء سجل حضور من {start} إلى {today - timedelta(days=1)} + طلبات معلقة")


def main():
    p = argparse.ArgumentParser(description="Picker HR")
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("add-employee", help="إضافة موظف")
    e.add_argument("code"); e.add_argument("name"); e.add_argument("pin")
    e.add_argument("--title"); e.add_argument("--dept")
    e.add_argument("--role", choices=["employee", "manager", "hr"], default="employee")
    e.add_argument("--kiosk-only", action="store_true", help="البصمة من جهاز المصنع فقط")
    e.add_argument("--scope", choices=["department", "all"], default="department", help="المدير يشوف قسمه أو الكل")
    e.add_argument("--odoo-id", dest="odoo_id", type=int, help="hr.employee id في أودو")
    e.set_defaults(fn=add_employee)

    l = sub.add_parser("add-location", help="إضافة موقع عمل (للبصمة من الجوال)")
    l.add_argument("name"); l.add_argument("lat", type=float); l.add_argument("lng", type=float)
    l.add_argument("--radius", type=float, default=150, help="نصف قطر النطاق بالمتر")
    l.set_defaults(fn=add_location)

    k = sub.add_parser("add-kiosk", help="تسجيل جهاز بصمة ثابت")
    k.add_argument("name"); k.add_argument("--location", type=int, help="رقم موقع العمل")
    k.set_defaults(fn=add_kiosk)

    sub.add_parser("list", help="عرض الكل").set_defaults(fn=list_all)
    sub.add_parser("demo", help="بيانات تجريبية").set_defaults(fn=demo)
    sub.add_parser("demo-history", help="سجل حضور تجريبي لهذا الشهر").set_defaults(fn=demo_history)

    args = p.parse_args()
    db.init_db()
    with db.connect() as conn:
        args.fn(conn, args)


if __name__ == "__main__":
    main()
