"""Short-lived, personal approvals for a single Cello lot or toll operation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import voluptuous as vol
from homeassistant.core import CoreState, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from . import lot_payment, lot_subscriptions, toll_actions
from .api import AuthError, CelloError
from .checkout_models import Offer
from .vehicles_api import _snapshot, normalize_vehicle

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

_PROVIDERS = {"payment": lot_payment, "subscriptions": lot_subscriptions, "tolls": toll_actions}
_REVIEW_SECONDS = 90
_ID = vol.All(str, vol.Match(r"^[0-9a-f]{32}\Z"))
_CAR = {vol.Required("vehicle"): str}
_APPROVAL = {**_CAR, vol.Required("checkout_id"): _ID}
CHECKOUT_SERVICES = {
    "checkout_options": {
        **_CAR,
        vol.Required("section"): vol.In(tuple(_PROVIDERS)),
        vol.Optional("query"): vol.All(str, vol.Length(min=2, max=64)),
    },
    "request_checkout": {**_CAR, vol.Required("option_id"): _ID},
    "cancel_checkout": _APPROVAL,
    "confirm_checkout": {
        **_APPROVAL,
        vol.Required("confirm"): vol.All(bool, vol.IsTrue()),
        vol.Required("accept_terms"): vol.All(bool, vol.IsTrue()),
        vol.Optional("accept_renewal"): vol.All(bool, vol.IsTrue()),
    },
}
_STALE = "הבחירה פגה או שהפרטים השתנו. פתחו מחדש את פרטי השירות."
_BUSY = "כבר נשלחה בקשה לשירות זה. יש לרענן את המצב ב־Cello לפני פעולה נוספת."
_UNCERTAIN = "ייתכן שהבקשה ממתינה לאישור. יש לבדוק ב־Cello לפני פעולה נוספת."
_SUCCESS = {
    "payment": "אישור התשלום נקלט והחניה פעילה ב־Cello. סכום החיוב ייקבע ביציאה.",
    "subscriptions": "השינוי אומת ברשימת מנויי החניונים של Cello.",
    "tolls": "הרישום המעודכן אומת ברשימת רכבי האגרה. בדקו את מועד התחולה מול Cello.",
}


@dataclass(frozen=True, slots=True, repr=False)
class _Selection:
    vehicle: str
    section: str
    query: str
    offer: Offer
    deadline: float
    ticket: str | None = field(default=None, repr=False)

    @property
    def cars(self) -> tuple[str, ...]:
        return self.offer.payload.get("vehicles", (self.vehicle,))


class Checkout:
    """Never accept an endpoint, price, plan ID or other provider payload from a service call."""

    def __init__(self, coordinator: CelloCoordinator) -> None:
        self.c = coordinator
        self._options: dict[str, dict[str, _Selection]] = {}
        self._reviews: dict[str, tuple[str, _Selection]] = {}
        self._cooldown: dict[tuple[str, str], float] = {}
        self._tickets: dict[bytes, float] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def clear(self) -> None:
        self._closed = True
        self._options.clear()
        self._reviews.clear()
        self._tickets.clear()

    def _available(self, owner: str, vehicle: str) -> None:
        if (
            self._closed
            or self.c.hass.state is CoreState.stopping
            or not self.c.last_update_success
            or vehicle not in self.c.vehicles
            or vehicle != normalize_vehicle(vehicle)
        ):
            raise ServiceValidationError(_STALE)
        self.c.fleet.authorize(vehicle, owner)

    def _check(self, owner: str, target: _Selection) -> None:
        if target.vehicle not in target.cars or monotonic() >= target.deadline:
            raise ServiceValidationError(_STALE)
        if target.ticket and self._tickets.get(sha256(target.ticket.encode()).digest(), 0) > monotonic():
            raise ServiceValidationError(_BUSY)
        for car in target.cars:
            self._available(owner, car)
            if car in self.c._changing or self._cooldown.get((target.section, car), 0) > monotonic():
                raise ServiceValidationError(_BUSY)

    async def _revalidate(self, owner: str, target: _Selection) -> None:
        self._check(owner, target)
        provider = _PROVIDERS[target.section]
        current = await provider.options(self.c.client, target.vehicle, target.query)
        offers = [offer for item in current for offer in item.offers]
        if offers.count(target.offer) != 1:
            raise ServiceValidationError(_STALE)
        catalog, vehicles = _snapshot(await self.c.client._request("Car", fresh=True))
        involved = set(target.cars)
        if not involved.issubset(vehicles) or any(
            row["vehicle"] in involved or row.get("replacing_vehicle") in involved
            for row in catalog["pending"]
        ):
            raise ServiceValidationError(_STALE)
        user = await self.c.hass.auth.async_get_user(owner)
        if not user or not user.is_active or not user.is_admin:
            raise ServiceValidationError(_STALE)
        self._check(owner, target)

    async def _list(self, owner: str, vehicle: str, section: str, query: str) -> dict:
        self._options.pop(owner, None)
        self._reviews.pop(owner, None)
        if query and (len(query.strip()) < 2 or not query.isprintable()):
            raise ServiceValidationError("יש לבחור שם חניון או כתובת.")
        items = await _PROVIDERS[section].options(self.c.client, vehicle, query)
        choices: dict[str, _Selection] = {}
        public = []
        for item in items:
            offers = []
            detail = item.detail
            for offer in item.offers:
                choice = _Selection(vehicle, section, query, offer, monotonic() + 300)
                try:
                    self._check(owner, choice)
                except ServiceValidationError as err:
                    detail = f"{item.detail} · {err}"
                    continue
                key = uuid4().hex
                choices[key] = choice
                offers.append({"option_id": key, **offer.public()})
            public.append({"title": item.title, "detail": detail, "offers": offers})
        self._options[owner] = choices
        return {"items": public}

    async def review_ticket(self, owner: str, vehicle: str, option_id: str, code: str) -> dict:
        """Receive a scan on a private WebSocket message, never via HA service events."""
        async with self._lock:
            if not owner or not lot_payment.valid_ticket(code):
                raise ServiceValidationError("לא ניתן לקרוא את קוד הכרטיס.")
            return await self._review(owner, vehicle, option_id, code)

    async def _review(
        self, owner: str, vehicle: str, option_id: str, code: str | None = None
    ) -> dict:
        choice = self._options.get(owner, {}).get(option_id)
        if not choice or choice.vehicle != vehicle or bool(choice.offer.ticket_type) != (code is not None):
            raise ServiceValidationError(_STALE)
        self._options.pop(owner)
        selected = replace(choice, ticket=code)
        await self._revalidate(owner, selected)
        key = uuid4().hex
        self._reviews[owner] = key, replace(selected, deadline=monotonic() + _REVIEW_SECONDS)
        # Retain only the review ID in the expiry callback, never the actual ticket.
        asyncio.get_running_loop().call_later(_REVIEW_SECONDS, self._expire, owner, key)
        return {
            "checkout_id": key,
            "expires_in": _REVIEW_SECONDS,
            "vehicle": vehicle,
            "section": selected.section,
            **choice.offer.public(),
            **({"ticket_suffix": code[-4:] if len(code) >= 8 else code[-2:]} if code else {}),
        }

    def _expire(self, owner: str, key: str) -> None:
        if (review := self._reviews.get(owner)) and review[0] == key:
            self._reviews.pop(owner)

    def _forget_ticket(self, digest: bytes, deadline: float) -> None:
        if self._tickets.get(digest) == deadline:
            self._tickets.pop(digest)

    async def _submit(self, owner: str, target: _Selection) -> dict:
        await self._revalidate(owner, target)
        c = self.c
        # No await between the final checks, reservation and dispatch. A second admin's
        # still-open review cannot submit the same operation after this one.
        for car in target.cars:
            self._cooldown[target.section, car] = monotonic() + 300
        c._changing.update(target.cars)
        verified = False
        try:
            provider = _PROVIDERS[target.section]
            if target.ticket is not None:
                digest = sha256(target.ticket.encode()).digest()
                deadline = self._tickets[digest] = monotonic() + 300
                asyncio.get_running_loop().call_later(300, self._forget_ticket, digest, deadline)
                verified = await lot_payment.execute(
                    c.client, target.vehicle, target.offer, ticket_code=target.ticket
                ) is True
            else:
                verified = await provider.execute(c.client, target.vehicle, target.offer) is True
        except AuthError:
            raise
        except (CelloError, OSError):
            pass
        finally:
            c._changing.difference_update(target.cars)
            c.journal.record(f"{target.section}_verified" if verified else "checkout_unknown")
        return {
            "vehicle": target.vehicle,
            "verified": verified,
            "message": _SUCCESS[target.section] if verified else _UNCERTAIN,
        }

    async def action(self, call: ServiceCall) -> dict:
        data = call.data
        vehicle, owner = data["vehicle"], call.context.user_id
        if not owner or call.context.parent_id:
            raise ServiceValidationError(_STALE)
        async with self._lock:
            if call.service == "cancel_checkout":
                self._consume(owner, vehicle, data["checkout_id"])
                return {"cancelled": True}
            self._available(owner, vehicle)
            if call.service == "checkout_options":
                return await self._list(owner, vehicle, data["section"], data.get("query", ""))
            if call.service == "request_checkout":
                return await self._review(owner, vehicle, data["option_id"])
            if (
                call.service != "confirm_checkout"
                or data.get("confirm") is not True
                or data.get("accept_terms") is not True
            ):
                raise ServiceValidationError(_STALE)
            choice = self._consume(owner, vehicle, data["checkout_id"])
            if choice.offer.auto_renewal != (data.get("accept_renewal") is True):
                raise ServiceValidationError("חידוש אוטומטי דורש אישור נפרד לחיובים עתידיים.")
            return await self._submit(owner, choice)

    def _consume(self, owner: str, vehicle: str, key: str) -> _Selection:
        review = self._reviews.get(owner)
        if not review or review[0] != key or review[1].vehicle != vehicle:
            raise ServiceValidationError(_STALE)
        del self._reviews[owner]
        return review[1]
