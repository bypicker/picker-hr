"""الربط مع أودو 18: أودو هو المخزن الرئيسي، والمنصة هي الواجهة.

من أودو للمنصة (كل 5 دقائق + زر "مزامنة الآن"):
    hr.employee                 → الموظفين (الرقم الوظيفي = barcode، الرمز = pin، القسم، المسمى)
    resource.calendar.leaves    → العطل الرسمية (العامة، بدون موظف محدد)

من المنصة لأودو (فوراً، ومع إعادة المحاولة كل 5 دقائق لو فشل):
    فترات العمل                 → hr.attendance (كل فترة سجل؛ الخروج لمهمة عمل ما يقطع الفترة)
    إضافة/تعديل موظف           → hr.employee
    إضافة/حذف عطلة             → resource.calendar.leaves

تفاصيل البصمة (الموقع، الجهاز، سبب الخروج) تبقى في المنصة لأن أودو ما فيه مكان لها.
لو أودو ما يرد، المنصة تكمل شغلها وتزامن لما يرجع.
"""
from __future__ import annotations

import logging
import secrets
import threading
import xmlrpc.client
from datetime import date, datetime, time, timedelta, timezone

from . import config, db
from .attendance import work_segments

log = logging.getLogger("picker.odoo")
ODOO_DT = "%Y-%m-%d %H:%M:%S"  # أودو يخزن UTC بدون منطقة زمنية
_lock = threading.Lock()       # مزامنة وحدة في نفس الوقت


class OdooError(Exception):
    pass


# ======================================================
# الإعدادات والاتصال
# ======================================================

SETTING_KEYS = ("odoo_url", "odoo_db", "odoo_user", "odoo_api_key")


def get_settings(conn) -> dict:
    vals = {r["key"]: r["value"] for r in conn.execute(
        "SELECT key, value FROM settings WHERE key IN (?,?,?,?)", SETTING_KEYS)}
    s = {
        "url": (vals.get("odoo_url") or config.ODOO_URL or "").rstrip("/"),
        "db": vals.get("odoo_db") or config.ODOO_DB,
        "user": vals.get("odoo_user") or config.ODOO_USER,
        "api_key": vals.get("odoo_api_key") or config.ODOO_API_KEY,
    }
    s["enabled"] = all(s[k] for k in ("url", "db", "user", "api_key"))
    return s


def enabled(conn=None) -> bool:
    if conn is not None:
        return get_settings(conn)["enabled"]
    with db.connect() as c:
        return get_settings(c)["enabled"]


class _Transport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout, *a, **kw):
        super().__init__(*a, **kw)
        self._timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


class _PlainTransport(xmlrpc.client.Transport):
    def __init__(self, timeout, *a, **kw):
        super().__init__(*a, **kw)
        self._timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self._timeout
        return conn


class Odoo:
    """عميل XML-RPC بسيط بمهلة زمنية."""

    def __init__(self, url: str, dbname: str, user: str, api_key: str, timeout: int = 25):
        self.url, self.db, self.user, self.key = url.rstrip("/"), dbname, user, api_key
        tr = _Transport(timeout) if url.startswith("https") else _PlainTransport(timeout)
        tr2 = _Transport(timeout) if url.startswith("https") else _PlainTransport(timeout)
        self._common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", transport=tr, allow_none=True)
        self._models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", transport=tr2, allow_none=True)
        self.uid = None

    def login(self) -> dict:
        try:
            version = self._common.version()
            self.uid = self._common.authenticate(self.db, self.user, self.key, {})
        except (OSError, xmlrpc.client.ProtocolError) as exc:
            raise OdooError(f"تعذّر الوصول إلى أودو: {exc}") from exc
        except xmlrpc.client.Fault as exc:
            raise OdooError(f"رفض أودو الطلب: {exc.faultString.splitlines()[-1]}") from exc
        if not self.uid:
            raise OdooError("اسم المستخدم أو مفتاح الـ API غير صحيح")
        return version

    def call(self, model: str, method: str, *args, **kw):
        if self.uid is None:
            self.login()
        try:
            return self._models.execute_kw(self.db, self.uid, self.key, model, method, list(args), kw)
        except xmlrpc.client.Fault as exc:
            msg = exc.faultString.strip().splitlines()[-1] if exc.faultString else str(exc)
            raise OdooError(msg) from exc
        except (OSError, xmlrpc.client.ProtocolError) as exc:
            raise OdooError(f"تعذّر الوصول إلى أودو: {exc}") from exc

    def search_read(self, model, domain, fields, **kw):
        return self.call(model, "search_read", domain, fields=fields, **kw)


