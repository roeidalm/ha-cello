"""Costs and durations from completed transaction reports and current street parking."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from time import monotonic

from .api import ISRAEL, CelloClient, CelloError, Parking, _date, _id, _required_str, _rows


@dataclass(frozen=True, slots=True, repr=False)
class ClosedParking:
    """Only the fields needed for today's calculation. Never persist the monthly report."""

    id: int
    vehicle: str
    start: datetime
    end: datetime
    price: float | None


@dataclass(frozen=True, slots=True)
class Totals:
    """Elapsed seconds and ILS. Only settled_amount is a reported charge."""

    active_seconds: int
    active_estimate: float | None
    today_seconds: int | None
    today_estimate: float | None
    settled_amount: float | None
    settled_seconds: int | None
    settled_count: int | None


async def history(client: CelloClient, day: date) -> list[ClosedParking]:
    """Request the calendar month, retaining only street transactions closed on this local date."""
    report = await client._request(
        "Info/GetTransactionReport",
        params={"year": day.year, "month": day.month, "byBill": "false"},
        fresh=True,
    )
    if not isinstance(report, dict):
        raise CelloError("Missing parking report")
    rows: dict[int, ClosedParking] = {}
    for item in _rows(report, "List"):
        if _id(item.get("Type")) != 1:
            continue
        end = _date(item.get("DateOut"))
        if end.date() != day:
            continue
        start = _date(item.get("DateIn"))
        if start.timestamp() > end.timestamp():
            raise CelloError("Inconsistent parking report times")
        price = item.get("Price")
        if type(price) not in (int, float) or not math.isfinite(price):
            price = None
        row = ClosedParking(_id(item.get("ID")), _required_str(item.get("CarNumber")), start, end, price)
        if row.id in rows and rows[row.id] != row:
            raise CelloError("Conflicting entries in parking report")
        rows[row.id] = row
    return list(rows.values())


def _seconds(start: datetime, end: datetime) -> int:
    return max(0, int(end.timestamp() - start.timestamp()))


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _accrued(p: Parking, seconds: int, rates: list[dict] | None) -> Decimal | None:
    """Prorate only simple hourly tariffs. Amount can cover the entire reserved period."""
    if seconds == 0:
        return Decimal(0)
    if p.tariff_id is None:
        return None
    matches = [
        r
        for r in rates or []
        if (r.get("CityID"), r.get("ZoneID"), r.get("ID")) == (p.city_id, p.zone_id, p.tariff_id)
    ]
    if len(matches) != 1:
        return None
    rate = matches[0]
    price = rate.get("HourPrice")
    if type(price) not in (int, float) or not math.isfinite(price) or price < 0:
        return None
    if (
        rate.get("FreeTime")
        or rate.get("DailyCapPrice") is not None
        or rate.get("TotalDaysForPeriodPark")
        or any(
            rate.get(k) not in (None, price) for k in ("FirstHourPrice", "SecondHourPrice", "ThirdHourPrice")
        )
    ):
        return None
    hourly = Decimal(str(price))
    # Discounts, free periods or tier changes can make a straight-line estimate misleading.
    if p.amount is not None:
        projected = hourly * _seconds(p.start, p.end) / 3600
        if abs(projected - Decimal(str(p.amount))) > hourly / 60 + Decimal("0.01"):
            return None
    return hourly * seconds / 3600


