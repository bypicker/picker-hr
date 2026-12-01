"""استيراد الموظفين من Excel: "سجل الموظفين" (نشط / غير نشط) أو ملف بيزات (EmployeeInfo).

- الأعمدة تُعرف بأسمائها (مو بترتيبها)، والصف الأول اللي فيه "الرقم الوظيفي" هو العناوين.
- الرمز الأول = آخر 4 أرقام من الجوال، والموظف يغيّره أول ما يدخل. بدون جوال ← رمز عشوائي يطلع في النتيجة.
- ورقة "غير نشط" (أو الحالة غير Active في بيزات) ← أرشيف: محفوظ، بس ما يدخل ولا يطلع في التقارير.
- موظف موجود بنفس الرقم ← تحديث البيانات (بدون لمس رمزه).
- رصيد الإجازة السنوية من الملف ← رصيد افتتاحي (تسوية) للموظفين الجدد.
- لو أودو مربوط: كل موظف ينحفظ في أودو أول، ولو رفض ما ينحفظ (ويظهر السبب).
- معاينة أولاً (dry_run) بدون أي حفظ.
"""
from __future__ import annotations

import io
import re
import secrets
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import db, odoo_sync
from .balances import LeaveCalendar, balance
from .deps import require_hr

router = APIRouter()
MAX_BYTES = 5 * 1024 * 1024

# عنوان العمود ← الحقل (بعد التنظيف: بدون * ومسافات زايدة)
ALIASES = {
    "code": ["الرقم الوظيفي", "Employee ID", "رقم الموظف"],
    "name": ["اسم الموظف (بالعربية)", "اسم الموظف", "الاسم"],
    "first": ["First Name"],
    "last": ["Last Name"],
    "department": ["القسم", "Department"],
    "division": ["الادارة", "الإدارة"],
    "job_title": ["المسمى الوظيفى", "المسمى الوظيفي", "Job Title", "المهنة"],
    "email": ["البريد الإلكتروني (الرسمي للعمل)", "Work Email", "البريد الإلكتروني"],
    "hire_date": ["تاريخ بداية العلاقة التعاقدية", "Hire Date", "تاريخ بدء العقد", "تاريخ المباشرة"],
    "mobile": ["الرقم الشخصي", "Mobile No.", "رقم الجوال", "رقم الواتساب", "رقم العمل"],
    "leave_balance": ["رصيد الإجازة السنوية"],
    "status": ["Employee Status", "حالة الموظف"],
    "manager": ["المدير المباشر", "Reports To"],
}


def _clean(h) -> str:
    return re.sub(r"\s+", " ", str(h or "").replace("*", "")).strip()


def _code(v) -> str | None:
    if v is None or v == "":
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s if re.fullmatch(r"\d{1,12}", s) else None


def _date(v) -> tuple[date | None, str | None]:
    if v in (None, ""):
        return None, None
    if isinstance(v, datetime):
        v = v.date()
    if isinstance(v, date):
        return (v, None) if v.year > 1900 else (None, "تاريخ المباشرة هجري — تم تجاهله")
    try:
        d = date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        return None, f"تاريخ المباشرة غير مفهوم ({v})"
    return (d, None) if d.year > 1900 else (None, "تاريخ المباشرة هجري — تم تجاهله")