def client(conn) -> Odoo | None:
    s = get_settings(conn)
    if not s["enabled"]:
        return None
    return Odoo(s["url"], s["db"], s["user"], s["api_key"])


def log_sync(conn, kind: str, ok: bool, message: str | None = None) -> None:
    conn.execute("INSERT INTO sync_log (ts, kind, ok, message) VALUES (?,?,?,?)",
                 (db.utcnow().isoformat(), kind, 1 if ok else 0, (message or "")[:500]))
    conn.execute("DELETE FROM sync_log WHERE id NOT IN (SELECT id FROM sync_log ORDER BY id DESC LIMIT 300)")


def _utc_str(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime(ODOO_DT)


def _parse_utc(s: str) -> datetime:
    return datetime.strptime(s, ODOO_DT).replace(tzinfo=timezone.utc)


# ======================================================
# الموظفين: أودو → المنصة
# ======================================================

EMP_FIELDS = ["name", "barcode", "pin", "department_id", "job_title", "work_email", "mobile_phone", "parent_id", "active"]


def sync_employees(conn, odoo: Odoo) -> dict:
    """يحدّث موظفي المنصة من أودو. أودو هو المرجع للبيانات الأساسية؛
    الصلاحيات وطريقة البصمة والوردية تبقى إعدادات في المنصة."""
    rows = odoo.search_read("hr.employee", [["active", "in", [True, False]]], EMP_FIELDS)
    stats = {"created": 0, "updated": 0, "deactivated": 0, "no_code": 0, "pushed": 0}
    seen = set()
    for r in rows:
        seen.add(r["id"])
        code = (r["barcode"] or "").strip() or f"odoo-{r['id']}"   # بدون رقم وظيفي = ما يقدر يدخل
        if code.startswith("odoo-") and r["active"]:
            stats["no_code"] += 1
        dept = r["department_id"][1].split("/")[-1].strip() if r["department_id"] else None
        local = conn.execute("SELECT * FROM employees WHERE odoo_employee_id = ?", (r["id"],)).fetchone()
        if local is None:   # موظف موجود بنفس الرقم قبل الربط؟
            local = conn.execute("SELECT * FROM employees WHERE code = ? AND odoo_employee_id IS NULL",
                                 (code,)).fetchone()
        vals = {"name": r["name"], "code": code, "department": dept, "job_title": r["job_title"] or None,
                "email": r["work_email"] or None, "mobile": r["mobile_phone"] or None, "active": 1 if r["active"] else 0,
                "odoo_employee_id": r["id"]}
        clash = conn.execute("SELECT id FROM employees WHERE code = ? AND id != ?",
                             (code, local["id"] if local else -1)).fetchone()
        if clash:   # رقم وظيفي مكرر بين موظفين
            vals["code"] = code = f"odoo-{r['id']}"
        if local is None and not r["active"]:
            continue   # موظف مؤرشف في أودو وما عندنا: ما نحتاجه
        if local is None:
            pin = (r["pin"] or "").strip() or secrets.token_hex(8)   # بدون رمز = ما يقدر يدخل
            eid = db.create_employee(conn, code, r["name"], pin, r["job_title"] or None, r["id"],
                                     department=dept)
            conn.execute("UPDATE employees SET email = ?, active = ? WHERE id = ?",
                         (vals["email"], vals["active"], eid))
            stats["created"] += 1
            continue
        changed = {k: v for k, v in vals.items() if local[k] != v}
        if changed:
            cols = ", ".join(f"{k} = ?" for k in changed)
            conn.execute(f"UPDATE employees SET {cols} WHERE id = ?", (*changed.values(), local["id"]))
            if changed.get("active") == 0:
                conn.execute("DELETE FROM sessions WHERE employee_id = ?", (local["id"],))
                stats["deactivated"] += 1
            else:
                stats["updated"] += 1
        pin = (r["pin"] or "").strip()
        if pin and not db.pin_matches(local, pin):
            db.set_pin(conn, local["id"], pin)
            stats["updated"] += 1
    # موظفين موجودين في المنصة من قبل الربط وما لقيناهم في أودو → ننشئهم هناك
    for row in conn.execute("SELECT id FROM employees WHERE odoo_employee_id IS NULL AND active = 1").fetchall():
        seen.add(_push_new(conn, odoo, row["id"]))
        stats["pushed"] += 1
    _sync_managers(conn, odoo, rows)
    # موظف انحذف من أودو كلياً
    for row in conn.execute("SELECT id, odoo_employee_id FROM employees WHERE odoo_employee_id IS NOT NULL AND active = 1").fetchall():
        if row["odoo_employee_id"] not in seen:
            conn.execute("UPDATE employees SET active = 0 WHERE id = ?", (row["id"],))
            stats["deactivated"] += 1
    return stats


def _sync_managers(conn, odoo: Odoo, rows: list[dict]) -> None:
    """المدير المباشر: أودو (parent_id) هو المرجع لو محدد فيه. ولو فاضي في أودو ومحدد في المنصة
    (مثلاً من ملف الاستيراد) نكتبه في أودو بدل ما نمسحه."""
    from .report import subordinates
    local = {r["odoo_employee_id"]: r for r in conn.execute(
        "SELECT id, manager_id, odoo_employee_id FROM employees WHERE odoo_employee_id IS NOT NULL")}
    by_local_id = {r["id"]: r["odoo_employee_id"] for r in local.values()}
    for r in rows:
        me = local.get(r["id"])
        if me is None:
            continue
        if r["parent_id"]:
            boss = local.get(r["parent_id"][0])
            if boss and boss["id"] not in (me["manager_id"], me["id"]) \
                    and boss["id"] not in subordinates(conn, me["id"]):
                conn.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (boss["id"], me["id"]))
        elif me["manager_id"] and by_local_id.get(me["manager_id"]):
            odoo.call("hr.employee", "write", [r["id"]], {"parent_id": by_local_id[me["manager_id"]]})


