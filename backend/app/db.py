"""طبقة قاعدة البيانات (SQLite)."""
from __future__ import annotations

import hashlib
import re
import unicodedata
import hmac
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from . import config
from .attendance import CHECK_OUT, Event, next_state, state_after

SCHEMA = """
CREATE TABLE IF NOT EXISTS employees (
    id               INTEGER PRIMARY KEY,
    code             TEXT NOT NULL UNIQUE,      -- الرقم الوظيفي
    name             TEXT NOT NULL,
    job_title        TEXT,
    department       TEXT,
    pin_salt         TEXT NOT NULL,
    pin_hash         TEXT NOT NULL,
    role             TEXT NOT NULL DEFAULT 'employee' CHECK (role IN ('employee','supervisor','manager','hr_specialist','hr')),
    allow_mobile     INTEGER NOT NULL DEFAULT 1,  -- 0 = جهاز المصنع فقط
    scope            TEXT NOT NULL DEFAULT 'department',  -- للمدير والمشرف: department | all
    shift_id         INTEGER REFERENCES shifts(id),
    hire_date        TEXT,                      -- تاريخ المباشرة (الأيام قبله لا تُحسب غياب)
    annual_leave_days REAL,                     -- رصيد الإجازة السنوية (فارغ = الافتراضي)
    email            TEXT,                      -- للإشعارات بالإيميل (اختياري)
    odoo_employee_id INTEGER,                   -- hr.employee.id في أودو
    mobile           TEXT,                      -- جوال الموظف (الرمز الأول = آخر 4 أرقام منه)
    must_change_pin  INTEGER NOT NULL DEFAULT 0,  -- 1 = لازم يغيّر رمزه أول ما يدخل
    manager_id       INTEGER REFERENCES employees(id),  -- المدير المباشر
    active           INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS shifts (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    start_time    TEXT NOT NULL,              -- HH:MM بتوقيت الشركة
    grace_minutes INTEGER NOT NULL DEFAULT 15,
    is_default    INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1
);

-- العطل الرسمية
CREATE TABLE IF NOT EXISTS holidays (
    id      INTEGER PRIMARY KEY,
    date    TEXT NOT NULL UNIQUE,
    name    TEXT NOT NULL,
    source  TEXT NOT NULL DEFAULT 'local',   -- local | odoo
    odoo_id INTEGER                          -- resource.calendar.leaves
);

-- سجل المزامنة مع أودو (لصفحة الحالة)
CREATE TABLE IF NOT EXISTS sync_log (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,       -- employees | holidays | attendance | leave | test
    ok      INTEGER NOT NULL,
    message TEXT
);

-- طلبات الإجازة والاستئذان
CREATE TABLE IF NOT EXISTS leave_requests (
    id            INTEGER PRIMARY KEY,
    employee_id   INTEGER NOT NULL REFERENCES employees(id),
    kind          TEXT NOT NULL CHECK (kind IN ('leave','permission')),
    leave_type    TEXT NOT NULL,          -- annual | sick | emergency | unpaid | other | permission
    start_date    TEXT NOT NULL,
    end_date      TEXT NOT NULL,          -- للاستئذان = نفس اليوم
    from_time     TEXT,                   -- HH:MM للاستئذان
    to_time       TEXT,
    reason        TEXT,
    status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled')),
    decided_by    INTEGER REFERENCES employees(id),
    decided_at    TEXT,
    decision_note TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_leaves_emp ON leave_requests(employee_id, start_date);
CREATE INDEX IF NOT EXISTS ix_leaves_status ON leave_requests(status);

-- أنواع الإجازات (تُضبط من الإعدادات)
CREATE TABLE IF NOT EXISTS leave_types (
    code              TEXT PRIMARY KEY,          -- annual | emergency | sick | unpaid | other | t<n>
    name              TEXT NOT NULL,
    deduct_percent    REAL NOT NULL DEFAULT 0,   -- 0 = مدفوعة، 100 = تُخصم كاملة من الراتب، أو نسبة
    uses_annual       INTEGER NOT NULL DEFAULT 0,-- 1 = تُخصم من رصيد السنوية (السنوية فقط)
    yearly_limit      REAL,                      -- رصيد مستقل في السنة (فارغ = بلا حد)
    notice_days       INTEGER NOT NULL DEFAULT 0,-- تُقدَّم قبلها بكم يوم
    needs_approval    INTEGER NOT NULL DEFAULT 1,-- 0 = تُعتمد تلقائياً (مثل الاضطرارية)
    needs_attachment  INTEGER NOT NULL DEFAULT 0,-- مثل التقرير الطبي
    for_selected      INTEGER NOT NULL DEFAULT 0,-- 1 = امتياز لموظفين محددين فقط
    active            INTEGER NOT NULL DEFAULT 1,
    sort              INTEGER NOT NULL DEFAULT 0
);

-- أنواع الإجازات اللي هي امتياز لموظفين محددين
CREATE TABLE IF NOT EXISTS employee_leave_types (
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    type_code   TEXT NOT NULL REFERENCES leave_types(code),
    PRIMARY KEY (employee_id, type_code)
);

-- مواقع البصمة المسموحة لكل موظف (بدون صفوف = كل المواقع الفعّالة)
CREATE TABLE IF NOT EXISTS employee_locations (
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    location_id INTEGER NOT NULL REFERENCES work_locations(id),
    PRIMARY KEY (employee_id, location_id)
);

-- مستويات الانتداب: بدل يومي ثابت لكل مستوى وظيفي (من الإعدادات)
CREATE TABLE IF NOT EXISTS assignment_levels (
    code            TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    daily_allowance REAL NOT NULL DEFAULT 0,
    active          INTEGER NOT NULL DEFAULT 1,
    sort            INTEGER NOT NULL DEFAULT 0
);

-- الانتداب: يطلبه الموظف (إن كان مفعّلاً له) ويعتمده المدير المباشر
CREATE TABLE IF NOT EXISTS assignments (
    id              INTEGER PRIMARY KEY,
    employee_id     INTEGER NOT NULL REFERENCES employees(id),
    destination     TEXT NOT NULL,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    reason          TEXT,
    level_name      TEXT,
    daily_allowance REAL NOT NULL DEFAULT 0,          -- لقطة وقت الطلب
    days            INTEGER NOT NULL,
    total           REAL NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled')),
    decided_by      INTEGER REFERENCES employees(id),
    decided_at      TEXT,
    decision_note   TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_assign_emp ON assignments(employee_id, start_date);

-- اعتماد الإضافي الشهري: المدير المباشر ثم الموارد البشرية — لا يُحتسب إلا المعتمد
CREATE TABLE IF NOT EXISTS overtime_approvals (
    employee_id        INTEGER NOT NULL REFERENCES employees(id),
    month              TEXT NOT NULL,                 -- YYYY-MM
    computed_seconds   INTEGER NOT NULL,              -- ما حسبه النظام وقت القرار
    approved_seconds   INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
    stage              TEXT,                          -- manager | hr
    manager_decided_by INTEGER REFERENCES employees(id),
    manager_decided_at TEXT,
    manager_note       TEXT,
    decided_by         INTEGER REFERENCES employees(id),
    decided_at         TEXT,
    decision_note      TEXT,
    PRIMARY KEY (employee_id, month)
);

-- طلبات الحضور: نسيان بصمة / تصحيح وقت / عمل خارج الموقع — المدير المباشر ثم الموارد البشرية
CREATE TABLE IF NOT EXISTS attendance_requests (
    id                 INTEGER PRIMARY KEY,
    employee_id        INTEGER NOT NULL REFERENCES employees(id),
    kind               TEXT NOT NULL CHECK (kind IN ('forgot_in','forgot_out','correct','offsite')),
    work_date          TEXT NOT NULL,
    action             TEXT,                  -- للتصحيح: check_in | check_out
    time_from          TEXT NOT NULL,         -- HH:MM
    time_to            TEXT,                  -- للعمل خارج الموقع
    reason             TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled')),
    stage              TEXT,                  -- manager | hr
    manager_decided_by INTEGER REFERENCES employees(id),
    manager_decided_at TEXT,
    manager_note       TEXT,
    decided_by         INTEGER REFERENCES employees(id),
    decided_at         TEXT,
    decision_note      TEXT,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_attreq_emp ON attendance_requests(employee_id, work_date);

-- إشعار الغياب: بلّغ الموظف (أو سجّله المدير/الموارد) قبل أو بعد بداية الدوام بساعة كحد أقصى
CREATE TABLE IF NOT EXISTS absence_notices (
    id          INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    date        TEXT NOT NULL,
    note        TEXT,
    source      TEXT NOT NULL DEFAULT 'employee',     -- employee | staff
    recorded_by INTEGER NOT NULL REFERENCES employees(id),
    created_at  TEXT NOT NULL,
    UNIQUE (employee_id, date)
);

-- قرار المدير في الغياب بدون إشعار: حسب اللائحة | مبلغ ثابت | بدون جزاء (أجر اليوم فقط)
CREATE TABLE IF NOT EXISTS absence_rulings (
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    date        TEXT NOT NULL,
    mode        TEXT NOT NULL CHECK (mode IN ('regulation','fixed','none')),
    decided_by  INTEGER NOT NULL REFERENCES employees(id),
    decided_at  TEXT NOT NULL,
    PRIMARY KEY (employee_id, date)
);

-- مرفقات الطلبات (تقرير طبي…) — الملف نفسه على القرص
CREATE TABLE IF NOT EXISTS attachments (
    id           INTEGER PRIMARY KEY,
    request_id   INTEGER NOT NULL REFERENCES leave_requests(id),
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    stored_as    TEXT NOT NULL,
    uploaded_by  INTEGER NOT NULL REFERENCES employees(id),
    uploaded_at  TEXT NOT NULL
);

-- تعديلات رصيد الإجازة السنوية (رصيد مرحّل، تصحيح…)
CREATE TABLE IF NOT EXISTS leave_adjustments (
    id          INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    year        INTEGER NOT NULL,
    days        REAL NOT NULL,              -- موجب = إضافة، سالب = خصم
    note        TEXT NOT NULL,
    created_by  INTEGER REFERENCES employees(id),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_adj_emp ON leave_adjustments(employee_id, year);

-- لائحة المخالفات والجزاءات (من لائحة تنظيم العمل): الجزاء حسب مرة التكرار
CREATE TABLE IF NOT EXISTS violation_rules (
    id       INTEGER PRIMARY KEY,
    grp      TEXT NOT NULL,                 -- الفئة: مواعيد العمل، تنظيم العمل، السلوك، السلامة
    text     TEXT NOT NULL,
    p1       TEXT NOT NULL DEFAULT '',      -- أول مرة: "إنذار كتابي" / "5%" / "يوم" / "فصل ..."
    p2       TEXT NOT NULL DEFAULT '',
    p3       TEXT NOT NULL DEFAULT '',
    p4       TEXT NOT NULL DEFAULT '',
    auto_key TEXT UNIQUE,                   -- ربط بالمخالفات المكتشفة من البصمة (late_15 …)
    active   INTEGER NOT NULL DEFAULT 1,
    sort     INTEGER NOT NULL DEFAULT 0
);

-- المساءلات: التيم ليدر يفتحها ← الموظف يرد ← مدير الموارد البشرية يقرر
CREATE TABLE IF NOT EXISTS inquiries (
    id             INTEGER PRIMARY KEY,
    employee_id    INTEGER NOT NULL REFERENCES employees(id),
    work_date      TEXT NOT NULL,                 -- يوم المخالفة
    category       TEXT NOT NULL,                 -- late | break_over | exit_overdue | absence | early_leave | behavior | other
    details        TEXT NOT NULL,
    facts          TEXT,                          -- JSON: أرقام البصمة وقت الإنشاء
    status         TEXT NOT NULL DEFAULT 'awaiting_reply'
                   CHECK (status IN ('awaiting_reply','replied','decided','cancelled')),
    reply          TEXT,
    replied_at     TEXT,
    reply_due      TEXT NOT NULL,
    decision       TEXT,                          -- no_action | verbal_warning | written_warning | deduction | other_action
    deduction_days REAL,
    decision_note  TEXT,
    decided_by     INTEGER REFERENCES employees(id),
    decided_at     TEXT,
    created_by     INTEGER NOT NULL REFERENCES employees(id),
    created_at     TEXT NOT NULL,
    violation_rule_id INTEGER REFERENCES violation_rules(id),   -- البند من لائحة الجزاءات
    occurrence     INTEGER                        -- كم مرة (مع هذي) خلال فترة التكرار وقت الإنشاء
);
CREATE INDEX IF NOT EXISTS idx_inquiries_emp ON inquiries(employee_id, work_date);

-- الإشعارات
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),   -- المستلم
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT,
    link        TEXT,
    dedupe_key  TEXT UNIQUE,                  -- يمنع تكرار نفس التنبيه
    created_at  TEXT NOT NULL,
    read_at     TEXT,
    emailed_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_notif_emp ON notifications(employee_id, created_at);

-- إعدادات تُعدّل من لوحة التحكم (تتقدم على متغيرات البيئة)
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_locations (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL,
    lat      REAL NOT NULL,
    lng      REAL NOT NULL,
    radius_m REAL NOT NULL DEFAULT 150,
    active   INTEGER NOT NULL DEFAULT 1
);

-- أجهزة البصمة الثابتة (تابلت المصنع)
CREATE TABLE IF NOT EXISTS devices (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,
    location_id INTEGER REFERENCES work_locations(id),
    active      INTEGER NOT NULL DEFAULT 1
);

-- أسباب الخروج من الصالة (تتعدل من الإعدادات)
CREATE TABLE IF NOT EXISTS exit_reasons (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL,
    alert_minutes  INTEGER NOT NULL DEFAULT 15,   -- تنبيه إذا طوّل أكثر
    counts_as_work INTEGER NOT NULL DEFAULT 0,    -- 1 = خروج لشغل، ما ينخصم
    is_default     INTEGER NOT NULL DEFAULT 0,
    sort           INTEGER NOT NULL DEFAULT 0,
    active         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS attendance_events (
    id          INTEGER PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    action      TEXT NOT NULL CHECK (action IN ('check_in','break_start','break_end','check_out')),
    ts          TEXT NOT NULL,                  -- UTC ISO-8601 (وقت السيرفر)
    work_date   TEXT NOT NULL,                  -- يوم العمل (تاريخ الحضور بتوقيت الشركة)
    source      TEXT NOT NULL DEFAULT 'mobile', -- mobile | kiosk
    device_id   INTEGER REFERENCES devices(id),
    location_id INTEGER REFERENCES work_locations(id),
    lat         REAL,
    lng         REAL,
    accuracy_m  REAL,
    distance_m  REAL,
    reason_id   INTEGER REFERENCES exit_reasons(id),   -- لحركة الخروج
    recorded_by INTEGER REFERENCES employees(id),      -- المشرف إذا سجّلها بالنيابة
    note        TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_emp_ts ON attendance_events(employee_id, ts);
CREATE INDEX IF NOT EXISTS ix_events_emp_day ON attendance_events(employee_id, work_date);
CREATE INDEX IF NOT EXISTS ix_events_day ON attendance_events(work_date);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    employee_id INTEGER NOT NULL REFERENCES employees(id),
    expires_at  TEXT NOT NULL,
    device_id   INTEGER REFERENCES devices(id)   -- غير فارغ = جلسة من جهاز المصنع
);

-- كل فترة عمل = سجل hr.attendance في أودو
CREATE TABLE IF NOT EXISTS odoo_attendance_map (
    start_event_id     INTEGER PRIMARY KEY REFERENCES attendance_events(id),
    odoo_attendance_id INTEGER NOT NULL,
    closed             INTEGER NOT NULL DEFAULT 0
);
"""