def totals(
    rows: list[ClosedParking] | None,
    active: list[Parking],
    now: datetime,
    vehicle: str | None = None,
    rates: list[dict] | None = None,
) -> Totals:
    """Summarize one vehicle or the account. A failed report is distinct from an empty report."""
    local = now.astimezone(ISRAEL)
    midnight = datetime.combine(local.date(), time.min, ISRAEL)
    current = {p.id: p for p in active if vehicle is None or p.vehicle == vehicle}
    active_seconds = today_seconds = 0
    active_cost = today_cost = Decimal(0)
    unknown_active = unknown_today = False
    for p in current.values():
        end = min(p.end, local, key=datetime.timestamp)
        seconds = _seconds(p.start, end)
        today = _seconds(max(p.start, midnight), end)
        active_seconds += seconds
        today_seconds += today
        estimate = _accrued(p, seconds, rates)
        if estimate is None:
            unknown_active = True
            unknown_today |= today > 0
        elif seconds:
            active_cost += estimate
            today_cost += estimate * today / seconds
    active_estimate = None if unknown_active else _money(active_cost)
    if rows is None:
        return Totals(active_seconds, active_estimate, None, None, None, None, None)

    # Both feeds may briefly contain the same transaction as a session closes.
    starts = {(p.vehicle, p.start) for p in current.values()}
    settled = {
        r.id: r
        for r in rows
        if (vehicle is None or r.vehicle == vehicle)
        and r.id not in current
        and (r.vehicle, r.start) not in starts
        and r.end.date() == local.date()
        and r.end.timestamp() <= local.timestamp()
    }
    settled_seconds = sum(_seconds(max(r.start, midnight), r.end) for r in settled.values())
    paid: Decimal | None = Decimal(0)
    for row in settled.values():
        if row.price is None:
            paid = None
            break
        paid += Decimal(str(row.price))
    return Totals(
        active_seconds,
        active_estimate,
        today_seconds + settled_seconds,
        None if paid is None or unknown_today else _money(paid + today_cost),
        None if paid is None else _money(paid),
        settled_seconds,
        len(settled),
    )


def _now(sessions: list[Parking]) -> datetime:
    if not sessions:
        return datetime.now(ISRAEL)
    return max(p.server_time for p in sessions).astimezone(ISRAEL)


def _snapshot(sessions: list[Parking], day: date) -> tuple:
    return day, frozenset((p.id, p.vehicle, p.start, p.end) for p in sessions)


class DailyStats:
    """Cache just today's street transactions and tariff lists for currently parked vehicles."""

    def __init__(self) -> None:
        self._rows: list[ClosedParking] | None = None
        self._snapshot: tuple | None = None
        self._history_at = 0.0
        self._tariffs: dict[tuple[int, int], tuple[float, list[dict]]] = {}

    async def update(
        self,
        client: CelloClient,
        sessions: list[Parking],
        city_id: int | None,
        zone_id: int | None,
        schedules: list[dict] | None,
        force: bool = False,
    ) -> None:
        """Use the selected schedule when possible. Never let optional data silence parking alerts."""
        now = monotonic()
        day = _now(sessions).date()
        snapshot = _snapshot(sessions, day)
        if force or snapshot != self._snapshot or now - self._history_at >= 600 or self._rows is None:
            try:
                self._rows = await history(client, day)
            except CelloError:
                self._rows = None
            self._history_at = now
            self._snapshot = snapshot

        locations = {(p.city_id, p.zone_id) for p in sessions}
        for loc in self._tariffs.keys() - locations:
            del self._tariffs[loc]
        for loc in locations:
            stamp, cached = self._tariffs.get(loc, (0, []))
            if loc == (city_id, zone_id):
                if not schedules:
                    self._tariffs.pop(loc, None)
                elif schedules is not cached or force:
                    self._tariffs[loc] = now, schedules
            elif force or not cached or now - stamp >= 3600:
                try:
                    self._tariffs[loc] = now, await client.tariffs(*loc)
                except CelloError:
                    self._tariffs.pop(loc, None)

    def rates(self, p: Parking) -> list[dict]:
        """Always resolve the live parking location, independent of destination browsing."""
        return self._tariffs.get((p.city_id, p.zone_id), (0, []))[1]

    def summary(self, sessions: list[Parking], vehicle: str | None) -> Totals:
        """Compute totals from the last poll without exposing individual history rows to HA."""
        now = _now(sessions)
        rows = self._rows if self._snapshot == _snapshot(sessions, now.date()) else None
        rates = [rate for _, current in self._tariffs.values() for rate in current]
        return totals(rows, sessions, now, vehicle, rates)