# ======================================================
# الموظفين: المنصة → أودو
# ======================================================

def _department_id(odoo: Odoo, name: str | None):
    if not name:
        return False
    found = odoo.search_read("hr.department", [["name", "=", name]], ["id"], limit=1)
    if found:
        return found[0]["id"]
    return odoo.call("hr.department", "create", {"name": name})


def push_employee(conn, employee_id: int, pin: str | None = None) -> int:
    """يكتب الموظف في أودو (إنشاء أو تعديل). يرفع OdooError لو فشل."""
    odoo = client(conn)
    if odoo is None:
        return 0
    return _push_new(conn, odoo, employee_id, pin)


def _odoo_manager(conn, e):
    if not e["manager_id"]:
        return False
    m = conn.execute("SELECT odoo_employee_id FROM employees WHERE id = ?", (e["manager_id"],)).fetchone()
    return (m["odoo_employee_id"] if m else None) or False


def _push_new(conn, odoo: Odoo, employee_id: int, pin: str | None = None) -> int:
    e = conn.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
    vals = {"name": e["name"], "job_title": e["job_title"] or False, "work_email": e["email"] or False,
            "mobile_phone": e["mobile"] or False,
            "parent_id": _odoo_manager(conn, e),
            "department_id": _department_id(odoo, e["department"]), "active": bool(e["active"])}
    if not e["code"].startswith("odoo-"):
        vals["barcode"] = e["code"]
    if pin:
        vals["pin"] = pin
    if e["odoo_employee_id"]:
        odoo.call("hr.employee", "write", [e["odoo_employee_id"]], vals)
        return e["odoo_employee_id"]
    oid = odoo.call("hr.employee", "create", vals)
    conn.execute("UPDATE employees SET odoo_employee_id = ? WHERE id = ?", (oid, employee_id))
    return oid


# ======================================================
# العطل الرسمية
# ======================================================

