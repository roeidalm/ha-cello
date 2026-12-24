"""Read-only reference hours for an arbitrary instant in Israel, without an active session."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import date, datetime, timedelta

from .api import ISRAEL
from .hours import _category, _clock
from .plan_rates import quote


def _possible_days(rows: list[dict]) -> int:
    """Distinguish a missing weekday from a present but unusable hourly tariff."""
    mask = 0
    for row in rows:
        label = row.get("CategoryTypeName")
        if label is not None and not isinstance(label, str):
            return 0
        # Discounted residents can have separate hours. Unrecognized names are
        # kept so an ambiguous public tariff cannot be mistaken for a day off.
        label = (label or "").strip().casefold()
        if label in ("תו תושב", "תושב") or re.fullmatch(r"(?:special)?resident[0-9]*", label):
            continue
        days = row.get("DaysOfWeek")
        if type(days) is not int or not 1 <= days <= 127:
            return 0
        mask |= days
    return mask


def availability(
    now: datetime,
    city: int,
    zone: int,
    rows: list[dict],
    *,
    excluded_dates: Collection[date] = (),
) -> dict:
    """Return ordinary paid hours and the next known opening, never payment authorization."""
    result = {
        "status": "unknown",
        "opens_at": None,
        "closes_at": None,
        "next_at": None,
        "next_price": None,
        "price": None,
        "tariff_id": None,
    }
    if (
        not isinstance(now, datetime)
        or now.utcoffset() is None
        or not isinstance(rows, list)
        or not rows
        or not isinstance(rows[0], dict)
        or not _category(city, zone, rows[0].get("ID"), rows)
    ):
        return result
    try:
        local = now.astimezone(ISRAEL)
    except OverflowError:
        return result
    day = local.date()
    days = _possible_days(rows)
    if not days or not _clock(day, local.strftime("%H:%M")):
        return result

    # A nonempty week must have an occurrence within seven days. Each
    # excluded date can remove at most one such occurrence.
    horizon = min(7 * (1 + len(excluded_dates)), (date.max - day).days)
    for offset in range(horizon + 1):
        current = day + timedelta(days=offset)
        if current in excluded_dates or not (days & (1 << (current.isoweekday() % 7))):
            continue
        rate = quote(current, "opening", city, zone, rows, excluded_dates=excluded_dates)
        if rate is None:
            # A possible earlier charging period is unclear. Do not propose a later one.
            break
        if current == day:
            if local < rate.opens:
                status = "before"
            elif local >= rate.closes:
                status = "after"
            else:
                status = "open"
            result.update(
                status=status,
                opens_at=rate.opens.isoformat(),
                closes_at=rate.closes.isoformat(),
                price=rate.price,
                tariff_id=rate.tariff_id,
            )
        elif result["status"] == "unknown" and day not in excluded_dates:
            # Only a verified ordinary schedule on another day establishes
            # that this weekday was absent. A holiday is always uncertain.
            result["status"] = "closed"
        if rate.opens > local:
            result.update(next_at=rate.opens.isoformat(), next_price=rate.price)
            break
    return result
