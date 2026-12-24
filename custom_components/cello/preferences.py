"""Account favorites and per-vehicle spending preferences. No remote writes."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store

from .api import CelloError, Parking
from .history_report import check_budget

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

_LOGGER = logging.getLogger(__name__)
_STORAGE_ERROR = "לא ניתן לאמת את מגבלות ההוצאה. יש לבדוק את אחסון ההעדפות לפני הפעלה או הארכה."
_ERRORS = (HomeAssistantError, OSError, ValueError, TypeError, KeyError, NotImplementedError)
type Limits = dict[str, tuple[float, float]]
type Place = tuple[int, int]


class SpendingBlocked(ServiceValidationError):
    """A spending check prevented the request before Cello was asked to charge."""


def _has_storage(path: str) -> bool:
    """HA can return None after quarantining a corrupt file. Do not silently drop all limits."""
    directory, key = os.path.split(path)
    try:
        with os.scandir(directory) as entries:
            return any(item.name == key or item.name.startswith(key + ".corrupt.") for item in entries)
    except FileNotFoundError:
        return False


def _cap(value: object) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 99999.99 or round(value, 2) != value:
        raise ServiceValidationError("יש לבחור סכום בין 0 ל־99,999.99 ₪ עם עד שתי ספרות אחרי הנקודה.")
    return float(value) if value else 0


def _place(city: object, zone: object) -> Place:
    if type(city) is not int or type(zone) is not int or city < 0 or zone < 0:
        raise ServiceValidationError("יש לבחור עיר ואזור תקינים.")
    return city, zone


def _decode(data: dict) -> tuple[Limits, list[Place]]:
    """Validate every stored limit, including those for vehicles currently absent from the catalog."""
    if not isinstance(data, dict) or not isinstance(data.get("limits"), dict):
        raise ValueError
    limits = {}
    for vehicle, values in data["limits"].items():
        if not isinstance(vehicle, str) or vehicle.strip() != vehicle or not vehicle:
            raise ValueError
        if not isinstance(values, dict) or set(values) != {"daily", "monthly"}:
            raise ValueError
        limits[vehicle] = (_cap(values["daily"]), _cap(values["monthly"]))
    favorites = []
    if isinstance(data.get("favorites"), list):
        for pair in data["favorites"]:
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            try:
                place = _place(*pair)
            except ServiceValidationError:
                continue
            if place not in favorites:
                favorites.append(place)
    return limits, favorites


class Preferences:
    """Use the coordinator lock shared with parking preflight and execution."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self._store = None
        self._limits: Limits = {}
        self._favorites: list[Place] = []
        self._failed = False

    async def load(self) -> None:
        self._failed = True
        self._store = Store(
            self.c.hass, 1, f"cello.preferences.{self.c.entry.entry_id}", private=True, atomic_writes=True
        )
        try:
            data = await self._store.async_load()
            if data is None:
                if await self.c.hass.async_add_executor_job(_has_storage, self._store.path):
                    raise ValueError
                data = {"limits": {}, "favorites": []}
            self._limits, self._favorites = _decode(data)
        except _ERRORS:
            _LOGGER.error("Could not verify Cello preferences. Starts and extensions are blocked")
            return
        self._failed = False

    async def _save(self, limits: Limits, favorites: list[Place]) -> None:
        data = {
            "limits": {key: {"daily": d, "monthly": m} for key, (d, m) in limits.items()},
            "favorites": [list(place) for place in favorites],
        }
        # Certain Store write failures are logged without raising. Confirm the new values on disk.
        self._failed = True
        try:
            await self._store.async_save(data)
            if _decode(await self._store.async_load()) != (limits, favorites):
                raise ValueError
        except _ERRORS as exc:
            raise HomeAssistantError(_STORAGE_ERROR) from exc
        self._limits, self._favorites = limits, favorites
        self._failed = False

    def _read(self, vehicle: str) -> dict:
        daily, monthly = self._limits.get(vehicle, (0, 0))
        favorites = []
        for city, zone in self._favorites:
            name, zones = self.c.locations.get(city, ("", {}))
            # Keep missing IDs on disk through temporary catalog changes. Never reuse out-of-date labels.
            if name and zone in zones:
                favorites.append({"city_id": city, "zone_id": zone, "city": name, "zone": zones[zone]})
        return {"favorites": favorites, "daily": daily, "monthly": monthly}

    async def action(self, call: ServiceCall) -> dict:
        """The service dispatcher checks the signed-in administrator before routing here."""
        async with self.c._lock:
            if self._failed or self._store is None:
                raise HomeAssistantError(_STORAGE_ERROR)
            vehicle = call.data.get("vehicle")
            if not isinstance(vehicle, str) or vehicle not in self.c.vehicle_choices:
                raise ServiceValidationError("יש לבחור רכב בחשבון Cello.")
            if call.service == "set_limits":
                if call.data.get("confirm") is not True:
                    raise ServiceValidationError("יש לאשר את שינוי המגבלות.")
                caps = _cap(call.data.get("daily")), _cap(call.data.get("monthly"))
                if caps != self._limits.get(vehicle, (0, 0)):
                    limits = self._limits.copy()
                    if any(caps):
                        limits[vehicle] = caps
                    else:
                        limits.pop(vehicle)
                    await self._save(limits, self._favorites)
                    self.c.journal.record("limits_changed")
            elif call.service in ("save_favorite", "remove_favorite"):
                place = _place(call.data.get("city_id"), call.data.get("zone_id"))
                city, zone = place
                favorites = self._favorites.copy()
                if call.service == "remove_favorite" and place in favorites:
                    favorites.remove(place)
                elif zone not in self.c.locations.get(city, ("", {}))[1]:
                    raise ServiceValidationError("המיקום אינו זמין כעת ב־Cello.")
                elif call.service == "save_favorite" and place not in favorites:
                    favorites.append(place)
                if favorites != self._favorites:
                    await self._save(self._limits, favorites)
            elif call.service != "preferences":
                raise ServiceValidationError("פעולה לא מוכרת בהעדפות החניה.")
            return self._read(vehicle)

    async def enforce(self, vehicle: str, sessions: list[Parking], city: int, zone: int) -> None:
        """Called under the coordinator lock only before paid starts or extensions."""
        try:
            if self._failed:
                raise CelloError(_STORAGE_ERROR)
            daily, monthly = self._limits.get(vehicle, (0, 0))
            if daily or monthly:
                await check_budget(
                    self.c.client, vehicle, sessions, city, zone, daily=daily or None, monthly=monthly or None
                )
        except CelloError:
            self.c.journal.record("cap_blocked")
            raise
