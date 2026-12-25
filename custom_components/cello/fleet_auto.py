"""One renewal controller per vehicle, with shared HA subscriptions and atomic storage."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .automatic import (
    BAD_STORAGE,
    NEXT,
    PENDING,
    STORE_ERRORS,
    ApprovalStorageError,
    AutoParking,
    load_approvals,
    save_approvals,
)

if TYPE_CHECKING:
    from .api import Parking
    from .coordinator import CelloCoordinator


def _decode(saved: dict) -> dict[str, dict]:
    """Validate every binding before installing any timers, including legacy 0.6 profiles."""
    if not saved:
        return {}
    if "vehicle" in saved and "profiles" not in saved:
        profiles = {saved["vehicle"]: saved}
    elif set(saved) == {"profiles"} and isinstance(saved["profiles"], dict):
        profiles = saved["profiles"]
    else:
        raise ValueError
    nonces = set()
    for car, p in profiles.items():
        if not isinstance(p, dict) or p.get("vehicle") != car:
            raise ValueError
        if not all(isinstance(v, str) and v.strip() for v in (car, p["owner"], p["phone"])):
            raise ValueError
        status = p["status"]
        if status not in (
            *NEXT,
            *PENDING,
            "monitoring",
            "final",
            "checking",
            "skipped",
            "blocked",
            "reminded",
        ):
            raise ValueError
        for field, size in (("key", 7), ("plan_key", 5)):
            if field in p:
                key = p[field]
                if not isinstance(key, list) or len(key) != size or key[1] != car:
                    raise ValueError
        if ("plan_key" in p) != ("plan_auto_extend" in p) or type(
            p.get("plan_auto_extend", False)
        ) is not bool:
            raise ValueError
        if "pending_skip" in p:
            city, zone, requested = p["pending_skip"]
            if type(city) is not int or type(zone) is not int or not datetime.fromisoformat(requested).tzinfo:
                raise ValueError
        for key in ("ends", "closes_at", "extends_at", "tomorrow_at", "prompt_at"):
            if p.get(key) is not None and not datetime.fromisoformat(p[key]).tzinfo:
                raise ValueError
        if status in (*PENDING, *NEXT, "final") and (
            not p.get("nonce")
            or not p.get("key")
            or not p.get("closes_at")
            or p["key"][2:4] != [p["city"], p["zone"]]
            or p["key"][5] != p["ends"]
        ):
            raise ValueError
        if status in PENDING and not p.get("extends_at"):
            raise ValueError
        if status in NEXT and not p.get("tomorrow_at"):
            raise ValueError
        if nonce := p.get("nonce"):
            if not isinstance(nonce, str) or nonce in nonces:
                raise ValueError
            nonces.add(nonce)
    return profiles


class FleetAuto:
    """Keep timers and approvals tied to a vehicle even when the dashboard selection changes."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self.hass, self.entry = coordinator.hass, coordinator.entry
        self._autos: dict[str, AutoParking] = {}
        self._started = False
        self._failed = False
        self._stored: dict = {}
        self._storage_lock = asyncio.Lock()
        self.dispatch = asyncio.Lock()
        # An unselected dashboard has no active switch or buttons. Calendar lookup is still available.
        self._idle = AutoParking(coordinator)

    def for_vehicle(self, vehicle: str) -> AutoParking:
        if not isinstance(vehicle, str) or not vehicle:
            raise ServiceValidationError("יש לבחור רכב.")
        if vehicle not in self._autos:
            self._autos[vehicle] = AutoParking(self.c, vehicle=vehicle, fleet=self)
        return self._autos[vehicle]

    @property
    def selected(self) -> AutoParking:
        vehicle = self.c.vehicle
        if not vehicle and len(self.c.vehicles) == 1:
            vehicle = self.c.vehicles[0]
        if not vehicle and not self.c.vehicles and len(self._autos) == 1:
            return next(iter(self._autos.values()))
        return self.for_vehicle(vehicle) if vehicle else self._idle

    @property
    def states(self) -> list[dict]:
        """Internal bindings for outage alerts. Never expose these to the frontend."""
        return [auto.state for auto in self._autos.values() if auto.enabled]

    @property
    def profiles(self) -> dict[str, dict]:
        """Expose only display fields. Owner, phone and single-use responses stay private."""
        vehicles = set(self.c.vehicle_choices) | {s["vehicle"] for s in self.states}
        return {
            car: {
                "enabled": auto.enabled,
                "status": auto.status,
                "can_skip": auto.can_skip,
                **auto.attributes,
            }
            for car in sorted(vehicles)
            for auto in (self.for_vehicle(car),)
        }

    @property
    def state(self) -> dict:
        return self.selected.state

    @state.setter
    def state(self, value: dict) -> None:
        """Restore the single-vehicle format using its persisted vehicle, never the UI selection."""
        auto = self.for_vehicle(value["vehicle"]) if value else self.selected
        auto.state = value

    @property
    def enabled(self) -> bool:
        return self.selected.enabled

    @property
    def status(self) -> str:
        return self.selected.status

    @property
    def attributes(self) -> dict:
        return self.selected.attributes

    @property
    def can_skip(self) -> bool:
        return self.selected.can_skip

    def manages(self, vehicle: str, parking: Parking | None = None) -> bool:
        return not self._failed and vehicle in self._autos and self._autos[vehicle].manages(vehicle, parking)

    async def _calendar(self, day: date) -> frozenset[date]:
        return await self._idle._calendar(day)

    async def enable(self, user_id: str) -> None:
        await self.for_vehicle(self.c.vehicle).enable(user_id)

    async def disable(self, user_id: str) -> None:
        await self.for_vehicle(self.c.vehicle).disable(user_id)

    async def respond(self, choice: str, user_id: str, nonce: str | None = None) -> None:
        await self.for_vehicle(self.c.vehicle).respond(choice, user_id, nonce)

    async def load(self) -> None:
        self._store = Store(
            self.hass, 1, f"cello.renewal.{self.entry.entry_id}", private=True, atomic_writes=True
        )
        try:
            self._stored = await load_approvals(self.hass, self._store)
            # Read legacy data without touching the disk or issuing a new prompt. Migrate on next change.
            for profile in _decode(self._stored).values():
                self.state = profile
        except STORE_ERRORS as err:
            raise ApprovalStorageError(BAD_STORAGE) from err

    async def save(self, vehicle: str, state: dict) -> None:
        if state and state.get("vehicle") != vehicle:
            raise HomeAssistantError("פרטי הרכב בהגדרות ההארכה אינם תואמים.")
        async with self._storage_lock:
            if self._failed:
                raise ApprovalStorageError(BAD_STORAGE)
            profiles = {car: auto.state for car, auto in self._autos.items() if auto.enabled}
            if state:
                profiles[vehicle] = state
            else:
                profiles.pop(vehicle, None)
            data = {"profiles": profiles}
            try:
                await save_approvals(self.hass, self._store, data, self._stored)
            except STORE_ERRORS as err:
                self._failed = True
                self.close()
                persistent_notification.async_create(
                    self.hass, BAD_STORAGE, "Cello · ההארכות הושהו", f"cello_storage_{self.entry.entry_id}"
                )
                self.c.async_update_listeners()
                raise ApprovalStorageError(BAD_STORAGE) from err
            self._stored = data
            self._autos[vehicle].state = state

    def setup(self) -> None:
        self.entry.async_on_unload(self.close)
        self.entry.async_on_unload(self.hass.bus.async_listen("mobile_app_notification_action", self.mobile))
        self.entry.async_on_unload(self.c.async_add_listener(self.queue))
        self.entry.async_on_unload(async_at_started(self.hass, self._start))

    @callback
    def _start(self, hass) -> None:
        if self._failed:
            return
        self._started = True
        for auto in tuple(self._autos.values()):
            auto._start(hass)

    @callback
    def close(self) -> None:
        self._started = False
        for auto in self._autos.values():
            auto.close()

    @callback
    def queue(self) -> None:
        for auto in tuple(self._autos.values()):
            auto.queue()

    async def mobile(self, event) -> None:
        action = event.data.get("action")
        if not isinstance(action, str):
            return
        # Do not wait for a different car's lock before processing a veto.
        for auto in self._autos.values():
            if (nonce := auto.state.get("nonce")) and action.startswith(f"CELLO_{nonce}_"):
                await auto.mobile(event)
                return
