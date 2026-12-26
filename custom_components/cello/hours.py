"""Conservative paid hours for a specific Cello street-parking tariff."""

from __future__ import annotations

import math
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .api import ISRAEL, Parking


@dataclass(frozen=True, slots=True)
class Window:
    """An unknown window never authorizes an automatic parking action."""

    closes: datetime | None = None
    tomorrow: datetime | None = None
    final: bool = False
    tomorrow_id: int | None = None
    tomorrow_price: float | None = None
    extendable: bool = False


@dataclass(frozen=True, slots=True)
class _Rate:
    tariff_id: int
    price: float
    opens: datetime
    closes: datetime


def _clock(day: date, value: object) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::00)?", value):
        return None
    local = datetime.combine(day, time.fromisoformat(value), ISRAEL)
    # Refuse missing or ambiguous wall times at a daylight saving transition.
    return local if local.utcoffset() == local.replace(fold=1).utcoffset() else None


def _positive(value: object) -> bool:
    return type(value) in (int, float) and 0 < value < math.inf


def _category(city: int, zone: int, tariff_id: int | None, schedules: list[dict]) -> list[dict]:
    """Only the actual customer's category is relevant, even for a new weekday."""
    if not schedules or any(type(i) is not int or i < 0 for i in (city, zone, tariff_id)):
        return []
    if any(
        not isinstance(row, dict)
        or type(row.get("CityID")) is not int
        or type(row.get("ZoneID")) is not int
        or row.get("CityID") != city
        or row.get("ZoneID") != zone
        or type(row.get("ID")) is not int
        or row["ID"] < 0
        or type(row.get("CategoryTypeID")) is not int
        for row in schedules
    ):
        return []
    by_id = {row["ID"]: row for row in schedules}
    if len(by_id) != len(schedules) or tariff_id not in by_id:
        return []
    category = by_id[tariff_id]["CategoryTypeID"]
    return [row for row in schedules if row["CategoryTypeID"] == category]


def _rate(day: date, rows: list[dict], excluded_dates: Collection[date]) -> _Rate | None:
    """Use one unambiguous hourly rate. Never fill gaps between charging periods."""
    if day in excluded_dates:
        return None
    mask = 1 << (day.isoweekday() % 7)  # Cello starts with Sunday at bit zero.
    applicable = []
    for row in rows:
        days = row.get("DaysOfWeek")
        if type(days) is not int or not 1 <= days <= 127:
            return None
        if days & mask:
            applicable.append(row)
    if len(applicable) != 1:
        return None
    row = applicable[0]
    price = row.get("HourPrice")
    if type(row.get("TypeID")) is not int or row["TypeID"] != 1 or not _positive(price):
        return None
    # Changes in eligibility, partial hours, or special terms need personal review.
    if any(
        row.get(key) not in (None, "", 0)
        for key in (
            "FreeTime",
            "FirstHourPrice",
            "SecondHourPrice",
            "ThirdHourPrice",
            "DailyCapPrice",
            "TotalDaysForPeriodPark",
            "ExtraText",
        )
    ):
        return None
    opens = _clock(day, row.get("BeginAt"))
    closes = _clock(day, row.get("EndAt"))
    if not opens or not closes or closes <= opens:
        return None
    return _Rate(row["ID"], price, opens, closes)


def window(parking: Parking, schedules: list[dict], *, excluded_dates: Collection[date] = ()) -> Window:
    """Resolve today's paid cutoff and the next calendar day's opening in Israel."""
    if any(t.tzinfo is None for t in (parking.start, parking.end, parking.server_time)):
        return Window()
    start, end, now = (t.astimezone(ISRAEL) for t in (parking.start, parking.end, parking.server_time))
    day = start.date()
    rates = _category(parking.city_id, parking.zone_id, parking.tariff_id, schedules)
    today = _rate(day, rates, excluded_dates)
    if (
        not today
        or today.tariff_id != parking.tariff_id
        or not today.opens <= start < end
        or start >= today.closes
        or end.date() != day
        or now < start
    ):
        return Window()
    following = _rate(day + timedelta(days=1), rates, excluded_dates)
    # ParkingMaxTime limits one session. It does not establish a daily limit.
    final = end >= today.closes
    return Window(
        closes=today.closes,
        tomorrow=following.opens if following else None,
        final=final,
        tomorrow_id=following.tariff_id if following else None,
        tomorrow_price=following.price if following else None,
        extendable=not final and now < end,
    )


def opening_after_close(
    closes: datetime,
    city: int,
    zone: int,
    tariff_id: int,
    schedules: list[dict],
    *,
    excluded_dates: Collection[date] = (),
) -> _Rate | None:
    """Quote a dated offer. Only skip Saturday if absent from this tariff category."""
    if closes.tzinfo is None:
        return None
    day = closes.astimezone(ISRAEL).date()
    rows = _category(city, zone, tariff_id, schedules)
    today = _rate(day, rows, excluded_dates)
    if not today or today.tariff_id != tariff_id or today.closes != closes:
        return None
    following = day + timedelta(days=1)
    if following in excluded_dates:
        return None
    # _rate validated every weekday mask. A listed but ambiguous Saturday must block the offer.
    if following.weekday() == 5 and not any(row["DaysOfWeek"] & 64 for row in rows):
        following += timedelta(days=1)
    return _rate(following, rows, excluded_dates)


def rate_for_day(
    day: date,
    city: int,
    zone: int,
    tariff_id: int | None,
    schedules: list[dict],
    *,
    excluded_dates: Collection[date] = (),
) -> _Rate | None:
    """Resolve the exact tariff for a vehicle, never substituting a different weekday or category."""
    rate = _rate(day, _category(city, zone, tariff_id, schedules), excluded_dates)
    return rate if rate and rate.tariff_id == tariff_id else None


def valid_start(
    now: datetime,
    city: int,
    zone: int,
    tariff_id: int,
    price: float,
    schedules: list[dict],
    *,
    excluded_dates: Collection[date] = (),
    expected_opening: datetime | None = None,
) -> bool:
    """Recheck a dated, previously approved start against fresh schedules."""
    if now.tzinfo is None or not _positive(price):
        return False
    local = now.astimezone(ISRAEL)
    today = rate_for_day(local.date(), city, zone, tariff_id, schedules, excluded_dates=excluded_dates)
    return bool(
        today
        and today.price == price
        and (expected_opening is None or today.opens == expected_opening)
        and today.opens <= local < min(today.closes, today.opens + timedelta(minutes=3))
    )