def _digits(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\D", "", str(v or ""))


def _num(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_workbook(data: bytes) -> list[dict]:
    """يقرا كل الأوراق اللي فيها عمود "الرقم الوظيفي"، ويرجّع صف لكل موظف."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(422, "الملف ليس ملف Excel صالحاً (xlsx)") from exc
    out: list[dict] = []
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        header, cols = None, {}
        for i, row in enumerate(rows):
            if header is None:
                if i > 12:
                    break
                names = [_clean(c) for c in row]
                if any(n in ALIASES["code"] for n in names):
                    header = names
                    for field, aliases in ALIASES.items():
                        for a in aliases:   # أول عمود يطابق حسب ترتيب الأفضلية
                            if a in names:
                                cols[field] = names.index(a)
                                break
                    # الجوال: نجرب الأعمدة بالترتيب لين نلقى رقم
                    cols["mobiles"] = [names.index(a) for a in ALIASES["mobile"] if a in names]
                continue
            get = lambda f: row[cols[f]] if f in cols and cols[f] < len(row) else None  # noqa: E731
            raw_code = get("code")
            if raw_code in (None, ""):
                continue
            name = _clean(get("name")) if "name" in cols else _clean(f"{get('first') or ''} {get('last') or ''}")
            mobile = next((_digits(row[j]) for j in cols["mobiles"] if j < len(row) and len(_digits(row[j])) >= 7), "")
            status = _clean(get("status"))
            inactive = "غير نشط" in ws.title or (bool(status) and status.lower() not in ("active", "نشط"))
            hire, hire_warn = _date(get("hire_date"))
            out.append({
                "sheet": ws.title, "code": _code(raw_code), "raw_code": str(raw_code), "name": name,
                "department": _clean(get("department")) or _clean(get("division")) or None,
                "job_title": _clean(get("job_title")) or None,
                "email": (_clean(get("email")) or None) if "@" in _clean(get("email")) else None,
                "hire_date": hire, "mobile": mobile or None, "leave_balance": _num(get("leave_balance")),
                "active": not inactive, "warnings": [w for w in [hire_warn] if w],
                "manager_name": re.sub(r"\s*\(.*?\)\s*$", "", _clean(get("manager"))) or None,   # بيزات: "الاسم (الإيميل)"
            })
    if not out:
        raise HTTPException(422, "لم يُعثر على عمود \"الرقم الوظيفي\" في أي ورقة")
    return out


def name_key(name: str | None) -> str:
    """مقارنة الأسماء بمرونة: بدون تشكيل، والهمزات والتاء المربوطة والألف المقصورة موحّدة، والمسافات."""
    s = re.sub(r"[\u064B-\u0652\u0640]", "", name or "")
    s = s.translate(str.maketrans("أإآٱةى", "ااااهي")).replace("ال ", "ال")
    return re.sub(r"\s+", " ", s).strip().lower()


def _resolve_managers(conn, rows: list[dict]) -> None:
    """المدير المباشر بالاسم ← رقمه: من الملف نفسه أو من الموظفين الموجودين."""
    known: dict[str, set[str]] = {}
    for r in conn.execute("SELECT code, name FROM employees"):
        known.setdefault(name_key(r["name"]), set()).add(r["code"])
    for r in rows:
        if r.get("code") and r.get("name"):
            known.setdefault(name_key(r["name"]), set()).add(r["code"])
    all_codes = {c for v in known.values() for c in v}
    for r in rows:
        r["manager_code"] = None
        if not r.get("manager_name") or r["action"] in ("error", "skip"):
            continue
        as_code = _code(r["manager_name"])   # سجل الموظفين: الرقم الوظيفي للمدير، وبيزات: الاسم
        codes = {as_code} if as_code and as_code in all_codes else known.get(name_key(r["manager_name"]), set())
        if len(codes) == 1:
            code = next(iter(codes))
            if code == r["code"]:
                r["warnings"].append("المدير المباشر هو الموظف نفسه — تجاهلناه")
            else:
                r["manager_code"] = code
        elif len(codes) > 1:
            r["warnings"].append(f"المدير المباشر \"{r['manager_name']}\" يطابق أكثر من موظف — حدّده يدوياً")
        else:
            r["warnings"].append(f"المدير المباشر \"{r['manager_name']}\" غير موجود في الملف أو المنصة")


def _plan(conn, rows: list[dict], include_inactive: bool, me=None) -> list[dict]:
    """يحدد لكل صف: جديد / تحديث / تجاهل / خطأ."""
    seen: dict[str, int] = {}
    for r in rows:
        r.setdefault("errors", [])
        if not r["code"]:
            r["errors"].append(f"الرقم الوظيفي غير صالح ({r['raw_code']})")
        if not r["name"]:
            r["errors"].append("الاسم فارغ")
        if r["code"] in seen:
            r["errors"].append("الرقم الوظيفي مكرر في الملف")
        seen[r["code"]] = 1
        existing = conn.execute("SELECT id, role FROM employees WHERE code = ?", (r["code"],)).fetchone() if r["code"] else None
        r["existing_id"] = existing["id"] if existing else None
        if existing and me is not None and existing["id"] == me["id"] and not r["active"]:
            r["errors"].append("هذا رقمك الوظيفي — الملف سيؤرشف حسابك، لذا تم تجاهله")
        if existing and me is not None and existing["role"] == "hr" and me["role"] != "hr":
            r["errors"].append("حساب مدير الموارد البشرية لا يعدّله إلا مدير الموارد البشرية")
        if r["errors"]:
            r["action"] = "error"
        elif not r["active"] and not include_inactive:
            r["action"] = "skip"
        else:
            r["action"] = "update" if existing else "create"
        if r["action"] == "create":
            r["pin_source"] = "mobile" if r["mobile"] and len(r["mobile"]) >= 4 else "random"
            if r["pin_source"] == "random":
                r["warnings"].append("بدون رقم جوال — سيُمنح رمزاً عشوائياً")
    return rows


def _row_out(r: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in r.items()
            if k not in ("raw_code",)} | {"mobile": ("•••" + r["mobile"][-4:]) if r.get("mobile") else None}


@router.post("/api/admin/import/employees")
async def import_employees(request: Request, dry_run: bool = Query(default=True),
                           include_inactive: bool = Query(default=True), me=Depends(require_hr)):
    data = await request.body()
    if not data:
        raise HTTPException(422, "ارفع ملف Excel")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "حجم الملف يتجاوز 5 ميجابايت")
    rows = parse_workbook(data)
    with db.connect() as conn:
        rows = _plan(conn, rows, include_inactive, me)
        _resolve_managers(conn, rows)
        if dry_run:
            return {"dry_run": True, "rows": [_row_out(r) for r in rows], "totals": _totals(rows)}
        cal = LeaveCalendar(conn)
        year = db.local_date(db.utcnow()).year
        random_pins = []
        for r in rows:
            if r["action"] not in ("create", "update"):
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                if r["action"] == "create":
                    pin = r["mobile"][-4:] if r["pin_source"] == "mobile" else f"{secrets.randbelow(10**6):06d}"
                    eid = db.create_employee(conn, r["code"], r["name"], pin, r["job_title"],
                                             department=r["department"])
                    conn.execute("UPDATE employees SET email = ?, mobile = ?, hire_date = ?, active = ?,"
                                 " must_change_pin = 1 WHERE id = ?",
                                 (r["email"], r["mobile"], r["hire_date"].isoformat() if r["hire_date"] else None,
                                  1 if r["active"] else 0, eid))
                    if r["leave_balance"] is not None and r["active"]:
                        emp = conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone()
                        diff = round((r["leave_balance"] - balance(conn, emp, year, cal)["available"]) * 2) / 2
                        if diff:
                            conn.execute("INSERT INTO leave_adjustments (employee_id, year, days, note, created_by,"
                                         " created_at) VALUES (?,?,?,?,?,?)",
                                         (eid, year, diff, "رصيد افتتاحي من ملف الاستيراد", me["id"],
                                          db.utcnow().isoformat()))
                    odoo_sync.push_employee(conn, eid, pin)
                    if r["pin_source"] == "random":
                        random_pins.append({"code": r["code"], "name": r["name"], "pin": pin})
                else:
                    eid = r["existing_id"]
                    cur = conn.execute("SELECT * FROM employees WHERE id = ?", (eid,)).fetchone()
                    if cur["role"] == "hr" and me["role"] != "hr":
                        raise HTTPException(403, "حساب مدير الموارد البشرية لا يعدّله إلا مدير الموارد البشرية")
                    conn.execute(
                        "UPDATE employees SET name = ?, job_title = COALESCE(?, job_title),"
                        " department = COALESCE(?, department), email = COALESCE(?, email),"
                        " mobile = COALESCE(?, mobile), hire_date = COALESCE(?, hire_date), active = ? WHERE id = ?",
                        (r["name"], r["job_title"], r["department"], r["email"], r["mobile"],
                         r["hire_date"].isoformat() if r["hire_date"] else None, 1 if r["active"] else 0, eid))
                    if not r["active"]:
                        conn.execute("DELETE FROM sessions WHERE employee_id = ?", (eid,))
                    odoo_sync.push_employee(conn, eid)
                conn.execute("COMMIT")
                r["done"] = True
            except (odoo_sync.OdooError, HTTPException) as exc:
                conn.execute("ROLLBACK")
                r["action"] = "error"
                r["errors"].append(f"رفض أودو: {exc}" if isinstance(exc, odoo_sync.OdooError) else exc.detail)
            except Exception:
                conn.execute("ROLLBACK")
                raise
        # بعد ما ينحفظ الكل: ربط كل موظف بمديره المباشر (المدير ممكن يكون في صف بعده)
        from .report import subordinates
        ids = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM employees")}
        for r in rows:
            if not r.get("done") or not r.get("manager_code") or r["manager_code"] not in ids:
                continue
            eid, mid = ids[r["code"]], ids[r["manager_code"]]
            if eid in subordinates(conn, mid) or mid in subordinates(conn, eid):
                r["warnings"].append("تجاهلنا المدير المباشر لأنه يسبّب تسلسلاً دائرياً")
                continue
            conn.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mid, eid))
    return {"dry_run": False, "rows": [_row_out(r) for r in rows], "totals": _totals(rows),
            "random_pins": random_pins}


def _totals(rows: list[dict]) -> dict:
    t = {"create": 0, "update": 0, "skip": 0, "error": 0, "archive": 0}
    for r in rows:
        t[r["action"]] += 1
        if r["action"] in ("create", "update") and not r["active"]:
            t["archive"] += 1
    return t
