import os

# الفحوصات الدورية تُشغّل يدوياً في الاختبارات
os.environ.setdefault("PICKER_SCHEDULER", "0")