def sync_holidays(conn, odoo: Odoo) -> dict:
    """العطل العامة في أودو (resource.calendar.leaves بدون موظف) → جدول العطل.
    العطل المسجلة في المنصة قبل الربط تنرفع لأودو أولاً."""
    today = db.local_date(db.utcnow())
    start, end = today - timedelta(days=400), today + timedelta(days=400)
    _push_local_holidays(conn, odoo, start, end)
    rows = odoo.search_read(
        "resource.calendar.leaves",
        [["resource_id", "=", False], ["date_to", ">=", _utc_str(datetime.combine(start, time(0), config.TIMEZONE))],
         ["date_from", "<=", _utc_str(datetime.combine(end, time(23, 59), config.TIMEZONE))]],
        ["name", "date_from", "date_to"])
    wanted: dict[str, tuple[str, int]] = {}
    for r in rows:
        d1 = _parse_utc(r["date_from"]).astimezone(config.TIMEZONE).date()
        d2 = (_parse_utc(r["date_to"]) - timedelta(seconds=1)).astimezone(config.TIMEZONE).date()
        d = d1
        while d <= d2:
            wanted[d.isoformat()] = (r["name"] or "عطلة", r["id"])
            d += timedelta(days=1)
    stats = {"added": 0, "removed": 0}
    for iso, (name, oid) in wanted.items():
        cur = conn.execute("INSERT INTO holidays (date, name, source, odoo_id) VALUES (?,?, 'odoo', ?)"
                           " ON CONFLICT(date) DO UPDATE SET name = excluded.name, source = 'odoo',"
                           " odoo_id = excluded.odoo_id WHERE holidays.odoo_id IS NOT excluded.odoo_id"
                           " OR holidays.name != excluded.name", (iso, name, oid))
        stats["added"] += cur.rowcount
    stats["removed"] = conn.execute(
        "DELETE FROM holidays WHERE source = 'odoo' AND date BETWEEN ? AND ? AND date NOT IN (%s)"
        % ",".join("?" * len(wanted) or ["''"]),
        (start.isoformat(), end.isoformat(), *wanted.keys())).rowcount
    return stats


def _push_local_holidays(conn, odoo: Odoo, start: date, end: date) -> None:
    rows = conn.execute("SELECT id, date, name FROM holidays WHERE source = 'local' AND date BETWEEN ? AND ?"
                        " ORDER BY date", (start.isoformat(), end.isoformat())).fetchall()
    groups: list[list] = []   # الأيام المتتالية بنفس الاسم = سجل واحد في أودو
    for r in rows:
        g = groups[-1] if groups else None
        if g and g[-1]["name"] == r["name"] and \
                date.fromisoformat(r["date"]) - date.fromisoformat(g[-1]["date"]) == timedelta(days=1):
            g.append(r)
        else:
            groups.append([r])
    for g in groups:
        first = date.fromisoformat(g[0]["date"])
        oid = _create_holiday(odoo, g[0]["name"], first, len(g))
        conn.executemany("UPDATE holidays SET source = 'odoo', odoo_id = ? WHERE id = ?", [(oid, r["id"]) for r in g])


def _create_holiday(odoo: Odoo, name: str, first: date, days: int) -> int:
    start = datetime.combine(first, time(0), config.TIMEZONE)
    end = datetime.combine(first + timedelta(days=days - 1), time(23, 59, 59), config.TIMEZONE)
    return odoo.call("resource.calendar.leaves", "create",
                     {"name": name, "date_from": _utc_str(start), "date_to": _utc_str(end),
                      "resource_id": False, "calendar_id": False, "time_type": "leave"})


def push_holiday(conn, name: str, first: date, days: int) -> int | None:
    """عطلة جديدة من المنصة → أودو. ترجع رقمها في أودو."""
    odoo = client(conn)
    if odoo is None:
        return None
    return _create_holiday(odoo, name, first, days)


def delete_holiday(conn, odoo_id: int) -> None:
    odoo = client(conn)
    if odoo is not None and odoo_id:
        odoo.call("resource.calendar.leaves", "unlink", [odoo_id])


# ======================================================
# الحضور: المنصة → أودو
# ======================================================

MODE = {"kiosk": "kiosk", "supervisor": "manual", "mobile": "systray"}


