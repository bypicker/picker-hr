"""التحقق من موقع الموظف عند البصمة من الجوال."""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import config


@dataclass
class LocationCheck:
    ok: bool
    message: str
    location_id: int | None = None
    location_name: str | None = None
    distance_m: float | None = None


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """المسافة بالمتر بين نقطتين (Haversine)."""
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def check_location(conn, lat: float | None, lng: float | None, accuracy: float | None,
                   employee_id: int | None = None) -> LocationCheck:
    if lat is None or lng is None:
        return LocationCheck(False, "يجب السماح بالوصول إلى الموقع لتسجيل البصمة من الجوال")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return LocationCheck(False, "إحداثيات غير صحيحة")
    if accuracy is not None and accuracy > config.MAX_GPS_ACCURACY_M:
        return LocationCheck(False, f"دقة الموقع ضعيفة ({accuracy:.0f} م). فعّل GPS وحاول مرة أخرى")

    locations = conn.execute("SELECT * FROM work_locations WHERE active = 1").fetchall()
    if employee_id is not None:   # مواقع محددة للموظف؟ وإلا كل المواقع
        mine = {r["location_id"] for r in conn.execute(
            "SELECT location_id FROM employee_locations WHERE employee_id = ?", (employee_id,))}
        if mine:
            locations = [l for l in locations if l["id"] in mine]
            if not locations:
                return LocationCheck(False, "مواقع بصمتك المحددة موقوفة — تواصل مع الموارد البشرية")
    if not locations:
        return LocationCheck(False, "لم يتم تحديد مواقع العمل بعد — تواصل مع الموارد البشرية")

    nearest = min(locations, key=lambda l: distance_m(lat, lng, l["lat"], l["lng"]))
    d = distance_m(lat, lng, nearest["lat"], nearest["lng"])
    if d <= nearest["radius_m"]:
        return LocationCheck(True, f"داخل نطاق {nearest['name']}", nearest["id"], nearest["name"], d)
    away = f"{d / 1000:.1f} كم" if d >= 1000 else f"{d:.0f} م"
    return LocationCheck(False, f"أنت خارج نطاق العمل — تبعد {away} عن {nearest['name']}",
                         nearest["id"], nearest["name"], d)
