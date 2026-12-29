"""سجل حضور الدورات التثقيفية — تخزين مشترك على السيرفر (للموارد البشرية فقط).

الصفحة تُخدم من /training على نفس الدومين، وتدخل بحساب الموارد البشرية الموجود.
الحالة (الدورات والحضور والإعدادات) تنحفظ كوثيقة وحدة بنسخة (rev) لمنع الكتابة فوق تعديل جهاز ثاني.
الموظفون يُقرؤون مباشرة من قاعدة البصمة (الرقم الوظيفي والاسم والمسمى والقسم والنشاط فقط).
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import db
from .deps import require_hr

router = APIRouter(prefix="/api/training", dependencies=[Depends(require_hr)])
MAX_BYTES = 6 * 1024 * 1024

_DDL = """CREATE TABLE IF NOT EXISTS training_state (
    id INTEGER PRIMARY KEY CHECK (id = 1), rev INTEGER NOT NULL, data TEXT NOT NULL,
    updated_at TEXT NOT NULL, updated_by TEXT)"""


def _load(conn):
    conn.execute(_DDL)
    return conn.execute("SELECT rev, data, updated_at, updated_by FROM training_state WHERE id = 1").fetchone()


class StateIn(BaseModel):
    base_rev: int
    state: dict


@router.get("/state")
def get_state():
    with db.connect() as conn:
        row = _load(conn)
        emps = conn.execute("SELECT code, name, job_title, department, active FROM employees ORDER BY code").fetchall()
    return {
        "rev": row["rev"] if row else 0,
        "state": json.loads(row["data"]) if row else None,
        "updated_at": row["updated_at"] if row else None,
        "employees": [{"code": r["code"], "name": r["name"], "job_title": r["job_title"],
                       "department": r["department"], "active": bool(r["active"])} for r in emps],
    }


@router.put("/state")
def put_state(body: StateIn, emp=Depends(require_hr)):
    data = json.dumps(body.state, ensure_ascii=False, separators=(",", ":"))
    if len(data.encode()) > MAX_BYTES:
        raise HTTPException(413, "حجم البيانات كبير")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _load(conn)
            cur = row["rev"] if row else 0
            if body.base_rev != cur:
                conn.execute("ROLLBACK")
                return JSONResponse({"conflict": True, "rev": cur, "state": json.loads(row["data"]) if row else None},
                                    status_code=409)
            now = db.utcnow().isoformat()
            conn.execute("INSERT INTO training_state (id, rev, data, updated_at, updated_by) VALUES (1,?,?,?,?) "
                         "ON CONFLICT(id) DO UPDATE SET rev=excluded.rev, data=excluded.data, "
                         "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                         (cur + 1, data, now, emp["name"]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"rev": cur + 1}