def _push_day(conn, odoo: Odoo, employee_id: int, work_date: date) -> int:
    emp = conn.execute("SELECT odoo_employee_id FROM employees WHERE id = ?", (employee_id,)).fetchone()
    if not emp or not emp["odoo_employee_id"]:
        return 0
    events = db.day_events(conn, employee_id, work_date)
    by_id = {r["id"]: r for r in conn.execute(
        "SELECT id, source, lat, lng FROM attendance_events WHERE employee_id = ? AND work_date = ?",
        (employee_id, work_date.isoformat()))}
    pushed = 0
    for seg in work_segments(events):
        mapped = conn.execute("SELECT * FROM odoo_attendance_map WHERE start_event_id = ?",
                              (seg.start_event_id,)).fetchone()
        if mapped and mapped["closed"]:
            continue
        if mapped is None:
            src = by_id.get(seg.start_event_id)
            vals = {"employee_id": emp["odoo_employee_id"], "check_in": _utc_str(seg.start),
                    "in_mode": MODE.get(src["source"] if src else "", "manual")}
            if src and src["lat"] is not None:
                vals["in_latitude"], vals["in_longitude"] = src["lat"], src["lng"]
            if seg.end:
                vals["check_out"] = _utc_str(seg.end)
                vals["out_mode"] = vals["in_mode"]
            oid = odoo.call("hr.attendance", "create", vals)
            conn.execute("INSERT INTO odoo_attendance_map VALUES (?,?,?)",
                         (seg.start_event_id, oid, 1 if seg.end else 0))
            pushed += 1
        elif seg.end:
            odoo.call("hr.attendance", "write", [mapped["odoo_attendance_id"]],
                      {"check_out": _utc_str(seg.end), "out_mode": "kiosk"})
            conn.execute("UPDATE odoo_attendance_map SET closed = 1 WHERE start_event_id = ?",
                         (seg.start_event_id,))
            pushed += 1
    return pushed


def sync_day(employee_id: int, work_date: date) -> None:
    """بعد كل بصمة (في الخلفية). لو فشل يُعاد مع المزامنة الدورية."""
    with db.connect() as conn:
        odoo = client(conn)
        if odoo is None:
            return
        try:
            _push_day(conn, odoo, employee_id, work_date)
        except OdooError as exc:
            log_sync(conn, "attendance", False, f"موظف {employee_id} · {work_date}: {exc}")


def sync_pending_attendance(conn, odoo: Odoo, days: int = 14) -> dict:
    """أي فترة عمل ما وصلت أودو (أو ما انقفلت فيه) خلال آخر أسبوعين."""
    since = (db.local_date(db.utcnow()) - timedelta(days=days)).isoformat()
    pairs = conn.execute(
        "SELECT DISTINCT ev.employee_id, ev.work_date FROM attendance_events ev"
        " JOIN employees e ON e.id = ev.employee_id"
        " WHERE ev.work_date >= ? AND e.odoo_employee_id IS NOT NULL", (since,)).fetchall()
    stats = {"pushed": 0, "errors": 0}
    for p in pairs:
        try:
            stats["pushed"] += _push_day(conn, odoo, p["employee_id"], date.fromisoformat(p["work_date"]))
        except OdooError as exc:
            stats["errors"] += 1
            log_sync(conn, "attendance", False, f"موظف {p['employee_id']} · {p['work_date']}: {exc}")
    return stats


# ======================================================
# فحص جدول الدوام في أودو
# ======================================================

def check_schedules(conn, odoo: Odoo) -> dict:
    """أودو يخصم "استراحة الغداء" اللي في جدول الدوام من أي حضور يغطيها — والمنصة أصلاً
    شالت البريك من فترات العمل، فيصير الخصم مرتين. الحل: جدول "ساعات مرنة" بـ 10 ساعات."""
    ids = [r[0] for r in conn.execute(
        "SELECT odoo_employee_id FROM employees WHERE odoo_employee_id IS NOT NULL AND active = 1")]
    if not ids:
        return {"lunch": 0, "names": []}
    emps = odoo.call("hr.employee", "read", ids, ["name", "resource_calendar_id"])
    cal_ids = sorted({e["resource_calendar_id"][0] for e in emps if e["resource_calendar_id"]})
    cals = {c["id"]: c for c in odoo.call("resource.calendar", "read", cal_ids, ["name", "flexible_hours"])} if cal_ids else {}
    lunch_cals = {a["calendar_id"][0] for a in odoo.search_read(
        "resource.calendar.attendance", [["calendar_id", "in", cal_ids], ["day_period", "=", "lunch"]],
        ["calendar_id"])} if cal_ids else set()
    bad = [c for c in cal_ids if c in lunch_cals and not cals[c]["flexible_hours"]]
    names = sorted({cals[c]["name"] for c in bad})
    return {"lunch": sum(1 for e in emps if e["resource_calendar_id"] and e["resource_calendar_id"][0] in bad),
            "names": names}


