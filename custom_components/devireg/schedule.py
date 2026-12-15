"""The weekly schedule of a DEVIreg Smart thermostat.

Each day has up to five comfort periods; the rest of the day runs at the
economy setpoint. The thermostat keeps them in two arrays: SCHEDULER_WEEK
holds periods 1-2 of each day (4 bytes a day) and SCHEDULER_WEEK_2 holds
periods 3-5 (6 bytes a day), Monday first. A period is a start and an end
byte; an unused period is two zero bytes.

A time byte has bit 7 set, the hour (0-24) in the low five bits, and the
quarter hour in bits 6-5 (00 = :00, 01 = :15, 10 = :30, 11 = :45).
Format from ha-devi-mqtt (which only knows :00 and :30); the quarter-hour
bit was seen on a real thermostat.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

_LOGGER = logging.getLogger(__name__)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PERIODS_PER_DAY = 5
WEEK_1_SIZE = 7 * 4
WEEK_2_SIZE = 7 * 6
STEP_MINUTES = 15
DAY_MINUTES = 24 * 60

# day -> list of (start, end) in minutes since midnight
Week = dict[str, list[tuple[int, int]]]

_warned: set[int] = set()


def decode_time(value: int) -> int | None:
    """Minutes since midnight, or None for an unused or unreadable byte."""
    if value == 0:
        return None
    hour = value & 0x1F
    if not value & 0x80 or hour > 24 or (hour == 24 and value & 0x60):
        if value not in _warned:
            _warned.add(value)
            _LOGGER.debug("Unknown schedule time byte %02x", value)
        return None
    return hour * 60 + ((value >> 5) & 0x03) * 15


def encode_time(minutes: int) -> int:
    hour, rest = divmod(minutes, 60)
    return 0x80 | ((rest // 15) << 5) | hour


def decode_week(week_1: bytes, week_2: bytes) -> Week:
    """Both arrays to {day: [(start, end), ...]}, in the thermostat's order."""
    week: Week = {}
    for index, day in enumerate(DAYS):
        raw = week_1[index * 4 : index * 4 + 4] + week_2[index * 6 : index * 6 + 6]
        periods = []
        for i in range(0, len(raw) - 1, 2):
            start, end = decode_time(raw[i]), decode_time(raw[i + 1])
            if start is not None and end is not None and start < end:
                periods.append((start, end))
        week[day] = periods
    return week


def encode_week(week: Week) -> tuple[bytes, bytes]:
    """{day: periods} to the two arrays. The week must be valid."""
    week_1 = bytearray()
    week_2 = bytearray()
    for day in DAYS:
        raw = bytearray()
        for start, end in sorted(week.get(day, [])):
            raw += bytes([encode_time(start), encode_time(end)])
        raw += bytes(2 * PERIODS_PER_DAY - len(raw))
        week_1 += raw[:4]
        week_2 += raw[4:]
    return bytes(week_1), bytes(week_2)


def parse_time(text: str) -> int:
    """'HH:MM' to minutes; '24:00' is the end of the day."""
    try:
        hours, minutes = (int(part) for part in str(text).strip().split(":"))
    except ValueError as err:
        raise ValueError(f"'{text}' is not a time like 06:30") from err
    if not (0 <= hours <= 24 and 0 <= minutes < 60) or (hours == 24 and minutes):
        raise ValueError(f"'{text}' is not a valid time")
    total = hours * 60 + minutes
    if total % STEP_MINUTES:
        raise ValueError(f"'{text}' is not on a quarter hour")
    return total


def format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def validate_day(day: str, periods: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted periods for one day; raises ValueError if they can't be stored."""
    if len(periods) > PERIODS_PER_DAY:
        raise ValueError(f"{day}: at most {PERIODS_PER_DAY} periods a day")
    ordered = sorted(periods)
    previous_end = -1
    for start, end in ordered:
        if start >= end:
            raise ValueError(f"{day}: {format_time(start)} is not before {format_time(end)}")
        if start < previous_end:
            raise ValueError(f"{day}: periods overlap")
        previous_end = end
    return ordered


def week_to_attribute(week: Week) -> dict[str, list[list[str]]]:
    return {
        day: [[format_time(start), format_time(end)] for start, end in week.get(day, [])]
        for day in DAYS
    }


def in_comfort(week: Week, when: datetime) -> bool:
    minutes = when.hour * 60 + when.minute
    return any(start <= minutes < end for start, end in week.get(DAYS[when.weekday()], []))


def next_change(week: Week, when: datetime) -> datetime | None:
    """The next time the schedule switches between comfort and economy."""
    if not any(week.get(day) for day in DAYS):
        return None
    now_comfort = in_comfort(week, when)
    midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(8):
        day_start = midnight + timedelta(days=offset)
        for start, end in week.get(DAYS[day_start.weekday()], []):
            for edge in (start, end):
                moment = day_start + timedelta(minutes=edge)
                if moment > when and in_comfort(week, moment) != now_comfort:
                    return moment
    return None
