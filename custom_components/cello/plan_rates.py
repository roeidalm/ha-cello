"""Quote a scheduled start without assuming an active vehicle or a resident discount."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

from .hours import _category, _clock, _rate

# Cello chooses eligibility at start. Only use a clearly general tariff as a reference.
_GENERAL = frozenset(
    {"אורח", "אורחים", "מבקר", "מבקרים", "כללי", "רגיל", "תעריף רגיל", "guest", "visitor", "standard"}
)


@dataclass(frozen=True, slots=True)
class Quote:
    """All times are local to the parking location, regardless of the user's device."""

    at: datetime
    opens: datetime
    closes: datetime
    tariff_id: int
    price: float
    category: str
    category_id: int
    max_minutes: int | None

    def as_dict(self) -> dict:
        """Return the terms shown for approval, without any vehicle or account data."""
        return {
            "at": self.at.isoformat(),
            "opens": self.opens.isoformat(),
            "closes": self.closes.isoformat(),
            "tariff_id": self.tariff_id,
            "price": self.price,
            "category": self.category,
            "category_id": self.category_id,
            "max_minutes": self.max_minutes,
        }


def quote(
    day: date,
    clock: str,
    city: int,
    zone: int,
    schedules: list[dict],
    *,
    excluded_dates: Collection[date] = (),
) -> Quote | None:
    """Resolve one occurrence on its exact Israeli date. Never silently move a requested time."""
    if type(day) is not date or day in excluded_dates or not isinstance(clock, str):
        return None
    if clock != "opening" and len(clock) != 5:
        return None
    if not isinstance(schedules, list) or not schedules or not isinstance(schedules[0], dict):
        return None
    # _category checks the whole feed for mixed locations, malformed or duplicate IDs.
    if not _category(city, zone, schedules[0].get("ID"), schedules):
        return None
    groups: dict[int, list[dict]] = {}
    for row in schedules:
        category_id = row["CategoryTypeID"]
        if category_id < 0:
            return None
        groups.setdefault(category_id, []).append(row)

    best = None
    mask = 1 << (day.isoweekday() % 7)
    for category_id, rows in groups.items():
        labels = [row.get("CategoryTypeName") for row in rows]
        if any(value is not None and not isinstance(value, str) for value in labels):
            return None
        names = {(value or "").strip() for value in labels}
        if len(names) != 1:
            return None
        label = names.pop()
        if label.casefold() not in _GENERAL and (label or len(groups) != 1):
            continue
        if any(type(r.get("DaysOfWeek")) is not int or not 1 <= r["DaysOfWeek"] <= 127 for r in rows):
            return None
        if not any(row["DaysOfWeek"] & mask for row in rows):
            continue
        rate = _rate(day, rows, excluded_dates)
        if not rate or (best and (best.opens, best.closes) != (rate.opens, rate.closes)):
            return None
        at = rate.opens if clock == "opening" else _clock(day, clock)
        if not at or not rate.opens <= at < rate.closes:
            return None
        row = next(row for row in rows if row["ID"] == rate.tariff_id)
        limit = row.get("ParkingMaxTime")
        if limit is not None and (type(limit) is not int or limit < 0):
            return None
        candidate = Quote(
            at,
            rate.opens,
            rate.closes,
            rate.tariff_id,
            rate.price,
            label or "כללי",
            category_id,
            limit or None,
        )
        # Never select the cheaper reference when several ordinary categories apply.
        if best is None or (candidate.price, candidate.tariff_id) > (best.price, best.tariff_id):
            best = candidate
    return best
