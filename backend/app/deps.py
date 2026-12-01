"""التحقق من الجلسات والصلاحيات."""
from fastapi import Depends, Header, HTTPException

from . import db


def bearer(authorization: str) -> str:
    return authorization.removeprefix("Bearer ").strip()


def current_session(authorization: str = Header(default="")):
    token = bearer(authorization)
    if not token:
        raise HTTPException(401, "يلزم تسجيل الدخول")
    with db.connect() as conn:
        emp = db.session_for_token(conn, token)
    if emp is None:
        raise HTTPException(401, "انتهت الجلسة، سجّل الدخول من جديد")
    return emp


def current_device(x_device_token: str = Header(default="")):
    with db.connect() as conn:
        device = db.device_for_token(conn, x_device_token)
    if device is None:
        raise HTTPException(401, "هذا الجهاز غير مسجل كجهاز بصمة")
    return device


def require_admin(emp=Depends(current_session)):
    """المدراء والموارد البشرية — لوحة الحضور."""
    if emp["role"] not in ("manager", *db.HR_ROLES) or emp["session_device_id"] is not None:
        raise HTTPException(403, "هذه الصفحة مخصصة للمديرين والموارد البشرية فقط")
    return emp


def require_staff(emp=Depends(current_session)):
    """المشرف والمدراء والموارد البشرية — لوحة المشرف والصالة والتسجيل بالنيابة."""
    if emp["role"] not in ("supervisor", "manager", *db.HR_ROLES) or emp["session_device_id"] is not None:
        raise HTTPException(403, "هذه الصفحة مخصصة لقادة الفرق والمديرين فقط")
    return emp


def require_hr(emp=Depends(require_admin)):
    """الموارد البشرية (المدير والأخصائي) — الموظفين والإعدادات والعمليات."""
    if emp["role"] not in db.HR_ROLES:
        raise HTTPException(403, "هذا القسم مخصص للموارد البشرية فقط")
    return emp


def require_hr_manager(emp=Depends(require_hr)):
    """مدير الموارد البشرية فقط — الموافقات والقرارات."""
    if emp["role"] != "hr":
        raise HTTPException(403, "الاعتماد من صلاحية مدير الموارد البشرية")
    return emp
