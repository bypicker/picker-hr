from datetime import date, datetime, timedelta, timezone

import pytest

from app import config, db
from app.attendance import (BREAK_END, BREAK_START, CHECK_IN, CHECK_OUT, Event,
                            InvalidTransition, summarize, work_segments)

REQ = 10 * 3600
T0 = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)  # 08:00 الرياض


def ev(i, action, hours):
    return Event(i, action, T0 + timedelta(hours=hours), date(2026, 11, 28))


def test_break_not_counted_toward_ten_hours():
    events = [ev(1, CHECK_IN, 0), ev(2, BREAK_START, 5), ev(3, BREAK_END, 6), ev(4, CHECK_OUT, 11)]
    s = summarize(events, T0 + timedelta(hours=12), REQ)
    assert s["worked_seconds"] == 10 * 3600
    assert s["break_seconds"] == 3600
    assert s["completed"] and s["remaining_seconds"] == 0 and s["overtime_seconds"] == 0
    assert s["state"] == "off"


def test_live_counters_while_working_and_on_break():
    events = [ev(1, CHECK_IN, 0), ev(2, BREAK_START, 4)]
    s = summarize(events, T0 + timedelta(hours=4, minutes=30), REQ)
    assert s["state"] == "on_break"
    assert s["worked_seconds"] == 4 * 3600          # العداد متوقف في البريك
    assert s["break_seconds"] == 30 * 60
    assert s["remaining_seconds"] == 6 * 3600
    assert s["allowed_actions"] == [BREAK_END]


def test_overtime_and_multiple_breaks():
    events = [ev(1, CHECK_IN, 0), ev(2, BREAK_START, 3), ev(3, BREAK_END, 3.5),
              ev(4, BREAK_START, 7), ev(5, BREAK_END, 8), ev(6, CHECK_OUT, 12)]
    s = summarize(events, T0 + timedelta(hours=13), REQ)
    assert s["worked_seconds"] == int(10.5 * 3600)
    assert s["overtime_seconds"] == 1800
    assert s["break_count"] == 2


def test_segments_map_to_odoo_records():
    events = [ev(1, CHECK_IN, 0), ev(2, BREAK_START, 5), ev(3, BREAK_END, 6)]
    segs = work_segments(events)
    assert [(s.start_event_id, s.end is None) for s in segs] == [(1, False), (3, True)]


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.sqlite3")
    db.init_db()
    with db.connect() as c:
        yield c


def test_invalid_transitions_rejected(conn):
    emp = db.create_employee(conn, "1", "x", "1234")
    with pytest.raises(InvalidTransition):
        db.record_punch(conn, emp, BREAK_START, T0)
    db.record_punch(conn, emp, CHECK_IN, T0)
    with pytest.raises(InvalidTransition):
        db.record_punch(conn, emp, CHECK_IN, T0 + timedelta(minutes=1))  # ضغط مزدوج
    db.record_punch(conn, emp, BREAK_START, T0 + timedelta(hours=1))
    with pytest.raises(InvalidTransition):
        db.record_punch(conn, emp, CHECK_OUT, T0 + timedelta(hours=2))  # لازم يرجع من البريك أولاً


def test_overnight_shift_stays_on_check_in_day(conn):
    emp = db.create_employee(conn, "2", "night", "1234")
    start = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)  # 18:00 الرياض
    db.record_punch(conn, emp, CHECK_IN, start)
    out = db.record_punch(conn, emp, CHECK_OUT, start + timedelta(hours=10))  # 04:00 اليوم التالي
    assert out.work_date == date(2026, 11, 28)
    assert db.current_work_date(conn, emp, start + timedelta(hours=11)) == date(2026, 11, 28)
    s = summarize(db.day_events(conn, emp, date(2026, 11, 28)), start + timedelta(hours=11), REQ)
    assert s["worked_seconds"] == REQ


def test_wrong_pin(conn):
    db.create_employee(conn, "3", "y", "1234")
    assert db.verify_employee(conn, "3", "9999") is None
    assert db.verify_employee(conn, "3", "1234")["name"] == "y"


def test_timestamps_stored_in_utc_regardless_of_input_offset(conn):
    from app import config as cfg
    emp = db.create_employee(conn, "9", "z", "1234")
    db.record_punch(conn, emp, CHECK_IN, datetime(2026, 11, 29, 0, 30, tzinfo=cfg.TIMEZONE))   # 21:30Z أمس
    db.record_punch(conn, emp, BREAK_START, datetime(2026, 11, 28, 22, 0, tzinfo=timezone.utc))
    ts = [r["ts"] for r in conn.execute("SELECT ts FROM attendance_events ORDER BY ts")]
    assert all(t.endswith("+00:00") for t in ts)
    assert db.current_state(conn, emp)[0] == "on_break"
