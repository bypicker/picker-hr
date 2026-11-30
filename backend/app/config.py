"""إعدادات النظام — تُقرأ من متغيرات البيئة."""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent

# قاعدة البيانات المحلية
DB_PATH = Path(os.getenv("PICKER_DB_PATH", BASE_DIR / "picker_hr.sqlite3"))

# المنطقة الزمنية للشركة (تحدد "يوم العمل")
TIMEZONE = ZoneInfo(os.getenv("PICKER_TZ", "Asia/Riyadh"))

# ساعات الدوام المطلوبة يومياً (البريك لا يُحسب منها)
REQUIRED_WORK_HOURS = float(os.getenv("PICKER_REQUIRED_HOURS", "10"))
REQUIRED_WORK_SECONDS = int(REQUIRED_WORK_HOURS * 3600)

# الحد الأقصى لمجموع البريك في اليوم
BREAK_LIMIT_MINUTES = int(os.getenv("PICKER_BREAK_LIMIT_MINUTES", "60"))
BREAK_LIMIT_SECONDS = BREAK_LIMIT_MINUTES * 60

# مدة صلاحية جلسة الموظف على الجوال
SESSION_HOURS = int(os.getenv("PICKER_SESSION_HOURS", "12"))
# جلسة الجهاز الثابت قصيرة: الموظف يبصم ويطلع
KIOSK_SESSION_SECONDS = int(os.getenv("PICKER_KIOSK_SESSION_SECONDS", "90"))

# أيام الدوام (الاثنين=0 … الأحد=6). الافتراضي: الأحد إلى الخميس
WORK_DAYS = os.getenv("PICKER_WORK_DAYS", "6,0,1,2,3")

# رصيد الإجازة السنوية الافتراضي (أيام)
ANNUAL_LEAVE_DAYS = float(os.getenv("PICKER_ANNUAL_LEAVE_DAYS", "21"))

# بداية الدوام وفترة السماح للتأخير (لوحة المدير)
SHIFT_START = os.getenv("PICKER_SHIFT_START", "08:00")
LATE_GRACE_MINUTES = int(os.getenv("PICKER_LATE_GRACE_MINUTES", "15"))

# أقل دقة GPS مقبولة (بالمتر) — أسوأ من كذا نطلب من الموظف يعيد المحاولة
MAX_GPS_ACCURACY_M = float(os.getenv("PICKER_MAX_GPS_ACCURACY_M", "150"))

# الإيميل (اختياري — يتفعّل عند ضبط SMTP_HOST)
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER)
SMTP_SSL = os.getenv("SMTP_SSL", "0") == "1"     # 1 = منفذ 465
EMAIL_ENABLED = bool(SMTP_HOST and SMTP_FROM)
# الفحوصات الدورية للإشعارات (تُعطّل في الاختبارات)
SCHEDULER_ENABLED = os.getenv("PICKER_SCHEDULER", "1") == "1"
# رابط النظام (يُستخدم في الإيميلات)
PUBLIC_URL = os.getenv("PICKER_PUBLIC_URL", "").rstrip("/")

# ربط أودو (اختياري — يتفعل فقط إذا تم ضبط ODOO_URL)
ODOO_URL = os.getenv("ODOO_URL", "").rstrip("/")
ODOO_DB = os.getenv("ODOO_DB", "")
ODOO_USER = os.getenv("ODOO_USER", "")
ODOO_API_KEY = os.getenv("ODOO_API_KEY", "")
ODOO_ENABLED = bool(ODOO_URL and ODOO_DB and ODOO_USER and ODOO_API_KEY)
