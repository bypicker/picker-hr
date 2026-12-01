"""منطق الحضور والانصراف — بدون قاعدة بيانات حتى يسهل اختباره.

الحركات الأربع:
    check_in     تسجيل حضور
    break_start  بدء البريك
    break_end    رجوع من البريك
    check_out    انصراف

ساعات العمل = مجموع فترات العمل فقط (من حضور/رجوع إلى بريك/انصراف).
البريك يُحسب منفصلاً ولا يدخل في الـ 10 ساعات.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

CHECK_IN = "check_in"
BREAK_START = "break_start"
BREAK_END = "break_end"
CHECK_OUT = "check_out"
ACTIONS = (CHECK_IN, BREAK_START, BREAK_END, CHECK_OUT)

OFF = "off"            # خارج الدوام
WORKING = "working"    # على رأس العمل
ON_BREAK = "on_break"  # في البريك

# الانتقالات المسموحة: الحالة الحالية -> {الحركة: الحالة الجديدة}
TRANSITIONS: dict[str, dict[str, str]] = {
    OFF: {CHECK_IN: WORKING},
    WORKING: {BREAK_START: ON_BREAK, CHECK_OUT: OFF},
    ON_BREAK: {BREAK_END: WORKING},
}

ACTION_LABELS = {
    CHECK_IN: "تسجيل حضور",
    BREAK_START: "بدء الاستراحة",
    BREAK_END: "العودة من الاستراحة",
    CHECK_OUT: "انصراف",
}


class InvalidTransition(Exception):
    def __init__(self, state: str, action: str):
        self.state = state
        self.action = action
        super().__init__(f"الحركة '{ACTION_LABELS.get(action, action)}' غير مسموحة في الحالة الحالية")


@dataclass(frozen=True)
class Event:
    id: int
    action: str
    ts: datetime  # UTC aware
    work_date: date
    # سبب الخروج (لحركة break_start فقط)
    reason_id: int | None = None
    reason_name: str | None = None
    counts_as_work: bool = False   # خروج لشغل (استلام مواد، مهمة) = ما ينخصم
    recorded_by: str | None = None  # اسم المشرف إذا سجّلها بالنيابة


@dataclass(frozen=True)
class Segment:
    """فترة عمل متصلة — تقابل سجل hr.attendance واحد في أودو."""
    start_event_id: int
    start: datetime
    end: datetime | None  # None = الفترة ما زالت مفتوحة


def state_after(events: list[Event]) -> str:
    """حالة الموظف بعد آخر حركة."""
    state = OFF
    for ev in events:
        state = TRANSITIONS[state][ev.action]
    return state


def next_state(current: str, action: str) -> str:
    if action not in TRANSITIONS.get(current, {}):
        raise InvalidTransition(current, action)
    return TRANSITIONS[current][action]


def allowed_actions(state: str) -> list[str]:
    return list(TRANSITIONS[state].keys())


def work_segments(events: list[Event]) -> list[Segment]:
    """فترات العمل. الخروج لسبب "عمل" ما يقطع الفترة."""
    segments: list[Segment] = []
    open_start: Event | None = None
    in_work_exit = False
    for ev in events:
        if ev.action == BREAK_START and ev.counts_as_work:
            in_work_exit = True                     # الفترة مستمرة
        elif ev.action == BREAK_END and in_work_exit:
            in_work_exit = False
        elif ev.action in (CHECK_IN, BREAK_END):
            open_start = ev
        elif ev.action in (BREAK_START, CHECK_OUT) and open_start is not None:
            segments.append(Segment(open_start.id, open_start.ts, ev.ts))
            open_start = None
    if open_start is not None:
        segments.append(Segment(open_start.id, open_start.ts, None))
    return segments


def outside_intervals(events: list[Event]) -> list[tuple[Event, datetime | None]]:
    """كل مرات الخروج (أي سبب): (حركة الخروج، وقت الرجوع أو None)."""
    out: list[tuple[Event, datetime | None]] = []
    start: Event | None = None
    for ev in events:
        if ev.action == BREAK_START:
            start = ev
        elif ev.action == BREAK_END and start is not None:
            out.append((start, ev.ts))
            start = None
    if start is not None:
        out.append((start, None))
    return out


def break_intervals(events: list[Event]) -> list[tuple[datetime, datetime | None]]:
    """البريك المحسوب على الموظف (بدون الخروج لشغل)."""
    return [(ev.ts, end) for ev, end in outside_intervals(events) if not ev.counts_as_work]


def _total(intervals, now: datetime) -> int:
    return int(sum(((end or now) - start).total_seconds() for start, end in intervals))


def summarize(day_events: list[Event], now: datetime, required_seconds: int,
              break_limit_seconds: int = 3600) -> dict:
    """ملخص يوم عمل واحد (حركات اليوم مرتبة زمنياً)."""
    state = state_after(day_events)
    segments = work_segments(day_events)
    breaks = break_intervals(day_events)
    exits = outside_intervals(day_events)

    worked = _total([(s.start, s.end) for s in segments], now)
    on_break = _total(breaks, now)

    current_since = None
    current_exit = None
    if state == ON_BREAK and exits:
        ev = exits[-1][0]
        current_since = ev.ts
        current_exit = {"reason_id": ev.reason_id, "reason": ev.reason_name or "استراحة",
                        "counts_as_work": ev.counts_as_work, "since": ev.ts}
    elif state == WORKING:
        # بداية آخر فترة دوام متصلة (أول حضور أو آخر رجوع)
        last = next((e for e in reversed(day_events) if e.action in (CHECK_IN, BREAK_END)), None)
        current_since = last.ts if last else (segments[-1].start if segments else None)

    first_in = next((e.ts for e in day_events if e.action == CHECK_IN), None)
    last_out = next((e.ts for e in reversed(day_events) if e.action == CHECK_OUT), None)

    return {
        "state": state,
        "allowed_actions": allowed_actions(state),
        "worked_seconds": worked,
        "break_seconds": on_break,
        "break_count": len(breaks),
        "exit_count": len(exits),
        "outside_seconds": _total([(ev.ts, end) for ev, end in exits], now),
        "current_exit": current_exit,
        "break_limit_seconds": break_limit_seconds,
        "break_remaining_seconds": max(0, break_limit_seconds - on_break),
        "break_over_seconds": max(0, on_break - break_limit_seconds),
        "required_seconds": required_seconds,
        "remaining_seconds": max(0, required_seconds - worked),
        "overtime_seconds": max(0, worked - required_seconds),
        "completed": worked >= required_seconds,
        "current_since": current_since,
        "first_check_in": first_in,
        "last_check_out": last_out if state == OFF else None,
        "events": [
            {"id": e.id, "action": e.action, "label": ACTION_LABELS[e.action], "ts": e.ts,
             "reason": e.reason_name, "counts_as_work": e.counts_as_work, "recorded_by": e.recorded_by}
            for e in day_events
        ],
    }
