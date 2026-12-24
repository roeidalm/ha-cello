"""Track all sessions and keep the user's next destination separate from live parking."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from time import monotonic

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthError, CelloClient, CelloError, ConfirmationNeeded, Locations, Parking
from .const import DEFAULT_WARNING, DOMAIN, POLL_SECONDS

_LOGGER = logging.getLogger(__name__)
type CelloEntry = ConfigEntry[CelloCoordinator]


class CelloCoordinator(DataUpdateCoordinator[list[Parking]]):
    """Poll once per account, serialize changes and verify them without automatic retries."""

    def __init__(self, hass: HomeAssistant, entry: CelloEntry, client: CelloClient) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(seconds=POLL_SECONDS)
        )
        self.entry = entry
        self.client = client
        self.vehicles: list[str] = []
        self.locations: Locations = {}
        self.vehicle: str | None = None
        self.city_id: int | None = None
        self.zone_id: int | None = None
        self.schedules: list[dict] | None = None
        self._destination_chosen = False
        self._catalog_at = self._tariff_at = 0.0
        self._lock = asyncio.Lock()
        self._warned: dict[int, str] = {}
        self._pending: tuple[tuple, float, str | int] | None = None
        self._changing = False
        self._completed: dict[tuple[str, str], float] = {}
        self._cooldown: dict[str, float] = {}

    @property
    def selected(self) -> Parking | None:
        return next((p for p in self.data or [] if p.vehicle == self.vehicle), None)

    @property
    def warning(self) -> int:
        return self.entry.options.get("warning_minutes", DEFAULT_WARNING)

    @property
    def zones(self) -> dict[int, str]:
        return self.locations[self.city_id][1] if self.city_id in self.locations else {}

    def location_name(self, parking: Parking) -> str:
        city = self.locations.get(parking.city_id, (str(parking.city_id), {}))[0]
        return f"{city} · {parking.zone or parking.zone_id}"

    def _notification(self, parking_id: int) -> str:
        return f"cello_{self.entry.entry_id}_{parking_id}"

    @callback
    def dismiss(self) -> None:
        for parking_id in self._warned:
            persistent_notification.async_dismiss(self.hass, self._notification(parking_id))
        self._warned.clear()

    @callback
    def update_warnings(self, sessions: list[Parking]) -> None:
        nearing = {p.id: p.end.isoformat() for p in sessions if 0 < p.minutes <= self.warning}
        for pid, end in self._warned.items():
            if nearing.get(pid) != end:
                persistent_notification.async_dismiss(self.hass, self._notification(pid))
        for p in sessions:
            if p.id not in nearing or self._warned.get(p.id) == nearing[p.id]:
                continue
            persistent_notification.async_create(
                self.hass,
                f"החניה לרכב {p.vehicle} ב{self.location_name(p)} תסתיים בשעה {p.end:%H:%M}. "
                "יש לבדוק אם אפשר להאריך את החניה.",
                "Cello · החניה עומדת להסתיים",
                self._notification(p.id),
            )
            self.hass.bus.async_fire(
                "cello_expiring_soon",
                {
                    "config_entry_id": self.entry.entry_id,
                    **p.summary(),
                },
            )
        self._warned = nearing

    async def _tariffs(self, force: bool = False) -> None:
        if self.city_id is None or self.zone_id is None:
            self.schedules = None
            return
        if not force and self.schedules is not None and monotonic() - self._tariff_at < 3600:
            return
        try:
            self.schedules = await self.client.tariffs(self.city_id, self.zone_id)
        except AuthError:
            raise
        except CelloError:
            # Losing rate data must never disable the live expiry warning.
            self.schedules = None
        self._tariff_at = monotonic()

    async def _async_update_data(self) -> list[Parking]:
        async with self._lock:
            try:
                sessions = await self.client.active()
                initial = not self.locations
                if initial or monotonic() - self._catalog_at > 6 * 3600:
                    try:
                        vehicles = await self.client.vehicles()
                        locations = await self.client.locations()
                    except AuthError:
                        raise
                    except CelloError:
                        if initial:
                            raise
                    else:
                        self.vehicles, self.locations = vehicles, locations
                        self._catalog_at = monotonic()
                if self.vehicle not in self.vehicles and not any(p.vehicle == self.vehicle for p in sessions):
                    self.vehicle = (
                        sessions[0].vehicle
                        if sessions
                        else (self.vehicles[0] if len(self.vehicles) == 1 else None)
                    )
                selected = next((s for s in sessions if s.vehicle == self.vehicle), None)
                if selected and not self._destination_chosen:
                    self._follow_parking(selected)
                if self.city_id not in self.locations:
                    self.city_id = None
                if self.zone_id not in self.zones:
                    self.zone_id = None
                self.update_warnings(sessions)
                await self._tariffs()
                return sessions
            except AuthError as err:
                raise ConfigEntryAuthFailed from err
            except CelloError as err:
                raise UpdateFailed(str(err)) from err

    async def refresh(self) -> None:
        self._catalog_at = self._tariff_at = float("-inf")
        await self.async_refresh()
        if not self.last_update_success:
            raise HomeAssistantError("Unable to refresh Cello")

    def _follow_parking(self, parking: Parking) -> None:
        if (self.city_id, self.zone_id) != (parking.city_id, parking.zone_id):
            self.city_id, self.zone_id = parking.city_id, parking.zone_id
            self.schedules = None

    async def choose(self, kind: str, value: str | int) -> None:
        async with self._lock:
            if kind == "vehicle" and value in self.vehicle_choices:
                self.vehicle = str(value)
                if self.selected and not self._destination_chosen:
                    self._follow_parking(self.selected)
            elif kind == "city" and value in self.locations:
                self.city_id = int(value)
                self.zone_id = next(iter(self.zones)) if len(self.zones) == 1 else None
            elif kind == "zone" and value in self.zones:
                self.zone_id = int(value)
            else:
                raise ServiceValidationError("Invalid Cello selection")
            if kind != "vehicle":
                self._destination_chosen = True
                self.schedules = None
            if self.schedules is None:
                try:
                    await self._tariffs(force=True)
                except AuthError as err:
                    self.entry.async_start_reauth(self.hass)
                    raise HomeAssistantError("Sign in to Cello again") from err
                finally:
                    self.async_update_listeners()
            else:
                self.async_update_listeners()

    @property
    def vehicle_choices(self) -> list[str]:
        return sorted(set(self.vehicles) | {s.vehicle for s in self.data or []})

    async def change(self, action: str, args: dict) -> dict:
        """Reject duplicate, ambiguous, stale and unconfirmed actions."""
        if args.get("confirm") is not True:
            raise ServiceValidationError("Set confirm to true to authorize this parking action")
        if self._changing:
            raise ServiceValidationError("A parking action is already in progress")
        vehicle = args.get("vehicle", self.vehicle)
        city = args.get("city_id", self.city_id)
        zone = args.get("zone_id", self.zone_id)
        if ("zone_id" in args) != ("city_id" in args):
            raise ServiceValidationError("Supply both city_id and zone_id")
        if not vehicle or vehicle not in self.vehicle_choices:
            raise ServiceValidationError("Choose a registered vehicle")
        shown = [p for p in self.data or [] if p.vehicle == vehicle]
        self._changing = True
        try:
            async with self._lock:
                return await self._change_locked(action, args, vehicle, city, zone, shown)
        except AuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError("Sign in to Cello again") from err
        except CelloError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            self._changing = False

    async def _change_locked(self, action, args, vehicle, city, zone, shown) -> dict:
        if monotonic() < max(self._cooldown.get(vehicle, 0), self._completed.get((action, vehicle), 0)):
            raise ServiceValidationError("Recent parking request. Check the refreshed state before retrying")
        sessions = await self.client.active()
        self.async_set_updated_data(sessions)
        self.update_warnings(sessions)
        matches = [p for p in sessions if p.vehicle == vehicle]
        if action == "start_parking":
            if matches or shown:
                raise ServiceValidationError("Vehicle already parked or state changed")
            if (
                vehicle not in self.vehicles
                or city not in self.locations
                or zone not in self.locations[city][1]
            ):
                raise ServiceValidationError("Choose a valid vehicle, city and zone")
            before = None
        else:
            if len(matches) != 1 or len(shown) != 1:
                raise ServiceValidationError("Exactly one active session must be visible for this vehicle")
            before = matches[0]
            if (shown[0].id, shown[0].end, shown[0].city_id, shown[0].zone_id) != (
                before.id,
                before.end,
                before.city_id,
                before.zone_id,
            ) or before.minutes == 0:
                raise ServiceValidationError("Parking changed or expired. Review the updated state")
            if args.get("session_id", before.id) != before.id:
                raise ServiceValidationError("The requested parking session has changed")
            city, zone = before.city_id, before.zone_id

        identity = (
            action,
            vehicle,
            city,
            zone,
            before.id if before else None,
            before.end if before else None,
        )
        code = None
        if args.get("accept_confirmation"):
            if not self._pending or self._pending[0] != identity or self._pending[1] < monotonic():
                raise ServiceValidationError("No matching pending Cello confirmation")
            code = self._pending[2]
        self._pending = None
        self._cooldown[vehicle] = monotonic() + 60
        error = None
        try:
            await self.client.change(action, vehicle, city, zone, before, code)
        except ConfirmationNeeded as err:
            self._pending = (identity, monotonic() + 90, err.code)
            self._cooldown.pop(vehicle, None)
            raise ServiceValidationError(
                f"{err} — Review this Cello message. To accept, resubmit the same action "
                "with accept_confirmation enabled within 90 seconds."
            ) from None
        except AuthError:
            raise
        except CelloError as err:
            error = err
        try:
            after = await self.client.active()
        except CelloError as err:
            self.async_set_update_error(UpdateFailed("Could not verify parking"))
            if isinstance(err, AuthError):
                raise
            raise HomeAssistantError("Parking result unknown. Check Cello before retrying") from None
        self.async_set_updated_data(after)
        self.update_warnings(after)
        current = [p for p in after if p.vehicle == vehicle]
        if action == "stop_parking":
            verified = not current
        else:
            verified = (
                len(current) == 1
                and current[0].city_id == city
                and current[0].zone_id == zone
                and current[0].minutes > 0
                and (not before or current[0].end > before.end)
            )
        if not verified:
            reason = str(error) if error else "Cello has not confirmed the new state"
            raise HomeAssistantError(f"{reason}. Check parking before retrying")
        self._cooldown.pop(vehicle, None)
        self._completed[(action, vehicle)] = monotonic() + 60
        return {"verified": True, "vehicle": vehicle, "parking": current[0].summary() if current else None}
