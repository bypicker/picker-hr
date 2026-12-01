"""حماية الدخول من التخمين: الرمز السري 4 أرقام، فلازم نحد المحاولات الغلط.

- لكل رقم وظيفي: 5 محاولات غلط خلال 15 دقيقة ← يتقفل 15 دقيقة.
- لكل جهاز/عنوان: 20 محاولة غلط ← يتقفل (جهاز المصنع له حد أعلى لأن كل الموظفين عليه).
- الدخول الصحيح يمسح عداد الرقم الوظيفي.

في الذاكرة: النظام يشتغل بعملية وحدة، وإعادة التشغيل تمسح العدادات (مقبول).
"""
from __future__ import annotations

import threading
import time

from fastapi import HTTPException

WINDOW = 15 * 60
LOCK = 15 * 60
_lock = threading.Lock()
_fails: dict[tuple, list[float]] = {}
_locked: dict[tuple, float] = {}


def _clean(key: tuple, now: float) -> list[float]:
    recent = [t for t in _fails.get(key, []) if now - t < WINDOW]
    _fails[key] = recent
    return recent


def check(keys: list[tuple]) -> None:
    """قبل التحقق من الرمز: لو أي مفتاح مقفول نرفض."""
    now = time.monotonic()
    with _lock:
        for key in keys:
            until = _locked.get(key, 0)
            if until > now:
                minutes = max(1, round((until - now) / 60))
                raise HTTPException(429, f"محاولات خاطئة كثيرة — حاول مرة أخرى بعد {minutes} دقيقة")


def failed(keys: list[tuple[tuple, int]]) -> None:
    """(المفتاح، الحد) لكل مفتاح."""
    now = time.monotonic()
    with _lock:
        for key, limit in keys:
            recent = _clean(key, now)
            recent.append(now)
            if len(recent) >= limit:
                _locked[key] = now + LOCK
                _fails[key] = []
        if len(_fails) > 5000:   # ما نخلي الذاكرة تكبر بلا حد
            for k in [k for k, v in _fails.items() if not v][:2500]:
                del _fails[k]


def succeeded(key: tuple) -> None:
    with _lock:
        _fails.pop(key, None)


def reset() -> None:
    with _lock:
        _fails.clear()
        _locked.clear()
