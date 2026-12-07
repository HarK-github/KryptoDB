"""Turns time words in a question ("yesterday", "last Tuesday") into absolute ranges."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional, Tuple
from zoneinfo import ZoneInfo

from kryptodb.core.settings import settings

logger = logging.getLogger("kryptodb.core.retrieval.time_range")

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_NUMBERS = {
    word: value
    for value, words in enumerate(
        ("a an one", "two couple", "three few", "four", "five", "six", "seven", "eight", "nine", "ten"), start=1
    )
    for word in words.split()
}
_COUNT = rf"(?P<count>\d{{1,4}}|{'|'.join(_NUMBERS)})(?:\s+of)?"
_UNIT = r"(?P<unit>minute|hour|day|week|month|year)s?"

# Questions about what was said or saved, as opposed to what was true at the time
_RECORDING = re.compile(
    r"\b(?:tell|told|say|said|mention(?:ed)?|discuss(?:ed)?|talk(?:ed)?|decided?|agreed?|learn(?:ed|t)?|saved?|"
    r"stored?|record(?:ed)?|add(?:ed)?|remember(?:ed)?|noted?|shared?|changed?|updated?|happen(?:ed)?)\b"
    r"|\b(?:what's|what is|anything) new\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TimeRange:
    """since <= t < until, both timezone-aware."""

    since: datetime
    until: datetime


def local_now() -> datetime:
    """Current time in KRYPTODB_TIMEZONE, or in the server's own timezone if that is not set."""
    if settings.timezone:
        try:
            return datetime.now(ZoneInfo(settings.timezone))
        except (KeyError, ValueError, OSError):
            logger.warning("Unknown KRYPTODB_TIMEZONE %r; using the server's timezone", settings.timezone)
    return datetime.now().astimezone()


def describe_calendar(now: datetime) -> str:
    """States today's date and the surrounding weeks, so a model need not work them out."""
    monday = now.date() - timedelta(days=now.weekday())

    def week(offset: int) -> str:
        first = monday + timedelta(weeks=offset)
        return f"{first} to {first + timedelta(days=6)}"

    return f"Today is {now:%A %Y-%m-%d}. Last week was {week(-1)}, this week is {week(0)}, next week is {week(1)}."


def local_date(timestamp: Any) -> Optional[str]:
    """The calendar day of a stored ISO timestamp, as the user would name it."""
    try:
        return datetime.fromisoformat(str(timestamp)).astimezone(local_now().tzinfo).date().isoformat()
    except ValueError:
        return None


def asks_what_was_recorded(question: str) -> bool:
    return bool(_RECORDING.search(question))


def parse_time_range(text: str, now: datetime) -> Optional[TimeRange]:
    """Finds the past or current period a question names; None if it names none.

    `now` must be timezone-aware. Days, weeks (from Monday) and months follow its timezone.
    """
    found = _find_range(" ".join(text.lower().split()), now)
    if found is None or found.since > now:
        return None
    if re.search(r"\bsince\b", text, re.IGNORECASE):
        return TimeRange(found.since, now)
    return found


def _find_range(text: str, now: datetime) -> Optional[TimeRange]:
    today = now.date()

    def start(day: date) -> datetime:
        return datetime.combine(day, time.min, tzinfo=now.tzinfo)

    def days(first: date, last: date) -> TimeRange:
        return TimeRange(start(first), start(last + timedelta(days=1)))

    def calendar(unit: str, back: int) -> TimeRange:
        """The whole day, week, month or year that lies `back` units before the current one."""
        if unit == "day":
            return days(today - timedelta(days=back), today - timedelta(days=back))
        if unit == "week":
            monday = today - timedelta(days=today.weekday(), weeks=back)
            return days(monday, monday + timedelta(days=6))
        if unit == "month":
            return TimeRange(*(start(d) for d in _month(today.year, today.month - back)))
        return days(date(today.year - back, 1, 1), date(today.year - back, 12, 31))

    try:
        iso_dates = [date.fromisoformat(d) for d in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text)]
        if iso_dates:
            return days(min(iso_dates), max(iso_dates))

        if m := re.search(rf"\b{_COUNT}\s+{_UNIT}\s+ago\b", text):
            count, unit = _count(m), m["unit"]
            if unit in ("minute", "hour"):
                step = timedelta(**{f"{unit}s": 1})
                return TimeRange(now - step * (count + 1), now - step * (count - 1))
            return calendar(unit, count)

        if m := re.search(rf"\b(?:last|past|previous)\s+{_COUNT}\s+{_UNIT}\b", text):
            count, unit = _count(m), m["unit"]
            if unit in ("month", "year"):
                return TimeRange(now - timedelta(days=count * (30 if unit == "month" else 365)), now)
            return TimeRange(now - timedelta(**{f"{unit}s": count}), now)

        if "day before yesterday" in text:
            return calendar("day", 2)
        if re.search(r"\blast night\b", text):
            return TimeRange(start(today) - timedelta(hours=6), start(today) + timedelta(hours=6))
        if re.search(r"\byesterday\b", text):
            return calendar("day", 1)
        if re.search(r"\bthis morning\b", text):
            return TimeRange(start(today), start(today) + timedelta(hours=12))
        if re.search(r"\b(?:today|tonight|this (?:afternoon|evening))\b", text):
            return calendar("day", 0)

        if m := re.search(r"\b(last|past|previous|this)\s+(week|month|year)\b", text):
            return calendar(m[2], 0 if m[1] == "this" else 1)

        if m := re.search(rf"\b(last|past|previous|this|on|since)\s+({'|'.join(_WEEKDAYS)})\b", text):
            back = (today.weekday() - _WEEKDAYS.index(m[2])) % 7
            if back == 0 and m[1] in ("last", "past", "previous"):
                back = 7
            return calendar("day", back)

        if m := re.search(rf"\b(?:in|last|since|during)\s+({'|'.join(_MONTHS)})(?:\s+(\d{{4}}))?\b", text):
            month = _MONTHS.index(m[1]) + 1
            year = int(m[2]) if m[2] else today.year - (month > today.month)
            return TimeRange(*(start(d) for d in _month(year, month)))
    except (ValueError, OverflowError):  # e.g. 2026-02-31, or 9999 years ago
        return None
    return None


def _count(match: "re.Match[str]") -> int:
    return _NUMBERS.get(match["count"]) or int(match["count"])


def _month(year: int, month: int) -> Tuple[date, date]:
    """First day of a month and of the next one. `month` may be zero or negative: earlier years."""
    index = year * 12 + month - 1
    return date(index // 12, index % 12 + 1, 1), date((index + 1) // 12, (index + 1) % 12 + 1, 1)