# أعمدة أضيفت بعد النسخة الأولى — تُضاف تلقائياً لقواعد البيانات القديمة
MIGRATIONS = [
    ("employees", "department", "TEXT"),
    ("employees", "role", "TEXT NOT NULL DEFAULT 'employee'"),
    ("employees", "allow_mobile", "INTEGER NOT NULL DEFAULT 1"),
    ("employees", "scope", "TEXT NOT NULL DEFAULT 'department'"),
    ("employees", "shift_id", "INTEGER"),
    ("employees", "hire_date", "TEXT"),
    ("employees", "annual_leave_days", "REAL"),
    ("employees", "email", "TEXT"),
    ("holidays", "source", "TEXT NOT NULL DEFAULT 'local'"),
    ("holidays", "odoo_id", "INTEGER"),
    ("inquiries", "violation_rule_id", "INTEGER"),
    ("employees", "mobile", "TEXT"),
    ("employees", "must_change_pin", "INTEGER NOT NULL DEFAULT 0"),
    ("employees", "manager_id", "INTEGER"),
    ("employees", "field_staff", "INTEGER NOT NULL DEFAULT 0"),   # يبصم من أي مكان مع حفظ الموقع
    ("employees", "job_level", "TEXT"),                  # مستوى الانتداب (من assignment_levels)
    ("employees", "assignment_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("leave_requests", "stage", "TEXT"),                 # manager | hr (للمعلّق)
    ("leave_requests", "manager_decided_by", "INTEGER"),
    ("leave_requests", "manager_decided_at", "TEXT"),
    ("leave_requests", "manager_note", "TEXT"),
    ("inquiries", "occurrence", "INTEGER"),
    ("attendance_events", "device_id", "INTEGER"),
    ("attendance_events", "location_id", "INTEGER"),
    ("attendance_events", "lat", "REAL"),
    ("attendance_events", "lng", "REAL"),
    ("attendance_events", "accuracy_m", "REAL"),
    ("attendance_events", "distance_m", "REAL"),
    ("attendance_events", "reason_id", "INTEGER"),
    ("attendance_events", "recorded_by", "INTEGER"),
    ("attendance_events", "note", "TEXT"),
    ("sessions", "device_id", "INTEGER"),
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def local_date(ts: datetime) -> date:
    return ts.astimezone(config.TIMEZONE).date()


@contextmanager
def connect():
    conn = sqlite3.connect(config.DB_PATH, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


# الأدوار: hr = مدير الموارد البشرية (كل شي + الموافقات)، hr_specialist = أخصائي (كل العمليات بدون موافقات)،
# manager = مدير قسم، supervisor = تيم ليدر، employee = موظف
HR_ROLES = ("hr", "hr_specialist")


def _migrate_roles(conn) -> None:
    """قواعد قديمة: قيد الدور ناقص أدوار جديدة — SQLite ما يعدّل القيود، فنعيد بناء الجدول."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='employees'").fetchone()
    if row is None or "hr_specialist" in row["sql"]:
        return
    new_sql = re.sub(r"CHECK \(role IN \([^)]*\)\)",
                     "CHECK (role IN ('employee','supervisor','manager','hr_specialist','hr'))", row["sql"])
    new_sql = new_sql.replace("CREATE TABLE employees", "CREATE TABLE employees_new", 1)
    cols = ", ".join(r["name"] for r in conn.execute("PRAGMA table_info(employees)"))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(new_sql)
        conn.execute(f"INSERT INTO employees_new ({cols}) SELECT {cols} FROM employees")
        conn.execute("DROP TABLE employees")
        conn.execute("ALTER TABLE employees_new RENAME TO employees")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


_JUNK = set('"\'`«»“”‘’')


def ascii_digits(value: str | None) -> str:
    """الأرقام العربية (٤٨٢٦) والفارسية ← 4826، وبدون مسافات ولا حروف مخفية
    (علامات اتجاه النص اللي يضيفها الكيبورد العربي، المسافات الخاصة، علامات التنصيص)."""
    out = []
    for ch in (value or "").translate(_DIGITS):
        if ch in _JUNK or ch.isspace() or unicodedata.category(ch) in ("Cf", "Cc", "Zs", "Zl", "Zp"):
            continue
        out.append(ch)
    return "".join(out)


def _pin_diagnosis(raw: str) -> str:
    """وصف المشكلة في الرمز بدون كشفه."""
    clean = ascii_digits(raw)
    bad = [ch for ch in clean if not ("0" <= ch <= "9")]
    if bad:
        kinds = "حروف" if any(ch.isalpha() for ch in bad) else "رموز"
        return f"يحتوي على {len(bad)} {kinds} غير رقمية"
    if not 4 <= len(clean) <= 12:
        return f"طوله {len(clean)} أرقام"
    return ""


def leave_type_labels(conn) -> dict[str, str]:
    return {r["code"]: r["name"] for r in conn.execute("SELECT code, name FROM leave_types")}


BOOTSTRAP_ERROR: str | None = None   # يظهر في /api/health ولوحة التحكم بدل ما يطيح السيرفر


def _bootstrap_admin(conn) -> None:
    """سيرفر جديد فاضي: ننشئ حساب الموارد البشرية الأول من متغيرات البيئة."""
    global BOOTSTRAP_ERROR
    BOOTSTRAP_ERROR = None
    code, pin = ascii_digits(config.BOOTSTRAP_CODE), ascii_digits(config.BOOTSTRAP_PIN)
    if not (code or pin):
        return
    if conn.execute("SELECT 1 FROM employees").fetchone() and not config.BOOTSTRAP_RESET:
        return
    if not code or not pin:
        BOOTSTRAP_ERROR = "المتغير PICKER_ADMIN_CODE أو PICKER_ADMIN_PIN غير موجود في إعدادات الخادم"
        return
    if not pin.isascii() or not pin.isdigit() or not 4 <= len(pin) <= 12:
        BOOTSTRAP_ERROR = (f"يجب أن يكون PICKER_ADMIN_PIN أرقاماً فقط (من 4 إلى 12 رقماً) — "
                           f"{_pin_diagnosis(config.BOOTSTRAP_PIN)}. عدّله في إعدادات الخادم")
        return
    if not code.isascii() or not code.isdigit():
        BOOTSTRAP_ERROR = "يجب أن يكون PICKER_ADMIN_CODE أرقاماً فقط — عدّله في إعدادات الخادم"
        return
    name = (config.BOOTSTRAP_NAME or "").strip() or "الموارد البشرية"
    existing = conn.execute("SELECT id FROM employees WHERE code = ?", (code,)).fetchone()
    if existing:   # إعادة ضبط: الرمز من المتغير، وصلاحية مدير الموارد، وفعّال
        set_pin(conn, existing["id"], pin)
        conn.execute("UPDATE employees SET role = 'hr', scope = 'all', active = 1 WHERE id = ?", (existing["id"],))
    else:
        create_employee(conn, code, name, pin, role="hr", scope="all", department="الموارد البشرية")
    if config.BOOTSTRAP_RESET:
        BOOTSTRAP_ERROR = "تم ضبط حساب المدير من PICKER_ADMIN_RESET — احذف هذا المتغير بعد تسجيل الدخول"


def _add_missing_columns(conn) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, column, ddl in MIGRATIONS:
        if table in tables:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db() -> None:
    with connect() as conn:
        _add_missing_columns(conn)      # قواعد قديمة: الأعمدة الجديدة قبل ما تنبني الفهارس عليها
        _migrate_roles(conn)
        conn.executescript(SCHEMA)
        _add_missing_columns(conn)      # قاعدة جديدة: الأعمدة اللي في الترحيلات فقط
        if not conn.execute("SELECT 1 FROM exit_reasons").fetchone():
            conn.executemany(
                "INSERT INTO exit_reasons (name, alert_minutes, counts_as_work, is_default, sort) VALUES (?,?,?,?,?)",
                [("استراحة", 60, 0, 1, 1), ("دورة مياه", 10, 0, 0, 2), ("صلاة", 15, 0, 0, 3),
                 ("استلام مواد", 15, 1, 0, 4), ("مهمة من قائد الفريق", 30, 1, 0, 5)])
        _bootstrap_admin(conn)
        if not conn.execute("SELECT 1 FROM leave_types").fetchone():
            conn.executemany(
                "INSERT INTO leave_types (code, name, deduct_percent, uses_annual, yearly_limit, notice_days,"
                " needs_approval, needs_attachment, for_selected, sort) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [("annual", "إجازة سنوية", 0, 1, None, 7, 1, 0, 0, 1),
                 ("emergency", "إجازة اضطرارية", 0, 0, 9, 0, 0, 0, 1, 2),
                 ("sick", "إجازة مرضية", 0, 0, None, 0, 1, 1, 0, 3),
                 ("unpaid", "إجازة بدون راتب", 100, 0, None, 0, 1, 0, 0, 4),
                 ("other", "إجازة أخرى", 0, 0, None, 0, 1, 0, 0, 5)])
        if not conn.execute("SELECT 1 FROM violation_rules").fetchone():
            from .violations_seed import RULES
            conn.executemany("INSERT INTO violation_rules (grp, text, p1, p2, p3, p4, auto_key, sort) VALUES (?,?,?,?,?,?,?,?)",
                             [(*r, i) for i, r in enumerate(RULES, 1)])
        # قواعد قديمة: أسماء الأسباب الافتراضية بالعامية ← الفصحى (فقط لو ما تغيّرت)
        conn.execute("UPDATE exit_reasons SET name = 'استراحة' WHERE name = 'بريك'")
        conn.execute("UPDATE exit_reasons SET name = 'مهمة من قائد الفريق' WHERE name = 'مهمة من المشرف'")
        if not conn.execute("SELECT 1 FROM shifts").fetchone():
            conn.execute("INSERT INTO shifts (name, start_time, grace_minutes, is_default) VALUES (?,?,?,1)",
                         ("الدوام الرئيسي", config.SHIFT_START, config.LATE_GRACE_MINUTES))


# ---------- قواعد الدوام ----------

def get_rules(conn) -> dict:
    """ساعات العمل وحد البريك — من لوحة التحكم، وإلا من متغيرات البيئة."""
    vals = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings")}
    hours = float(vals.get("required_hours", config.REQUIRED_WORK_HOURS))
    brk = int(vals.get("break_limit_minutes", config.BREAK_LIMIT_MINUTES))
    raw_days = vals.get("work_days", config.WORK_DAYS)
    work_days = sorted({int(d) for d in raw_days.split(",") if d.strip() != ""})
    return {"required_hours": hours, "break_limit_minutes": brk,
            "required_seconds": int(hours * 3600), "break_limit_seconds": brk * 60,
            "work_days": work_days,
            "annual_leave_days": float(vals.get("annual_leave_days", config.ANNUAL_LEAVE_DAYS)),
            "leave_count_mode": vals.get("leave_count_mode", "workdays"),  # workdays | calendar
            "notify": {
                "requests": vals.get("notify_requests", "1") == "1",           # طلبات وقرارات
                "absent": vals.get("notify_absent", "1") == "1",               # ما بصم حضور
                "absent_after_minutes": int(vals.get("notify_absent_after", "30")),
                "break_over": vals.get("notify_break_over", "1") == "1",
                "forgot_checkout": vals.get("notify_forgot_checkout", "1") == "1",
                "forgot_after_hours": float(vals.get("notify_forgot_after", "2")),
            }}  # أيام الأسبوع بترقيم بايثون: الاثنين=0 … الأحد=6


def set_setting(conn, key: str, value) -> None:
    conn.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, str(value)))


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------- الموظفون والدخول ----------

def _hash_pin(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 200_000).hex()


def create_employee(conn, code: str, name: str, pin: str, job_title: str | None = None,
                    odoo_employee_id: int | None = None, *, department: str | None = None,
                    role: str = "employee", allow_mobile: bool = True, scope: str = "department",
                    shift_id: int | None = None) -> int:
    pin = ascii_digits(pin)
    salt = secrets.token_hex(16)
    cur = conn.execute(
        "INSERT INTO employees (code, name, job_title, department, pin_salt, pin_hash, role,"
        " allow_mobile, scope, shift_id, odoo_employee_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (code, name, job_title, department, salt, _hash_pin(pin, salt), role,
         1 if allow_mobile else 0, scope, shift_id, odoo_employee_id),
    )
    return cur.lastrowid


WEAK_PINS = {"0000", "1111", "2222", "3333", "4444", "5555", "6666", "7777", "8888", "9999",
             "1234", "4321", "1122", "1212", "0123", "9876", "123456", "654321", "000000", "111111"}


def pin_problem(emp, new_pin: str) -> str | None:
    """قواعد الرمز الجديد اللي يختاره الموظف."""
    new_pin = ascii_digits(new_pin)
    if not new_pin.isascii() or not new_pin.isdigit() or not 4 <= len(new_pin) <= 8:
        return "يجب أن يتكون الرمز من 4 إلى 8 أرقام"
    if new_pin in WEAK_PINS or len(set(new_pin)) == 1:
        return "الرمز سهل التخمين — اختر رمزاً آخر"
    mobile = "".join(ch for ch in (emp["mobile"] or "") if ch.isdigit())
    if mobile and new_pin in mobile:
        return "لا تستخدم أرقاماً من رقم جوالك"
    if new_pin == emp["code"]:
        return "لا تستخدم رقمك الوظيفي"
    return None


def set_pin(conn, employee_id: int, pin: str, *, must_change: bool = False) -> None:
    pin = ascii_digits(pin)
    salt = secrets.token_hex(16)
    conn.execute("UPDATE employees SET pin_salt = ?, pin_hash = ?, must_change_pin = ? WHERE id = ?",
                 (salt, _hash_pin(pin, salt), 1 if must_change else 0, employee_id))
    conn.execute("DELETE FROM sessions WHERE employee_id = ?", (employee_id,))  # خروج من كل الأجهزة


def pin_matches(row, pin: str) -> bool:
    return hmac.compare_digest(row["pin_hash"], _hash_pin(ascii_digits(pin), row["pin_salt"]))


def verify_employee(conn, code: str, pin: str) -> sqlite3.Row | None:
    code, pin = ascii_digits(code), ascii_digits(pin)
    row = conn.execute("SELECT * FROM employees WHERE code = ? AND active = 1", (code,)).fetchone()
    if row is None:
        _hash_pin(pin, "timing-equalizer")  # لا نكشف وجود الرقم الوظيفي من زمن الاستجابة
        return None
    if not hmac.compare_digest(row["pin_hash"], _hash_pin(pin, row["pin_salt"])):
        return None
    return row


def create_session(conn, employee_id: int, device_id: int | None = None) -> str:
    token = secrets.token_urlsafe(32)
    if device_id is None:
        expires = utcnow() + timedelta(hours=config.SESSION_HOURS)
    else:
        expires = utcnow() + timedelta(seconds=config.KIOSK_SESSION_SECONDS)
    conn.execute("INSERT INTO sessions (token, employee_id, expires_at, device_id) VALUES (?,?,?,?)",
                 (token, employee_id, expires.isoformat(), device_id))
    return token


def session_for_token(conn, token: str) -> sqlite3.Row | None:
    """يرجع بيانات الموظف + device_id للجلسة (أو None إذا انتهت)."""
    return conn.execute(
        "SELECT e.*, s.device_id AS session_device_id FROM sessions s"
        " JOIN employees e ON e.id = s.employee_id"
        " LEFT JOIN devices d ON d.id = s.device_id"
        " WHERE s.token = ? AND s.expires_at > ? AND e.active = 1"
        "   AND (s.device_id IS NULL OR d.active = 1)",
        (token, utcnow().isoformat()),
    ).fetchone()


def delete_session(conn, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


# ---------- المواقع والأجهزة ----------

def create_location(conn, name: str, lat: float, lng: float, radius_m: float = 150) -> int:
    return conn.execute("INSERT INTO work_locations (name, lat, lng, radius_m) VALUES (?,?,?,?)",
                        (name, lat, lng, radius_m)).lastrowid


def reset_device_token(conn, device_id: int) -> str:
    token = secrets.token_urlsafe(24)
    conn.execute("UPDATE devices SET token_hash = ? WHERE id = ?", (_sha256(token), device_id))
    return token


def create_device(conn, name: str, location_id: int | None) -> tuple[int, str]:
    """يرجع (id, رمز الإعداد). الرمز يظهر مرة واحدة فقط ويُخزن مشفراً."""
    token = secrets.token_urlsafe(24)
    device_id = conn.execute("INSERT INTO devices (name, token_hash, location_id) VALUES (?,?,?)",
                             (name, _sha256(token), location_id)).lastrowid
    return device_id, token


def device_for_token(conn, token: str) -> sqlite3.Row | None:
    if not token:
        return None
    return conn.execute(
        "SELECT d.*, l.name AS location_name FROM devices d"
        " LEFT JOIN work_locations l ON l.id = d.location_id"
        " WHERE d.token_hash = ? AND d.active = 1",
        (_sha256(token),),
    ).fetchone()


# ---------- الحركات ----------

EVENT_SELECT = ("SELECT ev.*, r.name AS reason_name, COALESCE(r.counts_as_work, 0) AS counts_as_work,"
                " rb.name AS recorded_by_name FROM attendance_events ev"
                " LEFT JOIN exit_reasons r ON r.id = ev.reason_id"
                " LEFT JOIN employees rb ON rb.id = ev.recorded_by")


def row_to_event(r) -> Event:
    return Event(r["id"], r["action"], datetime.fromisoformat(r["ts"]), date.fromisoformat(r["work_date"]),
                 reason_id=r["reason_id"], reason_name=r["reason_name"],
                 counts_as_work=bool(r["counts_as_work"]), recorded_by=r["recorded_by_name"])


_row_to_event = row_to_event


def default_reason_id(conn) -> int | None:
    r = conn.execute("SELECT id FROM exit_reasons WHERE active = 1 ORDER BY is_default DESC, sort, id LIMIT 1").fetchone()
    return r["id"] if r else None


def last_event(conn, employee_id: int) -> Event | None:
    r = conn.execute(
        EVENT_SELECT + " WHERE ev.employee_id = ? ORDER BY ev.ts DESC, ev.id DESC LIMIT 1",
        (employee_id,),
    ).fetchone()
    return _row_to_event(r) if r else None


def day_events(conn, employee_id: int, work_date: date) -> list[Event]:
    rows = conn.execute(
        EVENT_SELECT + " WHERE ev.employee_id = ? AND ev.work_date = ? ORDER BY ev.ts, ev.id",
        (employee_id, work_date.isoformat()),
    ).fetchall()
    return [_row_to_event(r) for r in rows]


def current_state(conn, employee_id: int) -> tuple[str, Event | None]:
    last = last_event(conn, employee_id)
    if last is None:
        return "off", None
    return state_after(day_events(conn, employee_id, last.work_date)), last


def current_work_date(conn, employee_id: int, now: datetime) -> date:
    """اليوم الذي تعرضه صفحة البصمة.

    - إذا الموظف داخل الدوام/البريك: يوم الحضور المفتوح (حتى لو تجاوز منتصف الليل).
    - إذا انصرف اليوم بعد منتصف الليل من وردية أمس: نعرض يوم تلك الوردية.
    - غير ذلك: تاريخ اليوم.
    """
    state, last = current_state(conn, employee_id)
    today = local_date(now)
    if last is None:
        return today
    if state != "off":
        return last.work_date
    if last.action == CHECK_OUT and local_date(last.ts) == today:
        return last.work_date
    return today


def record_punch(conn, employee_id: int, action: str, now: datetime, source: str = "mobile",
                 **meta) -> Event:
    """يسجل حركة بعد التحقق من صحتها. يرفع InvalidTransition إذا كانت غير مسموحة.

    meta (اختياري): device_id, location_id, lat, lng, accuracy_m, distance_m,
                    reason_id (للخروج — الافتراضي "بريك"), recorded_by, note
    """
    # نخزن دائماً بتوقيت UTC — الترتيب في قاعدة البيانات يعتمد على النص
    now = now.astimezone(timezone.utc)
    conn.execute("BEGIN IMMEDIATE")  # يمنع تسجيل حركتين متزامنتين (ضغط مزدوج)
    try:
        state, last = current_state(conn, employee_id)
        next_state(state, action)
        if last is not None and now < last.ts:
            now = last.ts  # حماية ترتيب الحركات لو تغيّرت ساعة السيرفر
        work_date = local_date(now) if state == "off" else last.work_date
        cur = conn.execute(
            "INSERT INTO attendance_events (employee_id, action, ts, work_date, source, device_id,"
            " location_id, lat, lng, accuracy_m, distance_m, reason_id, recorded_by, note)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (employee_id, action, now.isoformat(), work_date.isoformat(), source,
             meta.get("device_id"), meta.get("location_id"), meta.get("lat"), meta.get("lng"),
             meta.get("accuracy_m"), meta.get("distance_m"),
             (meta.get("reason_id") or default_reason_id(conn)) if action == "break_start" else None,
             meta.get("recorded_by"), meta.get("note")),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return Event(cur.lastrowid, action, now, work_date)
