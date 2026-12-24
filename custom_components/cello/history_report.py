"""On-demand street parking statements and optional spending checks for one vehicle."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from .api import ISRAEL, AuthError, CelloClient, CelloError, Parking, _date, _id, _required_str, _rows
from .history import _money, _seconds
from .hours import _category, _rate, window
from .plan_rates import quote

_MAX_DAYS = 93
_CENT = Decimal("0.01")
_BAD_RANGE = "יש לבחור טווח של עד 93 ימים המסתיים לכל המאוחר היום."
_BAD_REPORT = "לא ניתן לאמת את דוח החניה של Cello."
_UNCERTAIN = "לא ניתן לאמת את ההוצאה מול המגבלה. לא נשלחה בקשת חניה."


@dataclass(frozen=True, slots=True, repr=False)
class _Charge:
    start: datetime
    end: datetime
    amount: Decimal | None
    location: str

    def as_dict(self) -> dict:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "seconds": _seconds(self.start, self.end),
            "amount": None if self.amount is None else _money(self.amount),
            "location": self.location,
        }


def _amount(value) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite():
            amount.quantize(_CENT)
            return amount
    except (InvalidOperation, ValueError):
        pass
    return None


def _local(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(ISRAEL)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise CelloError(_BAD_RANGE)
    return now.astimezone(ISRAEL)


def _day(value: str | date) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise CelloError(_BAD_RANGE)


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


async def _charges(
    client: CelloClient,
    vehicle: str,
    active: list[Parking],
    now: datetime,
    days: set[date],
    *,
    strict: bool = False,
) -> list[_Charge]:
    """Read each month just once. Only extract completed street rows for the requested dates."""
    if not vehicle or not isinstance(active, list):
        raise CelloError(_BAD_REPORT)
    current = [p for p in active if p.vehicle == vehicle]
    pending_ids = {p.id for p in current}
    pending_starts = {p.start for p in current}
    selected: dict[int, _Charge] = {}
    for year, month in sorted({(day.year, day.month) for day in days}):
        doc = await client._request(
            "Info/GetTransactionReport",
            params={"year": year, "month": month, "byBill": "false"},
            fresh=True,
        )
        if not isinstance(doc, dict) or doc.get("Status", 200) != 200:
            raise CelloError(_BAD_REPORT)
        for item in _rows(doc, "List"):
            if _id(item.get("Type")) != 1 or _required_str(item.get("CarNumber")) != vehicle:
                continue
            key = _id(item.get("ID"))
            if key in pending_ids:
                continue
            start = _date(item.get("DateIn"))
            if start in pending_starts:
                continue
            end = _date(item.get("DateOut"))
            if end.date() not in days:
                continue
            if end.timestamp() < start.timestamp():
                raise CelloError(_BAD_REPORT)
            if end.timestamp() > now.timestamp():
                if strict:
                    raise CelloError(_UNCERTAIN)
                continue
            location = item.get("Location")
            row = _Charge(
                start, end, _amount(item.get("Price")), location.strip() if isinstance(location, str) else ""
            )
            if key in selected and selected[key] != row:
                raise CelloError(_BAD_REPORT)
            selected[key] = row
    return sorted(selected.values(), key=lambda row: row.end.timestamp(), reverse=True)


def _summary(rows: list[_Charge]) -> dict:
    costs = [r.amount for r in rows if r.amount is not None]
    return {
        "count": len(rows),
        "seconds": sum(_seconds(r.start, r.end) for r in rows),
        "amount": _money(sum(costs, Decimal(0))) if len(costs) == len(rows) else None,
    }


async def report(
    client: CelloClient,
    vehicle: str,
    active: list[Parking],
    start: str | date | None = None,
    end: str | date | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """Group completed charges by Israeli close date. Filters do not change the live period summaries."""
    local = _local(now)
    today = local.date()
    week = today - timedelta(days=today.isoweekday() % 7)
    month = today.replace(day=1)
    last = today if end is None else _day(end)
    first = last.replace(day=1) if start is None else _day(start)
    if not first <= last <= today or (last - first).days >= _MAX_DAYS:
        raise CelloError(_BAD_RANGE)
    dates = _days(first, last)
    needed = set(dates).union(_days(min(month, week), today))
    rows = await _charges(client, vehicle, active, local, needed)
    by_day = defaultdict(list)
    filtered = []
    for row in rows:
        by_day[row.end.date()].append(row)
        if first <= row.end.date() <= last:
            filtered.append(row)
    return {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "today": _summary(by_day[today]),
        "week": _summary([r for r in rows if r.end.date() >= week]),
        "month": _summary([r for r in rows if r.end.date() >= month]),
        "total": _summary(filtered),
        "days": [{"date": day.isoformat(), **_summary(by_day[day])} for day in dates],
        "rows": [r.as_dict() for r in filtered],
    }


def _limit(value: float | None) -> Decimal | None:
    if value is None:
        return None
    amount = _amount(value)
    if amount is None or amount <= 0 or amount != amount.quantize(_CENT):
        raise CelloError(_UNCERTAIN)
    return amount


def _projection(
    now: datetime,
    parking: Parking | None,
    city: int,
    zone: int,
    rates: list[dict],
) -> Decimal:
    """Reserve a whole session or extension at the highest applicable simple hourly rate."""
    if not isinstance(rates, list) or not rates or not isinstance(rates[0], dict):
        raise CelloError(_UNCERTAIN)
    if not _category(city, zone, rates[0].get("ID"), rates):
        raise CelloError(_UNCERTAIN)
    # Disregard free minutes when projecting the maximum. Never price a tiered or unknown tariff.
    groups = defaultdict(list)
    by_id = {}
    for row in rates:
        mask, free = row.get("DaysOfWeek"), row.get("FreeTime")
        if type(mask) is not int or not 1 <= mask <= 127:
            raise CelloError(_UNCERTAIN)
        if free is not None and (type(free) is not int or free < 0):
            raise CelloError(_UNCERTAIN)
        simple = {**row, "FreeTime": 0}
        groups[row["CategoryTypeID"]].append(simple)
        by_id[row["ID"]] = simple

    schedules = list(by_id.values())
    day = now.date()
    reserved = Decimal(0)
    at = now.replace(second=0, microsecond=0)
    if parking is None:
        if not quote(day, at.strftime("%H:%M"), city, zone, schedules):
            raise CelloError(_UNCERTAIN)
    else:
        amount = _amount(parking.amount)
        if (
            (parking.city_id, parking.zone_id) != (city, zone)
            or not window(parking, schedules).extendable
            or not parking.start <= now < parking.end
            or parking.start.astimezone(ISRAEL).date() != day
            or amount is None
            or amount < 0
        ):
            raise CelloError(_UNCERTAIN)
        at = parking.end
        reserved = amount
        groups = {0: _category(city, zone, parking.tariff_id, schedules)}

    maximum = Decimal(0)
    for category in groups.values():
        if not any(r["DaysOfWeek"] & (1 << (day.isoweekday() % 7)) for r in category):
            continue
        rate = _rate(day, category, ())
        if not rate:
            raise CelloError(_UNCERTAIN)
        if not rate.opens <= at < rate.closes:
            continue
        price = _amount(rate.price)
        limit = by_id[rate.tariff_id].get("ParkingMaxTime")
        if price is None or (limit is not None and (type(limit) is not int or limit < 0)):
            raise CelloError(_UNCERTAIN)
        minutes = (_seconds(at, rate.closes) + 59) // 60
        if limit:
            minutes = min(minutes, limit)
        if parking:
            # Keep the entire existing reservation, even when a discount was applied to its first hours.
            reserved = max(reserved, price * _seconds(parking.start, at) / 3600)
        maximum = max(maximum, price * minutes / 60)
    if maximum <= 0:
        raise CelloError(_UNCERTAIN)
    return (reserved + maximum).quantize(_CENT, rounding=ROUND_CEILING)


async def check_budget(
    client: CelloClient,
    vehicle: str,
    active: list[Parking],
    city_id: int,
    zone_id: int,
    *,
    daily: float | None = None,
    monthly: float | None = None,
    now: datetime | None = None,
) -> None:
    """Fail closed before a start or extension. This check must never be applied to a stop."""
    if daily is None and monthly is None:
        return
    day_cap, month_cap = _limit(daily), _limit(monthly)
    local = _local(now)
    today = local.date()
    dates = set(_days(today.replace(day=1), today)) if month_cap else {today}
    try:
        rows = await _charges(client, vehicle, active, local, dates, strict=True)
        current = [p for p in active if p.vehicle == vehicle]
        if len(current) > 1 or any(row.amount is None or row.amount < 0 for row in rows):
            raise CelloError(_UNCERTAIN)
        rates = await client.tariffs(city_id, zone_id)
        estimate = _projection(local, current[0] if current else None, city_id, zone_id, rates)
        if _local(now).date() != today:
            raise CelloError(_UNCERTAIN)
    except AuthError:
        raise
    except (CelloError, TimeoutError, OSError, InvalidOperation) as exc:
        raise CelloError(_UNCERTAIN) from exc
    if day_cap and sum((r.amount for r in rows if r.end.date() == today), estimate) > day_cap:
        raise CelloError("החניה עלולה לחרוג ממגבלת ההוצאה היומית. לא נשלחה בקשה.")
    if month_cap and sum((r.amount for r in rows), estimate) > month_cap:
        raise CelloError("החניה עלולה לחרוג ממגבלת ההוצאה החודשית. לא נשלחה בקשה.")
