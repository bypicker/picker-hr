import os

# الفحوصات الدورية تُشغّل يدوياً في الاختبارات
os.environ.setdefault("PICKER_SCHEDULER", "0")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_login_throttle():
    from app import throttle
    throttle.reset()
    yield


def link_managers(conn):
    """في بيانات الاختبار: كل موظف مديره المباشر = مدير قسمه."""
    conn.execute("UPDATE employees SET manager_id = (SELECT m.id FROM employees m WHERE m.role = 'manager'"
                 " AND m.department = employees.department) WHERE role != 'manager'")
