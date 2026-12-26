"""One explicitly approved renewal, verified in two steps and reported once."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .api import ISRAEL, AuthError, CelloError, Parking
from .automatic import _key, stop_pending
from .hours import window
from .plan_rates import quote

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

_LOGGER = logging.getLogger(__name__)

STALE = "האישור פג או שפרטי החניה השתנו. יש לבדוק שוב את החניה לפני הארכה."
UNAVAILABLE = "לא ניתן לאמת הארכה חד־פעמית בתעריף זה. החניה לא הופסקה."


def _now() -> datetime:
    return datetime.now(ISRAEL)


@dataclass(frozen=True, slots=True)
class Terms:
    price: float
    minutes: int
    closes: datetime


@dataclass(frozen=True, slots=True, repr=False)
class Approval:
    parking: Parking
    user: str
    reference: str
    deadline: float
    terms: Terms


class ManualRenewal:
    """A single renewal can be approved from the dashboard or a session-bound phone prompt."""

    def __init__(self, coordinator: CelloCoordinator) -> None:
        self.c = coordinator
        self.pending: Approval | None = None

    def _check(self, args: dict, user: str, p: Parking | None) -> None:
        if (
            not p
            or args.get("confirm") is not True
            or args.get("vehicle") != p.vehicle
            or args.get("session_id") != p.id
            or self.c.vehicle != p.vehicle
        ):
            raise ServiceValidationError(STALE)
        self._check_session(user, p)

    def _check_session(self, user: str, p: Parking) -> None:
        c = self.c
        if (
            not user
            or not c.last_update_success
            or c.hass.state is CoreState.stopping
            or [_key(r) for r in c.data or [] if r.vehicle == p.vehicle] != [_key(p)]
            or p.vehicle not in c.vehicles
            or p.zone_id not in c.locations.get(p.city_id, ("", {}))[1]
            or stop_pending(c, p.vehicle)
            or c.has_offer(p.vehicle)
            or not p.start <= _now() < p.end
            or monotonic() < c._cooldown.get(p.vehicle, 0)
            or any(car == p.vehicle and deadline > monotonic() for (_, car), deadline in c._completed.items())
        ):
            raise ServiceValidationError(STALE)
        c.fleet.authorize(p.vehicle, user)

    async def _terms(self, p: Parking) -> Terms:
        c = self.c
        city, zone = p.city_id, p.zone_id
        rates, info, excluded = await asyncio.gather(
            c.client.tariffs(city, zone), c.client.extension_info(p), c.auto._calendar(_now().date())
        )
        now = _now()
        rate = quote(now.date(), now.strftime("%H:%M"), city, zone, rates, excluded_dates=excluded)
        win = window(p, rates, excluded_dates=excluded)
        if (
            not rate
            or rate.tariff_id != p.tariff_id
            or not win.extendable
            or rate.closes != win.closes
            or rate.closes.strftime("%H:%M:%S") != info["end_of_day"]
            or info["type"] not in (0, 1)
            or not rate.max_minutes
            or rate.max_minutes > 1440
            or info["max_minutes"] > rate.max_minutes
            or min(rate.closes, now + timedelta(minutes=info["max_minutes"])) <= p.end + timedelta(seconds=59)
        ):
            raise ServiceValidationError(UNAVAILABLE)
        return Terms(rate.price, info["max_minutes"], rate.closes)

    async def request(self, args: dict, user: str) -> dict:
        """Quote only. No parking mutation, notification or persisted permission."""
        from .coordinator import STOP_WINDOW

        c = self.c
        async with c._lock:
            p = c.selected
            self._check(args, user, p)
            if p.vehicle in c._changing:
                raise ServiceValidationError(STALE)
            try:
                terms = await self._terms(p)
            except (CelloError, TimeoutError, OSError) as exc:
                raise ServiceValidationError(UNAVAILABLE) from exc
            self._check(args, user, p)
            expires = _now() + timedelta(seconds=STOP_WINDOW)
            self.pending = Approval(p, user, uuid4().hex, monotonic() + STOP_WINDOW, terms)
            return {
                "pending": True,
                "renewal_id": self.pending.reference,
                "expires_at": expires.isoformat(),
                "vehicle": p.vehicle,
                "session_id": p.id,
                "ends": p.end.isoformat(),
                "price": terms.price,
                "closes_at": terms.closes.isoformat(),
                "max_minutes": terms.minutes,
            }

    async def confirm(self, args: dict, user: str) -> dict:
        """Consume consent before yielding. Use the same lock order as automatic parking."""
        c, approval = self.c, self.pending
        if not approval or not user or user != approval.user or args.get("renewal_id") != approval.reference:
            raise ServiceValidationError(STALE)
        self.pending = None
        p = approval.parking
        self._check(args, user, p)
        car = p.vehicle
        auto = c.auto.for_vehicle(car)
        if car in c._changing or auto._lock.locked() or monotonic() >= approval.deadline:
            raise ServiceValidationError(STALE)
        async with auto._lock:
            return await self._renew(approval)

    async def from_phone(
        self,
        p: Parking,
        owner: str,
        price: float,
        closes: datetime,
        minutes: int,
        *,
        guard: Callable[[Parking], bool],
    ) -> dict:
        """Only the renewal controller can dispatch a claimed, positively approved phone decision."""
        auto = self.c.auto.for_vehicle(p.vehicle)
        state = auto.state
        if (
            not auto._lock.locked()
            or auto.status != "checking"
            or not state.get("nonce")
            or state.get("restart_approved") != state["nonce"]
            or state.get("restart_max") != minutes
            or state.get("key") != _key(p)
            or state.get("owner") != owner
            or state.get("price") != price
            or state.get("closes_at") != closes.isoformat()
        ):
            raise ServiceValidationError(STALE)
        if self.pending and self.pending.parking.vehicle == p.vehicle:
            self.pending = None
        approval = Approval(p, owner, state["nonce"], monotonic() + 60, Terms(price, minutes, closes))
        return await self._renew(approval, guard)

    async def _renew(self, approval: Approval, guard: Callable[[Parking], bool] | None = None) -> dict:
        c, p, user = self.c, approval.parking, approval.user
        car = p.vehicle
        if car in c._changing:
            raise ServiceValidationError(STALE)
        c._changing.add(car)
        try:
            async with c._lock:
                if not guard and c.vehicle != car:
                    raise ServiceValidationError(STALE)
                self._check_session(user, p)
                if car not in await c.client.vehicles() or await self._terms(p) != approval.terms:
                    raise ServiceValidationError(UNAVAILABLE)
                await c.preferences.enforce(car, c.data, p.city_id, p.zone_id)
                live, app = await asyncio.gather(c.client.active(), c.client.app_active())
                for rows in (live, app):
                    matched = [r for r in rows if r.vehicle == car]
                    if (
                        len(matched) != 1
                        or _key(matched[0]) != _key(p)
                        or not matched[0].minutes
                        or abs((_now() - matched[0].server_time).total_seconds()) > 90
                    ):
                        raise ServiceValidationError(STALE)
                self._check_session(user, p)
                if monotonic() >= approval.deadline or (guard and not guard(matched[0])):
                    raise ServiceValidationError(STALE)
                return await self._execute(approval, "renewal" if guard else None)
        except AuthError as exc:
            await c.journal.failed(auth=True)
            c.entry.async_start_reauth(c.hass)
            raise HomeAssistantError("יש להתחבר מחדש ל־Cello ולבדוק את מצב החניה.") from exc
        except (CelloError, OSError, TimeoutError) as exc:
            raise HomeAssistantError(UNAVAILABLE) from exc
        finally:
            c._changing.discard(car)

    async def _execute(self, approval: Approval, source: str | None) -> dict:
        from .coordinator import ExtensionNotVerified, TariffNotVerified

        c, old, terms = self.c, approval.parking, approval.terms
        car, city, zone = old.vehicle, old.city_id, old.zone_id
        # Only the outer operation emits a final result. No automatic retries or offer acceptance.
        c._result("extend_parking", car, "checking")
        stage = "stop_unknown"
        try:
            c._cooldown[car] = monotonic() + 60
            await c._send_and_verify("stop_parking", car, city, zone, old, None, None, None)
            c.journal.record("stop_parking_verified")
            stage = "restart_unknown"
            if _now() >= terms.closes or c.hass.state is CoreState.stopping:
                raise ServiceValidationError(STALE)
            c.fleet.authorize(car, approval.user)
            c._cooldown[car] = monotonic() + 60
            result = await c._send_and_verify(
                "start_parking",
                car,
                city,
                zone,
                None,
                None,
                None,
                (terms.closes, terms.price, old.tariff_id),
                replacement=old,
            )
        except (Exception, asyncio.CancelledError) as exc:
            issue = ExtensionNotVerified("restart_tariff" if isinstance(exc, TariffNotVerified) else stage)
            await c._finish_action("extend_parking", car, "unverified", source, approval.user, issue)
            if isinstance(exc, (asyncio.CancelledError, AuthError)):
                raise
            raise issue from exc
        c.journal.record("start_parking_verified")
        await c._finish_action("extend_parking", car, "verified", source, approval.user)
        auto = c.auto.for_vehicle(car)
        auto._follow_up = None
        # Ancillary failures must not turn verified payment into an invitation to retry.
        if auto.state.get("plan_key") == _key(old)[:5]:
            try:
                new = next(row for row in c.data if row.vehicle == car)
                await auto._save({**auto.state, "plan_key": _key(new)[:5]})
            except (HomeAssistantError, OSError, TimeoutError) as exc:
                _LOGGER.warning("Unable to update renewal plan after parking (%s)", type(exc).__name__)
        try:
            await c.journal.connected(c.data)
            await c.stats.update(c.client, c.data, c.city_id, c.zone_id, c.schedules)
        except (CelloError, HomeAssistantError, OSError, TimeoutError) as exc:
            _LOGGER.warning("Unable to refresh verified renewal history (%s)", type(exc).__name__)
        c.async_update_listeners()
        return result
