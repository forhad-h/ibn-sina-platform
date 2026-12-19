"""A small five-field cron parser (minute hour day-of-month month day-of-week), evaluated in UTC.

Supports ``*``, numbers, ranges (``1-5``), lists (``1,15``), steps (``*/15``, ``8-18/2``), month and day
names (``jan``, ``mon``) and the shortcuts ``@hourly``, ``@daily``, ``@weekly`` and ``@monthly``. As in
standard cron, when both day-of-month and day-of-week are restricted, a day matching either one runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

_SHORTCUTS = {"@hourly": "0 * * * *", "@daily": "0 6 * * *", "@midnight": "0 0 * * *",
              "@weekly": "0 6 * * mon", "@monthly": "0 6 1 * *"}
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DAYS = {d: i for i, d in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
_FIELDS = (("minute", 0, 59, {}), ("hour", 0, 23, {}), ("day of month", 1, 31, {}), ("month", 1, 12, _MONTHS),
           ("day of week", 0, 7, _DAYS))


def _value(token: str, names: dict[str, int], what: str) -> int:
    token = token.lower()
    if token in names:
        return names[token]
    if not token.isdigit():
        raise ValueError(f"invalid {what} value {token!r}")
    return int(token)


def _field(text: str, what: str, lo: int, hi: int, names: dict[str, int]) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        base, _, step_text = part.partition("/")
        step = int(step_text) if step_text.isdigit() and int(step_text) > 0 else None
        if step_text and step is None:
            raise ValueError(f"invalid step in {what}: {part!r}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = _value(a, names, what), _value(b, names, what)
        else:
            start = end = _value(base, names, what)
            if step:
                end = hi
        if not (lo <= start <= hi and lo <= end <= hi) or start > end:
            raise ValueError(f"{what} out of range in {part!r} (allowed {lo}-{hi})")
        values.update(range(start, end + 1, step or 1))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    day_restricted: bool
    weekday_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> Cron:
        text = _SHORTCUTS.get(expression.strip().lower(), expression.strip())
        parts = text.split()
        if len(parts) != 5:
            raise ValueError("a schedule needs five fields: minute hour day-of-month month day-of-week")
        sets = [_field(p, what, lo, hi, names) for p, (what, lo, hi, names) in zip(parts, _FIELDS, strict=True)]
        weekdays = frozenset(d % 7 for d in sets[4])
        return cls(expression=expression.strip(), minutes=sets[0], hours=sets[1], days=sets[2], months=sets[3],
                   weekdays=weekdays, day_restricted=parts[2] != "*", weekday_restricted=parts[4] != "*")

    def _day_ok(self, t: datetime) -> bool:
        dom = t.day in self.days
        dow = (t.isoweekday() % 7) in self.weekdays
        if self.day_restricted and self.weekday_restricted:
            return dom or dow
        return dom and dow

    def next_after(self, after: datetime) -> datetime:
        """The first matching minute strictly after ``after`` (an aware datetime, treated as UTC)."""
        t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = t + timedelta(days=366 * 5)
        while t < limit:
            if t.month not in self.months:
                t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
                continue
            if not self._day_ok(t):
                t = t.replace(hour=0, minute=0) + timedelta(days=1)
                continue
            if t.hour not in self.hours:
                t = t.replace(minute=0) + timedelta(hours=1)
                continue
            if t.minute not in self.minutes:
                t += timedelta(minutes=1)
                continue
            return t
        raise ValueError(f"schedule {self.expression!r} never runs")