def _log_schedule(conn, res: dict) -> None:
    if res["lunch"]:
        ok, msg = False, (f"{res['lunch']} موظف يتضمن جدولهم في أودو ({'، '.join(res['names'])}) استراحة غداء — "
                          "سيخصمها أودو مرة ثانية. اجعل الجدول \"ساعات مرنة\" بـ 10 ساعات في اليوم")
    else:
        ok, msg = True, "جداول الدوام في أودو سليمة"
    last = conn.execute("SELECT ok, message FROM sync_log WHERE kind = 'schedule' ORDER BY id DESC LIMIT 1").fetchone()
    if last is None or last["message"] != msg:   # ما نكرر نفس الرسالة كل 5 دقائق
        log_sync(conn, "schedule", ok, msg)


# ======================================================
# المزامنة الكاملة
# ======================================================

def full_sync() -> dict:
    """تُشغّل كل 5 دقائق ومن زر "مزامنة الآن"."""
    if not _lock.acquire(blocking=False):
        return {"skipped": "توجد مزامنة أخرى قيد التشغيل حالياً"}
    try:
        with db.connect() as conn:
            odoo = client(conn)
            if odoo is None:
                return {"skipped": "الربط مع أودو غير مفعّل"}
            result = {}
            for kind, fn in (("employees", sync_employees), ("holidays", sync_holidays),
                             ("attendance", sync_pending_attendance)):
                try:
                    result[kind] = fn(conn, odoo)
                    if kind != "attendance" or result[kind]["pushed"] or not result[kind]["errors"]:
                        log_sync(conn, kind, True, _summary(kind, result[kind]))
                except OdooError as exc:
                    result[kind] = {"error": str(exc)}
                    log_sync(conn, kind, False, str(exc))
                    if kind == "employees" and "تعذّر الوصول" in str(exc):
                        break   # أودو واقف: لا داعي نكمل
            if "error" not in result.get("employees", {"error": 1}):
                try:
                    result["schedule"] = check_schedules(conn, odoo)
                    _log_schedule(conn, result["schedule"])
                except OdooError as exc:
                    result["schedule"] = {"error": str(exc)}
            db.set_setting(conn, "odoo_last_sync", db.utcnow().isoformat())
            return result
    finally:
        _lock.release()


def _summary(kind: str, s: dict) -> str:
    if kind == "employees":
        return f"جديد {s['created']} · محدّث {s['updated']} · موقوف {s['deactivated']}" + (
            f" · أُضيف لأودو {s['pushed']}" if s["pushed"] else "") + (
            f" · {s['no_code']} بدون رقم وظيفي (Badge ID)" if s["no_code"] else "")
    if kind == "holidays":
        return f"أيام مضافة/محدّثة {s['added']} · محذوفة {s['removed']}"
    return f"فترات حضور مرسلة {s['pushed']}" + (f" · أخطاء {s['errors']}" if s["errors"] else "")


def test_connection(conn, settings: dict | None = None) -> dict:
    s = settings or get_settings(conn)
    odoo = Odoo(s["url"], s["db"], s["user"], s["api_key"], timeout=15)
    version = odoo.login()
    counts = {m: odoo.call(m, "search_count", []) for m in ("hr.employee", "hr.department")}
    return {"version": version.get("server_version"), "uid": odoo.uid,
            "employees": counts["hr.employee"], "departments": counts["hr.department"]}


def status(conn) -> dict:
    s = get_settings(conn)
    last = conn.execute("SELECT value FROM settings WHERE key = 'odoo_last_sync'").fetchone()
    logs = [dict(r) for r in conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 15")]
    pending = conn.execute(
        "SELECT COUNT(*) FROM odoo_attendance_map WHERE closed = 0").fetchone()[0]
    linked = conn.execute("SELECT COUNT(*) FROM employees WHERE odoo_employee_id IS NOT NULL AND active = 1").fetchone()[0]
    return {"enabled": s["enabled"], "url": s["url"], "db": s["db"], "user": s["user"],
            "has_key": bool(s["api_key"]), "last_sync": last["value"] if last else None,
            "linked_employees": linked, "open_attendances": pending, "log": logs}


async def sync_loop(interval: int = 300):
    import asyncio
    while True:
        try:
            if enabled():
                await asyncio.to_thread(full_sync)
        except Exception:
            log.exception("odoo sync loop failed")
        await asyncio.sleep(interval)

