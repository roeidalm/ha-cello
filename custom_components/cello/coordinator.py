"""Track all sessions and keep the user's next destination separate from live parking."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ISRAEL,
    AuthError,
    CelloClient,
    CelloError,
    ConfirmationNeeded,
    ExtensionIssue,
    Locations,
    Parking,
)
from .availability import availability
from .checkout import Checkout
from .const import DEFAULT_WARNING, DOMAIN, POLL_SECONDS
from .fleet import Fleet
from .fleet_auto import FleetAuto
from .history import DailyStats
from .hours import rate_for_day, window
from .journal import EXTENSION_REASONS, TARIFF_WARNING, Journal
from .manual_renewal import ManualRenewal
from .planner import Planner
from .preferences import Preferences, SpendingBlocked
from .return_to_car import CarReturn
from .simulation import ParkingSimulation

_LOGGER = logging.getLogger(__name__)
type CelloEntry = ConfigEntry[CelloCoordinator]
type StartTerms = tuple[datetime, float, int]


STOP_WINDOW = 60
OFFER_WINDOW = 90
STALE_START = "שעות התשלום או התעריף השתנו או לא אומתו. יש לבדוק שוב את פרטי החניה לפני ההפעלה."


def _now() -> datetime:
    return datetime.now(ISRAEL)


class TariffNotVerified(HomeAssistantError):
    """An active session may exist despite a missing or conflicting rate."""

    event = "start_tariff_unverified"
    parking_reason = TARIFF_WARNING

    def __init__(self) -> None:
        super().__init__(TARIFF_WARNING)


class ExtensionNotVerified(HomeAssistantError):
    """Safe diagnostic for a submitted extension whose effect could not be confirmed."""

    def __init__(self, reason: str, code: int | None = None) -> None:
        self.event = f"extension_{reason}"
        self.parking_reason = EXTENSION_REASONS[reason]
        if code is not None:
            self.parking_reason += f" (קוד {code})"
        super().__init__(self.parking_reason + " יש לבדוק את החניה ב־Cello לפני ניסיון נוסף.")


def _start_terms(args: dict) -> StartTerms | None:
    if not {"expected_close", "expected_price", "expected_tariff"}.intersection(args):
        return None
    try:
        close = datetime.fromisoformat(args["expected_close"])
        price = args["expected_price"]
        tariff = args["expected_tariff"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ServiceValidationError(STALE_START) from exc
    if (
        close.tzinfo is None
        or type(price) not in (int, float)
        or not 0 < price < float("inf")
        or type(tariff) is not int
        or tariff < 0
    ):
        raise ServiceValidationError(STALE_START)
    return close, price, tariff


def _identity(p: Parking) -> tuple:
    """The session keys that must agree across refreshes and Cello views."""
    return p.id, p.vehicle, p.city_id, p.zone_id, p.start, p.end


@dataclass(frozen=True)
class StopRequest:
    parking: Parking
    user_id: str
    deadline: float
    expires_at: datetime
    mobile_check: Callable[[Parking], Awaitable[bool]] | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class Offer:
    """Private prompt, never stored in state or event data."""

    user_id: str
    action: str
    vehicle: str
    city: int
    zone: int
    before: Parking | None
    message: str
    code: str | int
    deadline: float
    expected: StartTerms | None = None
    reference: str = field(default_factory=lambda: uuid4().hex[:6].upper())


class CelloCoordinator(DataUpdateCoordinator[list[Parking]]):
    """Poll once per account, serialize changes and verify them without automatic retries."""

    def __init__(self, hass: HomeAssistant, entry: CelloEntry, client: CelloClient) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(seconds=POLL_SECONDS)
        )
        self.entry = entry
        self.client = client
        self.stats = DailyStats()
        self.fleet = Fleet(self)
        self.checkout = Checkout(self)
        self.renewal = ManualRenewal(self)
        self.auto = FleetAuto(self)
        self.planner = Planner(self)
        self.simulation = ParkingSimulation(self)
        self.car_return = CarReturn(self)
        self.journal = Journal(self)
        self.preferences = Preferences(self)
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
        self._offers: dict[str, Offer] = {}
        self._offer_timers: dict[str, Callable[[], None]] = {}
        self._offer_results: dict[str, dict] = {}
        self._reviewed: Offer | None = None
        self._changing: set[str] = set()
        self.stop_request: StopRequest | None = None
        self.last_result: dict = {}
        self._cancel_timer: Callable[[], None] | None = None
        self._completed: dict[tuple[str, str], float] = {}
        self._cooldown: dict[str, float] = {}
        self._verified_permits: dict[str, tuple] = {}

    @property
    def selected(self) -> Parking | None:
        return next((p for p in self.data or [] if p.vehicle == self.vehicle), None)

    def session_details(self, p: Parking) -> dict:
        rates = self.stats.rates(p)
        close = window(p, rates).closes
        price = next((r.get("HourPrice") for r in rates if r.get("ID") == p.tariff_id), None)
        return {
            **p.summary(),
            "location": self.location_name(p),
            "paid_until": close.isoformat() if close else None,
            "hourly_rate": price,
        }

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
        self.car_return.close()
        self.checkout.clear()
        self.renewal.pending = None
        self._clear_stop()
        for vehicle in tuple(self._offers):
            self._clear_offer(vehicle)
        for parking_id in self._warned:
            persistent_notification.async_dismiss(self.hass, self._notification(parking_id))
        self._warned.clear()

    @callback
    def update_warnings(self, sessions: list[Parking]) -> None:
        for offer in tuple(self._offers.values()):
            current = [p for p in sessions if p.vehicle == offer.vehicle]
            if (
                not self.has_offer(offer.vehicle)
                or [_identity(p) for p in current] != ([_identity(offer.before)] if offer.before else [])
                or (current and not current[0].minutes)
            ):
                self._clear_offer(offer.vehicle)
        if (pending := self.stop_request) and not any(
            _identity(p) == _identity(pending.parking) and p.minutes > 0 for p in sessions
        ):
            self._clear_stop()
        nearing = {
            p.id: p.end.isoformat()
            for p in sessions
            if 0 < p.minutes <= self.warning and not self.auto.manages(p.vehicle, p)
        }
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
                force = self._catalog_at == float("-inf")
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
                await self.stats.update(
                    self.client, sessions, self.city_id, self.zone_id, self.schedules, force=force
                )
                await self.journal.connected(sessions)
                return sessions
            except AuthError as err:
                await self.journal.failed(auth=True)
                raise ConfigEntryAuthFailed from err
            except (CelloError, OSError, TimeoutError) as err:
                await self.journal.failed()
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
            previous = self.vehicle, self.city_id, self.zone_id
            if kind == "vehicle" and value in self.vehicle_choices:
                if value != self.vehicle:
                    self.renewal.pending = None
                    self._clear_stop()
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
            if previous != (self.vehicle, self.city_id, self.zone_id):
                self._clear_offer(previous[0])
            if kind != "vehicle":
                self._destination_chosen = True
                self.schedules = None
            if self.schedules is None:
                try:
                    await self._tariffs(force=True)
                except AuthError as err:
                    await self.journal.failed(auth=True)
                    self.entry.async_start_reauth(self.hass)
                    raise HomeAssistantError("Sign in to Cello again") from err
                finally:
                    self.async_update_listeners()
            else:
                self.async_update_listeners()

    @property
    def vehicle_choices(self) -> list[str]:
        return sorted(set(self.vehicles) | {s.vehicle for s in self.data or []})

    @callback
    def _clear_stop(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        self.stop_request = None

    @callback
    def _expire_stop(self, _now) -> None:
        if _now is not None and self.stop_request:
            self.journal.record("stop_expired")
        self._clear_stop()
        self.async_update_listeners()

    @callback
    def request_stop(self, args: dict, user_id: str | None) -> dict:
        """Prepare a local prompt only. This path cannot call a parking endpoint."""
        if not user_id or args.get("confirm") is not True or self._changing:
            raise ServiceValidationError("Request a stop directly from a signed-in Home Assistant account")
        if self.stop_request and self.stop_request.deadline > monotonic():
            raise ServiceValidationError("A stop request is already pending")
        p = self.selected
        if not self.last_update_success or not p or not p.minutes:
            raise ServiceValidationError("Refresh and select an active parking session")
        self.fleet.authorize(p.vehicle, user_id)
        if args.get("vehicle", p.vehicle) != p.vehicle or args.get("session_id", p.id) != p.id:
            raise ServiceValidationError("Selected parking no longer matches the request")
        if sum(row.vehicle == p.vehicle for row in self.data) != 1:
            raise ServiceValidationError("Ambiguous parking session")
        self.renewal.pending = None
        self._clear_offer(p.vehicle)
        self._clear_stop()
        expires = datetime.now(UTC) + timedelta(seconds=STOP_WINDOW)
        self.stop_request = StopRequest(p, user_id, monotonic() + STOP_WINDOW, expires)
        self._cancel_timer = async_call_later(self.hass, STOP_WINDOW, self._expire_stop)
        self.journal.record("stop_requested")
        self.async_update_listeners()
        return {"pending": True, "expires_at": expires.isoformat(), "session_id": p.id}

    @callback
    def cancel_stop(self, user_id: str | None) -> None:
        if not user_id or not self.stop_request or user_id != self.stop_request.user_id:
            raise ServiceValidationError("No stop request for this user")
        self.journal.record("stop_cancelled")
        self._expire_stop(None)

    async def confirm_stop(self, user_id: str | None) -> dict:
        pending = self.stop_request
        if not user_id or not pending or pending.user_id != user_id:
            raise ServiceValidationError("No stop request for this user")
        self._expire_stop(None)
        if (
            not self.last_update_success
            or monotonic() >= pending.deadline
            or not self.selected
            or _identity(self.selected) != _identity(pending.parking)
        ):
            self.journal.record("stop_expired")
            raise ServiceValidationError("Stop approval expired or the parking session changed")
        self.journal.record("stop_approved")
        return await self.change(
            "stop_parking",
            {"vehicle": pending.parking.vehicle, "session_id": pending.parking.id, "confirm": True},
            approval=pending,
        )

    @property
    def _pending(self) -> Offer | None:
        return self._offers.get(self.vehicle)

    def has_offer(self, vehicle: str | None) -> bool:
        offer = self._offers.get(vehicle)
        return offer is not None and monotonic() < offer.deadline

    @property
    def offer_active(self) -> bool:
        return self.has_offer(self.vehicle)

    @property
    def offer_ready(self) -> bool:
        return self.offer_active and self._reviewed is self._pending

    @property
    def visible_result(self) -> dict:
        return self._offer_results.get(self.vehicle, self.last_result)

    @callback
    def _clear_offer(self, vehicle: str | None) -> None:
        if cancel := self._offer_timers.pop(vehicle, None):
            cancel()
        if self._reviewed is self._offers.pop(vehicle, None):
            self._reviewed = None
        self._offer_results.pop(vehicle, None)
        if (
            self.last_result.get("status") == "confirmation_required"
            and self.last_result["vehicle"] == vehicle
        ):
            self.last_result = {}

    @callback
    def _expire_offer(self, offer: Offer, now) -> None:
        if self._offers.get(offer.vehicle) is not offer:
            return
        if now is not None:
            self.journal.record("offer_expired")
        self._clear_offer(offer.vehicle)
        self.async_update_listeners()

    def _offer_for(self, user_id: str | None) -> Offer:
        offer = self._pending
        if not user_id or not offer or offer.user_id != user_id or not self.offer_active:
            raise ServiceValidationError("No matching pending Cello confirmation")
        return offer

    @callback
    def review_offer(self, user_id: str) -> None:
        offer = self._offer_for(user_id)
        action = "הפעלת חניה" if offer.action == "start_parking" else "הארכת חניה"
        city, zones = self.locations.get(offer.city, (str(offer.city), {}))
        location = f"{city} · {zones.get(offer.zone, offer.zone)}"
        raise ServiceValidationError(
            f"{action} · {offer.vehicle} · {location}\n{offer.message}\n"
            f"לאישור בלוח החניה יש להזין את הסימן {offer.reference} וללחוץ על אישור ההצעה."
        )

    @callback
    def enter_reference(self, user_id: str, value: str) -> None:
        offer = self._offer_for(user_id)
        self._reviewed = offer if value.strip().upper() == offer.reference else None
        self.async_update_listeners()
        if not self._reviewed:
            raise ServiceValidationError("Review the current Cello message and enter its reference")

    @callback
    def cancel_offer(self, user_id: str) -> None:
        offer = self._offer_for(user_id)
        self.journal.record("offer_cancelled")
        self._expire_offer(offer, None)

    async def confirm_offer(self, user_id: str) -> dict:
        offer = self._offer_for(user_id)
        return await self.change(
            offer.action,
            {
                "vehicle": offer.vehicle,
                "city_id": offer.city,
                "zone_id": offer.zone,
                "confirm": True,
                "accept_confirmation": True,
            },
            user_id=user_id,
        )

    async def change(
        self,
        action: str,
        args: dict,
        *,
        approval: StopRequest | None = None,
        user_id: str | None = None,
        guard: Callable[[Parking | None], bool] | None = None,
        notification_source: str | None = None,
    ) -> dict:
        """Reject duplicate, ambiguous, stale and unconfirmed actions."""
        if args.get("confirm") is not True:
            raise ServiceValidationError("Set confirm to true to authorize this parking action")
        if action == "stop_parking" and not approval:
            raise ServiceValidationError("Request a stop and confirm it separately")
        if args.get("accept_confirmation"):
            self._offer_for(user_id)
            if not self.offer_ready:
                raise ServiceValidationError("Review the Cello message and enter its reference first")
        vehicle = args.get("vehicle", self.vehicle)
        city = args.get("city_id", self.city_id)
        zone = args.get("zone_id", self.zone_id)
        if ("zone_id" in args) != ("city_id" in args):
            raise ServiceValidationError("Supply both city_id and zone_id")
        if not vehicle or vehicle not in self.vehicle_choices:
            raise ServiceValidationError("Choose a registered vehicle")
        shown = [p for p in self.data or [] if p.vehicle == vehicle]
        previous_result = self.last_result
        if vehicle in self._changing:
            raise ServiceValidationError("A parking action is already in progress")
        actor = approval.user_id if approval else user_id
        self.fleet.authorize(vehicle, actor)
        if self.renewal.pending and self.renewal.pending.parking.vehicle == vehicle:
            self.renewal.pending = None
        self._changing.add(vehicle)
        try:
            async with self._lock:
                self.fleet.authorize(vehicle, actor)
                return await self._change_locked(
                    action, args, vehicle, city, zone, shown, approval, user_id, guard, notification_source
                )
        except AuthError as err:
            await self.journal.failed(auth=True)
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError("Sign in to Cello again") from err
        except CelloError as err:
            if self.last_result is previous_result:
                self.journal.record(f"{action}_blocked")
            raise HomeAssistantError(str(err)) from err
        except ServiceValidationError:
            if self.last_result is previous_result:
                self.journal.record(f"{action}_blocked")
            raise
        finally:
            self._changing.discard(vehicle)

    @callback
    def observe_coverage(self, p: Parking, *, same_session: bool) -> bool:
        """Report a fresh dual-read observation without recasting it as a verified action."""
        car = p.vehicle
        if (
            car in self._changing
            or not self.last_update_success
            or [_identity(r) for r in self.data or [] if r.vehicle == car] != [_identity(p)]
            or self._verified_permits.get(car) == _identity(p)
        ):
            return False
        self._verified_permits[car] = _identity(p)
        last = self.last_result
        if (
            last.get("vehicle") == car
            and last.get("action") == "extend_parking"
            and last.get("status") == "unverified"
        ):
            self.last_result = {
                **last,
                "covered_session": p.id,
                "covered_until": p.end.isoformat(),
                "observed_at": datetime.now(UTC).isoformat(),
                "same_session": same_session,
            }
            self.async_update_listeners()
        return True

    @callback
    def _result(
        self,
        action: str,
        vehicle: str,
        status: str,
        source: str | None = None,
        issue: ExtensionNotVerified | TariffNotVerified | None = None,
    ) -> None:
        if issue:
            self.journal.record(issue.event)
        self.journal.record(f"{action}_{status}")
        self.last_result = {
            "action": action,
            "vehicle": vehicle,
            "status": status,
            "checked_at": datetime.now(UTC).isoformat(),
        }
        if issue:
            self.last_result["detail"] = issue.parking_reason
            if issue.event in (
                "extension_stop_unknown",
                "extension_restart_unknown",
                "extension_restart_tariff",
            ):
                self.last_result["renewal_issue"] = issue.event
        if status == "confirmation_required":
            self._offer_results[vehicle] = self.last_result
        self.async_update_listeners()
        if status in ("verified", "unverified"):
            self.hass.bus.async_fire(
                "cello_parking_result",
                {
                    "config_entry_id": self.entry.entry_id,
                    **({"notification_source": source} if source else {}),
                    **self.last_result,
                },
            )

    async def _finish_action(
        self,
        action: str,
        vehicle: str,
        status: str,
        source: str | None,
        user: str | None,
        issue: ExtensionNotVerified | TariffNotVerified | None = None,
    ) -> None:
        """A phone decision has its own controller. Dashboard renewals use the same sender here."""
        if action != "extend_parking" or source:
            self._result(action, vehicle, status, source, issue)
            return
        self._result(action, vehicle, status, "renewal", issue)
        problem = None
        if status != "verified":
            problem = issue.parking_reason if issue else "לא ניתן לאמת הארכה. יש לבדוק מיד את החניה ב־Cello."
        await self.auto.for_vehicle(vehicle).notify_renewal(user, problem)

    async def _check_start_terms(self, city: int, zone: int, expected: StartTerms) -> None:
        """Recheck the approved terms after any waits, including the closing minute."""
        try:
            rows = await self.client.tariffs(city, zone)
            excluded = await self.auto._calendar(datetime.now(ISRAEL).date())
        except AuthError:
            raise
        except (CelloError, TimeoutError, OSError) as exc:
            raise ServiceValidationError(STALE_START) from exc
        current = availability(datetime.now(ISRAEL), city, zone, rows, excluded_dates=excluded)
        if (
            current["status"] != "open"
            or (datetime.fromisoformat(current["closes_at"]), current["price"], current["tariff_id"])
            != expected
        ):
            raise ServiceValidationError(STALE_START)

    async def _change_locked(
        self, action, args, vehicle, city, zone, shown, approval, user_id, guard, notification_source
    ) -> dict:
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
            if _identity(shown[0]) != _identity(before) or before.minutes == 0:
                raise ServiceValidationError("Parking changed or expired. Review the updated state")
            if args.get("session_id", before.id) != before.id:
                raise ServiceValidationError("The requested parking session has changed")
            city, zone = before.city_id, before.zone_id
            if action == "extend_parking":
                win = window(before, self.stats.rates(before))
                if win.closes and win.closes <= before.end + timedelta(seconds=59):
                    raise ServiceValidationError(
                        f"החניה כבר מגיעה לסוף שעות התשלום ב־{win.closes:%H:%M}. לא נשלחה בקשת הארכה."
                    )

        if action in ("start_parking", "extend_parking"):
            try:
                await self.preferences.enforce(vehicle, sessions, city, zone)
            except AuthError:
                raise
            except CelloError as err:
                raise SpendingBlocked(str(err)) from err

        if guard is not None:
            # Only an approved renewal or a dated morning start may reach this path.
            app = [p for p in await self.client.app_active() if p.vehicle == vehicle]
            if (
                action not in ("start_parking", "extend_parking")
                or [_identity(p) for p in app] != [_identity(p) for p in matches]
                or not guard(before)
            ):
                raise ServiceValidationError("Automatic parking preflight failed")

        expected = _start_terms(args) if action == "start_parking" else None
        if args.get("accept_confirmation"):
            approved = self._offer_for(user_id).expected
            if approved is not None:
                if expected is not None and expected != approved:
                    raise ServiceValidationError(STALE_START)
                expected = approved
        # The scheduler already checked the dated quote, including the vehicle's own
        # category. Replacing it with a general visitor quote can change the tariff.
        if guard is not None and action == "start_parking" and notification_source in ("plan", "renewal"):
            if expected is None:
                raise ServiceValidationError(STALE_START)
        elif expected is not None:
            await self._check_start_terms(city, zone, expected)

        # Cancellation and expiry remain effective while the tariff request is in flight.
        code = None
        if args.get("accept_confirmation"):
            offer = self._offer_for(user_id)
            if not self.offer_ready or (action, vehicle, city, zone) != (
                offer.action,
                offer.vehicle,
                offer.city,
                offer.zone,
            ):
                raise ServiceValidationError("No matching pending Cello confirmation")
            code = offer.code
            self.journal.record("offer_approved")
        elif self.has_offer(vehicle):
            raise ServiceValidationError("Review or cancel the pending Cello offer first")
        self._clear_offer(vehicle)
        if action == "stop_parking":
            if (
                not approval
                or not before
                or _identity(before) != _identity(approval.parking)
                or monotonic() >= approval.deadline
            ):
                raise ServiceValidationError("Stop approval expired or the session changed")
            if approval.mobile_check is None:
                if self.vehicle != vehicle:
                    raise ServiceValidationError("Stop approval expired or the session changed")
            elif (
                notification_source != "return_to_car"
                or not await approval.mobile_check(before)
                or monotonic() >= approval.deadline
            ):
                raise ServiceValidationError("The return prompt or the active session changed")
            self.fleet.authorize(vehicle, approval.user_id)
        self._cooldown[vehicle] = monotonic() + 60
        self._result(action, vehicle, "checking")
        try:
            result = await self._send_and_verify(
                action,
                vehicle,
                city,
                zone,
                before,
                code,
                user_id,
                expected,
                recheck=notification_source == "renewal",
            )
        except ServiceValidationError:
            self._result(action, vehicle, "confirmation_required")
            raise
        except (CelloError, HomeAssistantError, asyncio.CancelledError) as exc:
            issue = exc if isinstance(exc, (ExtensionNotVerified, TariffNotVerified)) else None
            await self._finish_action(action, vehicle, "unverified", notification_source, user_id, issue)
            raise
        await self._finish_action(action, vehicle, "verified", notification_source, user_id)
        try:
            await self.journal.connected(self.data)
            await self.stats.update(self.client, self.data, self.city_id, self.zone_id, self.schedules)
        except (CelloError, HomeAssistantError, OSError) as exc:
            if notification_source != "return_to_car":
                raise
            # A delayed report cannot invalidate a stop already verified against both Cello views.
            _LOGGER.warning("Could not refresh totals after a verified mobile stop (%s)", type(exc).__name__)
        self.async_update_listeners()
        return result

    async def _verify_tariff(self, p: Parking, expected: StartTerms) -> None:
        """Read back the hourly tariff, never equating the reserved total with an hourly price."""
        closes, price, tariff_id = expected
        if p.tariff_id != tariff_id:
            raise TariffNotVerified
        try:
            rows = await self.client.tariffs(p.city_id, p.zone_id)
        except AuthError:
            raise
        except (CelloError, OSError, TimeoutError) as exc:
            raise TariffNotVerified from exc
        rate = rate_for_day(p.start.astimezone(ISRAEL).date(), p.city_id, p.zone_id, tariff_id, rows)
        if (
            not rate
            or rate.price != price
            or rate.closes != closes
            or not rate.opens <= p.start < rate.closes
            or p.end > closes + timedelta(seconds=59)
        ):
            raise TariffNotVerified

    async def _send_and_verify(
        self,
        action,
        vehicle,
        city,
        zone,
        before,
        code,
        user_id,
        expected,
        *,
        recheck=False,
        replacement: Parking | None = None,
    ) -> dict:
        def keys(rows):
            return sorted(_identity(p) for p in rows if p.vehicle == vehicle)

        sent_at = _now()
        error = None
        reply = None
        try:
            reply = await self.client.change(action, vehicle, city, zone, before, code)
        except CelloError as err:
            error = err
        after, app = await asyncio.gather(
            self.client.active(), self.client.app_active(), return_exceptions=True
        )
        if action == "start_parking" and isinstance(after, list) and isinstance(app, list):
            # Cello can timestamp a new permit a few seconds ahead of one read model.
            # Wait for actual validity and repeat only the reads, never the paid request.
            delay = max(
                ((p.start - p.server_time).total_seconds() for p in after + app if p.vehicle == vehicle),
                default=0,
            )
            if 0 < delay <= 15:
                await asyncio.sleep(delay)
                after, app = await asyncio.gather(
                    self.client.active(), self.client.app_active(), return_exceptions=True
                )
        if (
            recheck
            and action == "extend_parking"
            and error is None
            and isinstance(after, list)
            and isinstance(app, list)
            and (keys(after) == [_identity(before)] or keys(app) == [_identity(before)])
        ):
            # A successful POST can precede a change in one or both read models.
            # Repeat only the two reads. A second parking request could charge twice.
            await asyncio.sleep(2)
            after, app = await asyncio.gather(
                self.client.active(), self.client.app_active(), return_exceptions=True
            )
        if isinstance(error, AuthError):
            raise error
        for view in (after, app):
            if isinstance(view, asyncio.CancelledError):
                raise view
            if isinstance(view, AuthError):
                self.async_set_update_error(UpdateFailed("Cello authorization expired during verification"))
                raise view
        if not isinstance(after, list) or not isinstance(app, list):
            if not isinstance(after, list):
                await self.journal.failed()
            self.async_set_update_error(UpdateFailed("Could not verify both Cello views"))
            if action == "extend_parking":
                raise ExtensionNotVerified("unavailable")
            raise HomeAssistantError("Parking result unknown. Check Cello before retrying")

        if keys(after) != keys(app):
            self.async_set_update_error(UpdateFailed("Cello account and session views disagree"))
            if action == "extend_parking":
                raise ExtensionNotVerified("disagree")
            raise HomeAssistantError("Parking result unverified. Check Cello before retrying")
        self.async_set_updated_data(after)
        self.update_warnings(after)
        current = [p for p in after if p.vehicle == vehicle]
        if isinstance(error, ConfirmationNeeded):
            # Never offer a second POST if the first one may have changed parking.
            if keys(after) != ([_identity(before)] if before else []) or (current and not current[0].minutes):
                raise HomeAssistantError("Parking changed during confirmation. Check Cello before retrying")
            if not user_id:
                raise HomeAssistantError("Cello needs personal confirmation. Review parking in the dashboard")
            offer = self._offers[vehicle] = Offer(
                user_id,
                action,
                vehicle,
                city,
                zone,
                before,
                str(error),
                error.code,
                monotonic() + OFFER_WINDOW,
                expected=expected,
            )

            @callback
            def expire(now):
                self._expire_offer(offer, now)

            self._offer_timers[vehicle] = async_call_later(self.hass, OFFER_WINDOW, expire)
            self._cooldown.pop(vehicle, None)
            if vehicle != self.vehicle:
                raise ServiceValidationError("יש לבחור את הרכב המתאים בלוח ולאשר את הצעת Cello.")
            self.review_offer(user_id)
        if action == "stop_parking":
            verified = not current and not any(p.id == before.id for p in after + app)
        else:
            verified = (
                len(current) == 1
                and current[0].city_id == city
                and current[0].zone_id == zone
                and current[0].minutes > 0
                and (
                    not before
                    or (
                        current[0].id == before.id
                        and current[0].start == before.start
                        and current[0].end > before.end
                    )
                )
            )
        if verified and replacement is not None:
            new = current[0]
            verified = (
                new.id != replacement.id
                and new.start > replacement.start
                and new.end > replacement.end
                and not any(p.id == replacement.id for p in after + app)
            )
        if verified and current:
            p = current[0]
            other = next(r for r in app if r.vehicle == vehicle)
            if (
                p.tariff_id is None
                or p.tariff_id != other.tariff_id
                or (before and before.tariff_id != p.tariff_id)
                or (replacement is not None and p.tariff_id != replacement.tariff_id)
            ):
                if action == "extend_parking":
                    raise ExtensionNotVerified("tariff")
                raise TariffNotVerified
            if expected is not None:
                await self._verify_tariff(p, expected)
            now = _now()
            verified = (
                (
                    action != "start_parking"
                    or sent_at - timedelta(seconds=90) <= p.start <= now + timedelta(seconds=15)
                )
                and now < p.end
                and all(
                    row.start <= row.server_time < row.end
                    and abs((now - row.server_time).total_seconds()) <= 90
                    for row in (p, other)
                )
            )
        if not verified:
            if action == "extend_parking":
                if isinstance(error, ExtensionIssue):
                    raise ExtensionNotVerified(error.reason, error.code)
                if error:
                    raise ExtensionNotVerified("request")
                if keys(after) != [_identity(before)]:
                    raise ExtensionNotVerified("changed")
                if type(reply) is int and reply in (1, 10):
                    raise ExtensionNotVerified("pending" if reply == 1 else "progress", reply)
                raise ExtensionNotVerified("unchanged")
            reason = str(error) if error else "Cello has not confirmed the new state"
            raise HomeAssistantError(f"{reason}. Check parking before retrying")
        if current:
            self._verified_permits[vehicle] = _identity(current[0])
        else:
            self._verified_permits.pop(vehicle, None)
        self._cooldown.pop(vehicle, None)
        self._completed[(action, vehicle)] = monotonic() + 60
        return {
            "verified": True,
            "app_verified": True,
            "vehicle": vehicle,
            "parking": current[0].summary() if current else None,
        }
