import os

# الفحوصات الدورية تُشغّل يدوياً في الاختبارات
os.environ.setdefault("PICKER_SCHEDULER", "0")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_login_throttle():
    from app import throttle
    throttle.reset()
    yield
