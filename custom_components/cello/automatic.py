"""Per-session renewal consent, with separate one-use consent for the next morning."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.auth.models import User
from homeassistant.components import persistent_notification
from homeassistant.core import CoreState, EventOrigin, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .api import ISRAEL, CelloError, Parking
from .car_links import mobile_phone, platform
from .hours import Window, opening_after_close, rate_for_day, valid_start, window
from .preferences import SpendingBlocked, _has_storage

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator
    from .fleet_auto import FleetAuto

_LOGGER = logging.getLogger(__name__)
ASK = timedelta(minutes=30)
LEAD = timedelta(minutes=5)
GRACE = timedelta(minutes=3)
DAY = timedelta(days=1)
WEEKDAYS = ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון")
DASHBOARD = "/dashboard-cello/parking"
PENDING = ("asking", "approved")
NEXT = ("offer", "scheduled")
STORE_ERRORS = (HomeAssistantError, OSError, ValueError, TypeError, KeyError, NotImplementedError)
BAD_STORAGE = "לא ניתן לאמת את שמירת ההארכות או התזמונים. יש לבדוק את החניה ואת האחסון בשרת."


def dashboard_data(tag: str) -> dict[str, str]:
    """Open this integration from both Android and iOS notification bodies."""
    return {"url": DASHBOARD, "clickAction": DASHBOARD, "tag": tag}


def valid_mobile_reply(hass, event, owner: str | None, phone: str | None) -> bool:
    """Check the Companion webhook registration in addition to a one-use action token."""
    if (
        not owner
        or not phone
        or getattr(event, "origin", None) is not EventOrigin.remote
        or event.context.user_id != owner
        or event.context.parent_id
    ):
        return False
    pair = mobile_phone(hass, owner, phone)
    if not pair:
        return False
    app, _ = pair
    # Android reports the mobile_app registration ID, not the HA device registry ID.
    # Current iOS action events omit this field. Require an exact match whenever supplied.
    if platform(app) == "ios" and "device_id" not in event.data:
        return True
    device = app.data.get("device_id")
    return isinstance(device, str) and bool(device.strip()) and event.data.get("device_id") == device


class ApprovalStorageError(HomeAssistantError):
    """A payment must never depend on an unverified write."""


async def load_approvals(hass, store: Store) -> dict:
    data = await store.async_load()
    if data is None:
        if await hass.async_add_executor_job(_has_storage, store.path):
            raise ValueError
        return {}
    if not isinstance(data, dict):
        raise ValueError
    return data


async def save_approvals(hass, store: Store, data: dict, previous: dict) -> None:
    # Store can log a write failure without raising. Also reject a file lost or altered since load.
    if hass.state is CoreState.stopping or (previous and await store.async_load() != previous):
        raise ApprovalStorageError(BAD_STORAGE)
    await store.async_save(data)
    if hass.state is CoreState.stopping or await store.async_load() != data:
        raise ApprovalStorageError(BAD_STORAGE)


def _now() -> datetime:
    return datetime.now(ISRAEL)


@lru_cache(maxsize=3)
def _exceptions(year: int) -> frozenset[date]:
    """Weekly tariffs alone are unreliable on holidays and their eves."""
    from holidays import country_holidays

    days = country_holidays("IL", years=[year, year + 1])
    return frozenset(d for holiday in days for d in (holiday, holiday - DAY))


def _key(p: Parking) -> list:
    return [p.id, p.vehicle, p.city_id, p.zone_id, p.start.isoformat(), p.end.isoformat(), p.tariff_id]


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _price(p: Parking, rates: list[dict]) -> float | None:
    return next((r.get("HourPrice") for r in rates if r.get("ID") == p.tariff_id), None)


def stop_pending(c: CelloCoordinator, vehicle: str) -> bool:
    """An outstanding stop blocks only its own vehicle. Fail closed for an unknown target."""
    pending = c.stop_request
    return pending is not None and getattr(getattr(pending, "parking", None), "vehicle", vehicle) == vehicle


def offer_pending(c: CelloCoordinator, vehicle: str) -> bool:
    return c.has_offer(vehicle) if hasattr(type(c), "has_offer") else c.offer_active


def vehicle_label(c: CelloCoordinator, car: str) -> str:
    """Use the shortest distinguishing suffix for all cars known to this account."""
    size = 3
    while size < len(car) and any(v != car and v.endswith(car[-size:]) for v in c.vehicles):
        size += 1
    return f"רכב שמסתיים ב־{car[-size:]}" if size < len(car) else f"רכב {car}"


class AutoParking:
    """Keep one vehicle's decisions. Never convert silence or legacy replies into stop consent."""

    def __init__(
        self, coordinator: CelloCoordinator, *, vehicle: str | None = None, fleet: FleetAuto | None = None
    ):
        self.c = coordinator
        self.hass = coordinator.hass
        self.entry = coordinator.entry
        self._vehicle = vehicle
        self._fleet = fleet
        self._dispatch = fleet.dispatch if fleet else asyncio.Lock()
        self.state: dict = {}
        self._lock = asyncio.Lock()
        self._timer = None
        self._started = fleet._started if fleet else False
        self._running = False
        self._veto = False
        self._disabling = False
        self._store = None
        self._alerting = False
        self._follow_up: tuple[Parking, datetime] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.state.get("vehicle"))

    @property
    def status(self) -> str:
        if self._fleet and self._fleet._failed and self.enabled:
            return "blocked"
        return self.state.get("status", "off")

    @property
    def attributes(self) -> dict:
        return {
            "vehicle_suffix": self.state.get("vehicle", "")[-3:],
            "plan_auto_extend": self.state.get("plan_auto_extend"),
            "reminder_sent": self.state.get("expiry_alerted") is True if self.status == "reminded" else None,
            **{
                k: self.state.get(k)
                for k in ("closes_at", "extends_at", "tomorrow_at", "prompt_at", "tomorrow_price", "location")
            },
        }

    @property
    def can_skip(self) -> bool:
        return self.status in (*PENDING, "monitoring", "checking") and bool(self.state.get("extends_at"))

    def manages(self, vehicle: str, parking: Parking | None = None) -> bool:
        """Suppress only a duplicate of an urgent warning for this exact permit."""
        if self.state.get("vehicle") != vehicle or self.status == "skipped":
            return False
        if self.status in ("blocked", "reminded"):
            return (
                parking is not None
                and self.state.get("key") == _key(parking)
                and (self._alerting or self.state.get("expiry_alerted") is True)
            )
        return True

    def _time(self, key: str) -> datetime:
        return datetime.fromisoformat(self.state[key]).astimezone(ISRAEL)

    def _base(self, *, keep_plan: bool = False) -> dict:
        data = {k: self.state[k] for k in ("vehicle", "owner", "phone")}
        if keep_plan and "plan_key" in self.state:
            data.update(plan_key=self.state["plan_key"], plan_auto_extend=self.state["plan_auto_extend"])
        return data

    async def load(self) -> None:
        self._store = Store(
            self.hass, 1, f"cello.renewal.{self.entry.entry_id}", private=True, atomic_writes=True
        )
        self.state = await load_approvals(self.hass, self._store)

    def setup(self) -> None:
        self.entry.async_on_unload(self.close)
        self.entry.async_on_unload(self.hass.bus.async_listen("mobile_app_notification_action", self.mobile))
        self.entry.async_on_unload(self.c.async_add_listener(self.queue))
        self.entry.async_on_unload(async_at_started(self.hass, self._start))

    @callback
    def _start(self, hass) -> None:
        self._started = True
        self.queue()

    @callback
    def close(self) -> None:
        self._started = False
        self._veto = True
        self._follow_up = None
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def queue(self) -> None:
        if not self._started or not self.enabled or self._running:
            return
        self._running = True
        self.entry.async_create_background_task(self.hass, self._run(), "Cello renewal")

    async def _run(self) -> None:
        try:
            async with self._lock:
                try:
                    if self._started and self.enabled:
                        await self.tick()
                except (CelloError, HomeAssistantError, TimeoutError, OSError, ValueError, KeyError) as exc:
                    if isinstance(exc, ApprovalStorageError):
                        raise
                    _LOGGER.warning("Cello renewal check not completed (%s)", type(exc).__name__)
                    if self._started and self.enabled and self.status != "blocked":
                        await self._block("הבדיקה האוטומטית נכשלה. יש לבדוק את מצב החניה מול Cello.")
        except ApprovalStorageError:
            self.close()
        finally:
            self._running = False
            self._arm()

    @callback
    def _arm(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None
        if not self._started or not self.enabled:
            return
        key = {
            "monitoring": "prompt_at",
            "asking": "extends_at",
            "approved": "extends_at",
            "scheduled": "tomorrow_at",
            "offer": "tomorrow_at",
            "final": "closes_at",
        }.get(self.status)
        if self.status in ("reminded", "skipped") and self.state.get("follow_close"):
            key = "closes_at"
        if key and self.state.get(key):
            target = self._time(key)
            if target > _now():
                self._timer = async_track_point_in_utc_time(self.hass, self._wake, target)

    async def _wake(self, _timestamp: datetime) -> None:
        self._timer = None
        if self.enabled and self._started:
            await self.c.async_refresh()
            self.queue()

    async def _save(self, state: dict) -> None:
        if state == self.state:
            return
        if not state:
            self._follow_up = None
        # A claimed operation must be durable before any request leaves HA.
        if self._fleet:
            await self._fleet.save(self._vehicle, state)
        else:
            await save_approvals(self.hass, self._store, state, self.state)
            self.state = state
        self.c.async_update_listeners()
        self._arm()

    def _phones(self, owner: str) -> dict[str, str]:
        return {
            entry.entry_id: pair[1]
            for entry in self.hass.config_entries.async_entries("mobile_app")
            if entry.data.get("user_id") == owner and (pair := mobile_phone(self.hass, owner, entry.entry_id))
        }

    async def phone_for(self, owner: str, expected: str | None = None) -> str:
        """Resolve the assigned driver and device. Never silently retarget an existing approval."""
        binding = None
        if self._vehicle and (fleet := getattr(self.c, "fleet", None)):
            binding = await fleet.check_owner(self._vehicle, owner)
        phones = self._phones(owner)
        if binding:
            phone = binding["phone_id"]
            if binding["user_id"] != owner or phones.get(phone) != binding["service"]:
                raise ServiceValidationError("שיוך הטלפון לרכב אינו זמין.")
        elif expected is not None:
            phone = expected
        elif len(phones) == 1:
            phone = next(iter(phones))
        else:
            raise ServiceValidationError("יש לבחור טלפון לרכב או לחבר טלפון אחד למשתמש.")
        if phone not in phones or (expected is not None and phone != expected):
            raise ServiceValidationError("הטלפון שאישר את הפעולה אינו זמין לרכב זה.")
        return phone

    async def _require_admin(self, user_id: str) -> User | None:
        if self._fleet:
            user = await self.hass.auth.async_get_user(user_id)
            if not user or not user.is_active or not user.is_admin:
                raise ServiceValidationError("הפעלת תזכורות הארכה דורשת הרשאת מנהל פעילה.")
            return user
        return None

    def check_plan(self, owner: str, phone: str, vehicle: str, auto_extend: bool) -> None:
        """Do not move a standing renewal preference to a different owner, phone or car."""
        if self._vehicle and vehicle != self._vehicle:
            raise ServiceValidationError("הרכב בתזמון אינו תואם לרכב שנבחר.")
        if not owner or phone not in self._phones(owner) or type(auto_extend) is not bool:
            raise ServiceValidationError("יש לבחור טלפון מחובר לחשבון והעדפת הארכה.")
        if not self.enabled:
            return
        if vehicle != self.state["vehicle"]:
            if auto_extend:
                raise ServiceValidationError("תזכורת ההארכה משויכת לרכב אחר.")
        elif (owner, phone) != (self.state["owner"], self.state["phone"]):
            raise ServiceValidationError("תזכורת ההארכה של רכב זה משויכת לחשבון או לטלפון אחר.")

    async def start_planned(
        self,
        owner: str,
        phone: str,
        params: dict,
        auto_extend: bool,
        guard: Callable[[Parking | None], bool],
    ) -> dict:
        """Serialize coordinator callbacks with binding an override to a verified session."""
        async with self._lock, self._dispatch:
            vehicle = params["vehicle"]
            await self.phone_for(owner, phone)
            self.check_plan(owner, phone, vehicle, auto_extend)
            same = vehicle == self.state.get("vehicle")
            if not self._started or (same and self.status in ("scheduled", "checking")):
                raise ServiceValidationError("לא ניתן להפעיל חניה בזמן פעולה אחרת לאותו רכב.")
            if not self.c.last_update_success or any(p.vehicle == vehicle for p in self.c.data):
                raise ServiceValidationError("יש לוודא שאין חניה פעילה לרכב.")
            if same and self.state.get("plan_auto_extend") is True:
                # The preceding temporary session ended before a queued refresh could clear it.
                await self._save({})
                same = False
            previous = self.state
            if same:
                # A crash after POST must not turn an unverified start into a renewal.
                pending = [params["city_id"], params["zone_id"], _now().isoformat()]
                await self._save({**previous, "pending_skip": pending})
            sent = False

            def permitted(before: Parking | None) -> bool:
                nonlocal sent
                sent = (
                    before is None
                    and self._started
                    and not (same and self._disabling)
                    and phone in self._phones(owner)
                    and guard(before)
                )
                return sent

            try:
                result = await self.c.change(
                    "start_parking", params, guard=permitted, user_id=owner, notification_source="plan"
                )
            finally:
                if same and not sent:
                    await self._save(previous)
            rows = [p for p in self.c.data if p.vehicle == vehicle]
            if (
                not sent
                or not result.get("verified")
                or not result.get("app_verified")
                or len(rows) != 1
                or rows[0].summary() != result.get("parking")
            ):
                raise HomeAssistantError("לא ניתן לאמת את החניה המתוזמנת.")
            p = rows[0]
            if same and not auto_extend:
                await self._skip_planned(p)
            elif same:
                await self._save({**self._base(), "status": "monitoring"})
            elif auto_extend and not self.enabled:
                self._veto = self._disabling = False
                await self._save(
                    {
                        "vehicle": vehicle,
                        "owner": owner,
                        "phone": phone,
                        "status": "monitoring",
                        "plan_key": _key(p)[:5],
                        "plan_auto_extend": True,
                    }
                )
            return result

    async def _skip_planned(self, p: Parking) -> None:
        # An extension changes the end time but not the parking identity.
        await self._save(
            {
                **self._base(),
                "status": "skipped",
                "key": _key(p),
                "ends": _iso(p.end),
                "plan_key": _key(p)[:5],
                "plan_auto_extend": False,
            }
        )

    async def _plan_handled(self, p: Parking | None, now: datetime) -> bool:
        """Scope a plan to one transaction, including after a restart or manual extension."""
        if pending := self.state.get("pending_skip"):
            city, zone, at = pending
            requested = datetime.fromisoformat(at)
            if p and (p.city_id, p.zone_id) == (city, zone) and abs(p.start - requested) <= GRACE:
                await self._skip_planned(p)
                return True
            if not p and now <= requested + GRACE:
                return True
            await self._save({k: v for k, v in self.state.items() if k != "pending_skip"})
        if "plan_key" not in self.state:
            return False
        matched = p and _key(p)[:5] == self.state["plan_key"]
        if not self.state["plan_auto_extend"]:
            if matched:
                await self._skip_planned(p)
                return True
            if not p and now < self._time("ends"):
                return True
            await self._save({**self._base(), "status": "monitoring"})
            return False
        if (
            self.status == "final"
            and (not p or matched)
            and now >= min(self._time("ends"), self._time("closes_at"))
        ):
            # A provider may round the actual end down by a few seconds.
            if now < self._time("closes_at"):
                return True
            if now - self._time("closes_at") <= timedelta(minutes=15):
                await self._notify("Cello · שעות התשלום הסתיימו", "המעקב אחר חניה זו הסתיים.")
        elif matched and p.end > now:
            return False
        await self._save({})
        return True

    async def enable(self, user_id: str) -> None:
        async with self._lock:
            if self._fleet and self._fleet._failed:
                raise ApprovalStorageError(BAD_STORAGE)
            await self._require_admin(user_id)
            if self.enabled:
                self._check_owner(user_id)
                return
            car = self._vehicle or self.c.vehicle
            if not car or car not in self.c.vehicles or not self.c.last_update_success:
                raise ServiceValidationError("יש לבחור רכב רשום ולוודא שהחיבור ל־Cello תקין.")
            phone = await self.phone_for(user_id)
            self._veto = self._disabling = False
            await self._save({"vehicle": car, "owner": user_id, "phone": phone, "status": "monitoring"})
            self.c.journal.record("auto_enabled")
        self.queue()

    async def disable(self, user_id: str) -> None:
        if not self.enabled:
            return
        self._check_owner(user_id)
        self._disabling = True
        async with self._lock:
            self._follow_up = None
            await self._save({})
            self.c.journal.record("auto_disabled")
            self._dismiss()

    def _check_owner(self, user_id: str | None) -> None:
        if not user_id or user_id != self.state.get("owner"):
            raise ServiceValidationError("Use the Home Assistant account that enabled renewal reminders")

    @property
    def _tag(self) -> str:
        tag = f"cello_auto_{self.entry.entry_id}"
        if self._vehicle:
            # Two vehicles can share their last three digits. Do not publish a plate in the tag.
            tag += "_" + sha256(f"{tag}:{self._vehicle}".encode()).hexdigest()[:16]
        return tag

    def _dismiss(self) -> None:
        persistent_notification.async_dismiss(self.hass, self._tag)

    async def notify_renewal(self, owner: str | None, problem: str | None = None) -> None:
        """Deliver one terminal message without enabling a profile or choosing another driver."""
        title, message = "Cello", "החניה הוארכה"
        if problem:
            title = "Cello · נדרשת בדיקת חניה מיידית"
            car = self._vehicle or self.state.get("vehicle")
            message = f"{vehicle_label(self.c, car)}\n{problem}" if car else problem
        owner = owner or self.state.get("owner")
        expected = self.state.get("phone") if self.state.get("owner") == owner else None
        sent = False
        try:
            if owner:
                sent = await self._push(owner, expected, title, message)
        except Exception as exc:
            # Never recast a verified charge as a payment failure or retry an uncertain push.
            _LOGGER.warning("Unable to send mobile renewal result (%s)", type(exc).__name__)
        try:
            if sent:
                self._dismiss()
            else:
                persistent_notification.async_create(self.hass, message, title, self._tag)
        except Exception as exc:
            _LOGGER.warning("Unable to update local renewal notice (%s)", type(exc).__name__)

    async def _notify(self, title: str, text: str, actions: dict | None = None) -> bool:
        """Only the enabling user's paired phone receives one-use action references."""
        suffix = vehicle_label(self.c, self.state["vehicle"])
        location = self.state.get("location")
        text = f"{suffix}{' · ' + location if location else ''}\n{text}"
        persistent_notification.async_create(self.hass, text, title, self._tag)
        return await self._push(self.state["owner"], self.state["phone"], title, text, actions)

    async def _push(
        self, owner: str, expected: str | None, title: str, text: str, actions: dict | None = None
    ) -> bool:
        try:
            device = await self.phone_for(owner, expected)
        except ServiceValidationError:
            return False
        phone = self._phones(owner).get(device)
        if not phone:
            return False
        extra = dashboard_data(self._tag)
        if actions:
            extra["actions"] = [
                {"action": f"CELLO_{self.state['nonce']}_{k}", "title": v, "authenticationRequired": True}
                for k, v in actions.items()
            ]
        try:
            async with asyncio.timeout(12):
                await self.hass.services.async_call(
                    "notify", phone, {"title": title, "message": text, "data": extra}, blocking=True
                )
        except (HomeAssistantError, TimeoutError, OSError, ValueError):
            return False
        return True

    async def _block(self, reason: str) -> None:
        urgent = bool(self.state.get("key") and self.state.get("extends_at")) and self._time(
            "extends_at"
        ) <= _now() < self._time("ends")
        if urgent:
            reason = f"שעת הסיום האחרונה שהוצגה היא {self._time('ends'):%H:%M}. {reason}"
        await self._save(
            {**self.state, "status": "blocked", "nonce": None, "extends_at": None, "tomorrow_at": None}
        )
        self.c.journal.record("auto_blocked")
        self._alerting = urgent
        try:
            sent = await self._notify("Cello · נדרשת בדיקה", reason)
            if urgent and sent:
                await self._save({**self.state, "expiry_alerted": True})
        finally:
            self._alerting = False
        if urgent and not sent and self.c.last_update_success:
            self.c.update_warnings(self.c.data)

    async def _check_coverage(self, p: Parking | None, now: datetime) -> None:
        """Observe later coverage once. An external start does not prove our request succeeded."""
        if not self._follow_up:
            return
        old, attempted = self._follow_up
        if now > old.end + LEAD or self._disabling or old.vehicle != self.state["vehicle"]:
            self._follow_up = None
            return
        if (
            not p
            or p.end <= old.end
            or not p.start <= now < p.end
            or p.tariff_id != old.tariff_id
            or (p.city_id, p.zone_id) != (old.city_id, old.zone_id)
        ):
            return
        same = p.id == old.id
        if (same and p.start != old.start) or (not same and p.start < attempted.replace(microsecond=0)):
            return
        after, app = await asyncio.gather(
            self.c.client.active(), self.c.client.app_active(), return_exceptions=True
        )
        if not self._started or self._disabling or not self.c.last_update_success or _now() >= p.end:
            return
        for view in (after, app, self.c.data):
            if not isinstance(view, list):
                return
            matches = [row for row in view if row.vehicle == old.vehicle]
            if len(matches) != 1 or _key(matches[0]) != _key(p):
                return
            row = matches[0]
            if not row.start <= row.server_time < row.end or abs(row.server_time - now) > timedelta(
                seconds=90
            ):
                return
        self._follow_up = None
        if not self.c.observe_coverage(p, same_session=same):
            return
        self.c.journal.record("auto_extended_late" if same else "auto_follow_on")
        title = "שעת סיום החניה עודכנה" if same else "נמצאה חניה חדשה"
        await self._notify(
            f"Cello · {title}",
            f"אומת מול Cello שהחניה פעילה עד {p.end:%H:%M}. אין צורך להפעיל חניה נוספת.",
        )

    async def mobile(self, event) -> None:
        nonce = self.state.get("nonce")
        action = event.data.get("action")
        choices = {
            "asking": ("restart", "skip"),
            "approved": ("skip",),
            "offer": ("tomorrow", "cancel"),
            "scheduled": ("cancel",),
            "checking": ("skip",) if self.state.get("extends_at") else ("cancel",),
        }.get(self.status, ())
        if (
            not nonce
            or not isinstance(action, str)
            or action not in (f"CELLO_{nonce}_{choice}" for choice in choices)
            or not valid_mobile_reply(self.hass, event, self.state.get("owner"), self.state.get("phone"))
        ):
            return
        try:
            await self.respond(action.rsplit("_", 1)[1], event.context.user_id, nonce)
        except (ApprovalStorageError, ServiceValidationError):
            return

    async def respond(self, choice: str, user_id: str, nonce: str | None = None) -> None:
        """A denial never stops a session. A morning start needs a fresh, explicit approval."""
        self._check_owner(user_id)
        expected = self.state.get("nonce")
        if nonce is not None and nonce != expected:
            raise ServiceValidationError("This parking prompt has expired")
        if (choice == "skip" and self.can_skip) or (
            choice == "cancel" and self.status in (*NEXT, "checking") and self.state.get("tomorrow_at")
        ):
            self._veto = True
        async with self._lock:
            self._check_owner(user_id)
            if not expected or self.state.get("nonce") != expected:
                raise ServiceValidationError("Parking has changed")
            if choice in ("restart", "tomorrow"):
                await self._require_admin(user_id)
                await self.phone_for(user_id, self.state["phone"])
            if choice == "skip" and self.can_skip and _now() < self._time("ends"):
                await self._retire_renewal("skipped")
                self.c.journal.record("auto_skipped")
                await self._notify(
                    "Cello · ההארכה בוטלה",
                    "החניה הקיימת תישאר בתוקף עד שעת הסיום.",
                )
            elif (
                choice == "restart"
                and self.status == "asking"
                and nonce == expected
                and self.state.get("restart_max")
                and _now() < self._time("extends_at")
                and self.c.last_update_success
                and [_key(p) for p in self.c.data if p.vehicle == self.state["vehicle"]]
                == [self.state["key"]]
            ):
                await self._save({**self.state, "status": "approved", "restart_approved": nonce})
                self.c.journal.record("auto_approved")
            elif choice == "tomorrow" and self.status == "offer" and _now() < self._time("tomorrow_at"):
                if await self._tomorrow_covered():
                    raise ServiceValidationError("כבר קיים תזמון לרכב ביום זה. ניתן לערוך אותו בלוח החניה.")
                await self._save({**self.state, "status": "scheduled", "nonce": uuid4().hex})
                self.c.journal.record("auto_scheduled")
                await self._notify(
                    "Cello · הפעלה מתוזמנת",
                    f"הפעלה בתשלום לאותו רכב ואזור מתוכננת ל־{self._time('tomorrow_at'):%d.%m בשעה %H:%M}. "
                    "אם הרכב זז, יש לבטל.",
                    {"cancel": "ביטול התזמון"},
                )
            elif choice == "cancel" and self.status in NEXT:
                await self._save({**self._base(), "status": "monitoring"})
                self.c.journal.record("auto_cancelled")
                await self._notify("Cello · התזמון בוטל", "לא תופעל חניה חדשה בבוקר.")
            else:
                raise ServiceValidationError("This parking decision is no longer available")

    async def _calendar(self, day: date) -> frozenset[date]:
        return await self.hass.async_add_executor_job(_exceptions, day.year)

    async def tick(self) -> None:
        now = _now()
        if self.status == "checking":
            await self._block("בדיקת הפעולה הקודמת נקטעה. לא נשלחה בקשה חוזרת. יש לבדוק את החניה.")
            return
        if not self.c.last_update_success:
            if self.status in (*PENDING, "scheduled") and now >= self._time(
                "tomorrow_at" if self.status == "scheduled" else "extends_at"
            ):
                await self._block("מצב החניה אינו זמין. לא תתבצע פעולה אוטומטית. בדקו את החניה מיד.")
            return
        rows = [p for p in self.c.data if p.vehicle == self.state["vehicle"]]
        if len(rows) > 1:
            if self.status != "blocked":
                await self._block("נמצאו מספר חניות פעילות לאותו רכב. יש לבדוק ב־Cello.")
            return
        p = rows[0] if rows else None
        if self._follow_up:
            snapshot = self.c.data
            await self._check_coverage(p, now)
            if (
                not self._started
                or self._disabling
                or self.c.data is not snapshot
                or not self.c.last_update_success
            ):
                return
        if await self._plan_handled(p, now):
            return
        if self.status in NEXT:
            if not p or (_key(p) == self.state["key"] and now >= self._time("closes_at")):
                if self.status == "offer" and await self._tomorrow_covered():
                    return
                await self._tomorrow(now)
                return
            await self._save({**self._base(), "status": "monitoring"})
            await self._notify(
                "Cello · תזמון הבוקר בוטל", "נמצאה חניה חדשה לרכב. ההצעה הקודמת כבר אינה בתוקף."
            )
        if (
            self.status in ("reminded", "skipped")
            and self.state.get("follow_close")
            and (not p or self.state["key"] == _key(p))
        ):
            if now >= self._time("ends"):
                # Natural expiry near closing. Retain location, never a renewal decision.
                await self._save({**self.state, "status": "final", "nonce": uuid4().hex})
            elif not p:
                # The session disappeared early, e.g. the driver left.
                await self._save({**self.state, "follow_close": False})
        if (
            self.status == "final"
            and now >= self._time("closes_at")
            and (not p or self.state["key"] == _key(p))
        ):
            await self._end_day(now)
            return
        if not p:
            if self.state.get("ends") and (
                (self.status in ("skipped", "blocked", "reminded") and now < self._time("ends"))
                or (self.status == "final" and self._time("ends") <= now < self._time("closes_at"))
            ):
                return
            if self.status in PENDING and now < self._time("ends"):
                # A departed or temporarily missing vehicle cannot be retried on stale evidence.
                await self._save({**self.state, "status": "skipped", "nonce": None, "extends_at": None})
                return
            if self.state.get("key") or self.status != "monitoring":
                await self._save({**self._base(), "status": "monitoring"})
            return
        if self.state.get("key") != _key(p) or (
            self.status == "monitoring" and not self.state.get("closes_at") and self.c.stats.rates(p)
        ):
            self._veto = False
            rates = self.c.stats.rates(p)
            win = window(p, rates, excluded_dates=await self._calendar(now.date()))
            await self._begin(p, win, rates)
        if self.status in ("blocked", "skipped", "final", "reminded"):
            return
        if p.end <= now or p.minutes <= 0:
            return
        # Older "yes" prompts never mentioned a stop. Discard them and issue a new nonce.
        if self.status in PENDING and (
            not self.state.get("restart_max")
            or (self.status == "approved" and self.state.get("restart_approved") != self.state.get("nonce"))
        ):
            if now + LEAD > self._time("extends_at"):
                if now >= self._time("extends_at"):
                    await self._remind(p)
                return
            await self._save({**self.state, "status": "monitoring", "nonce": uuid4().hex})
        if self.status == "monitoring" and now >= self._time("prompt_at"):
            if self.state.get("closes_at") and self._time("closes_at") <= p.end + timedelta(seconds=59):
                await self._save({**self.state, "status": "final"})
                self.c.journal.record("auto_final")
                await self._notify(
                    "Cello · סוף שעות התשלום מתקרב",
                    f"שעות התשלום מסתיימות ב־{self._time('closes_at'):%H:%M}. "
                    "לא נבקש הארכה נוספת היום. יש לבדוק את השילוט במקום.",
                )
                return
            if not self.state.get("extends_at") or now + LEAD > self._time("extends_at"):
                await self._block("לא ניתן לאמת את התעריף או שלא נותר זמן לתשובה. בדקו את החניה לפני הסיום.")
                return
            info = await self.c.client.extension_info(p)
            minutes = info["max_minutes"]
            price = self.state["price"]
            due = self._time("extends_at")
            closes = self._time("closes_at")
            if (
                info["type"] not in (0, 1)
                or info["end_of_day"] != closes.strftime("%H:%M:%S")
                or not 0 < minutes <= 1440
                or due + timedelta(minutes=minutes) <= p.end + timedelta(seconds=59)
                or not price
                or _now() >= due
            ):
                await self._block("אין אישור מ־Cello להארכה חד־פעמית. יש לבדוק את החניה לפני הסיום.")
                return
            asked = await self._notify(
                "Cello · לאשר סיום והפעלה מחדש?",
                f"החניה בתוקף עד {p.end:%H:%M}. באישור שלך בלבד, ב־{due:%H:%M} נסיים אותה לחיוב "
                f"ונפעיל שוב באותו אזור ב־{price:.2f} ₪ לשעה, עד {minutes} דקות ולא מעבר ל־{closes:%H:%M}. "
                "ייתכן פער ללא כיסוי. ללא תשובה תישלח תזכורת בלבד.",
                {"restart": "אישור סיום והפעלה מחדש", "skip": "לא להאריך הפעם"},
            )
            if not asked:
                await self._block("שליחת השאלה לטלפון נכשלה. החניה לא תוארך ללא אישור.")
                return
            await self._save({**self.state, "status": "asking", "restart_max": minutes})
            self.c.journal.record("auto_asking")
        if self.status in PENDING and now >= self._time("extends_at"):
            if self.status == "asking":
                await self._remind(p)
                return
            async with self._dispatch:
                await self._execute(p)

    async def _retire_renewal(self, status: str) -> None:
        state = {**self.state, "status": status, "nonce": None, "extends_at": None}
        state.pop("restart_approved", None)
        state.pop("restart_max", None)
        if (
            "plan_key" not in state
            and state.get("closes_at")
            and timedelta() < self._time("closes_at") - self._time("ends") <= ASK
        ):
            state["follow_close"] = True
        await self._save(state)

    async def _remind(self, p: Parking) -> None:
        """Retire the action before notifying. No consent can be supplied by a late tap."""
        self._alerting = True
        try:
            await self._retire_renewal("reminded")
            sent = await self._notify(
                "Cello · תזכורת לסיום החניה",
                f"החניה מסתיימת ב־{p.end:%H:%M}. לא התקבל אישור והחניה לא הוארכה. "
                "אם הרכב עדיין חונה, אפשר לבחור בהארכה בלוח החניה.",
            )
            if sent:
                await self._save({**self.state, "expiry_alerted": True})
                self.c.journal.record("auto_reminder")
        finally:
            self._alerting = False
        if not sent and self.c.last_update_success:
            self.c.update_warnings(self.c.data)

    async def _begin(self, p: Parking, win: Window, rates: list[dict]) -> None:
        final = win.final or (win.closes and win.closes <= p.end + timedelta(seconds=59))
        await self._save(
            {
                **self._base(keep_plan=True),
                "status": "monitoring",
                "nonce": uuid4().hex,
                "key": _key(p),
                "location": self.c.location_name(p),
                "city": p.city_id,
                "zone": p.zone_id,
                "ends": _iso(p.end),
                "price": _price(p, rates),
                "closes_at": _iso(win.closes),
                "extends_at": _iso(p.end - LEAD) if win.extendable and not final else None,
                "prompt_at": _iso((min(win.closes, p.end) if win.closes else p.end) - ASK),
                "tomorrow_at": _iso(win.tomorrow) if final else None,
                "tomorrow_id": win.tomorrow_id,
                "tomorrow_price": win.tomorrow_price,
            }
        )

    async def _tomorrow_covered(self, day: date | None = None) -> bool:
        """An explicit plan supersedes a pending offer, including a newly added weekly plan."""
        if not self.c.planner.conflicts(self.state["vehicle"], day or self._time("tomorrow_at").date()):
            return False
        await self._save(
            {**self.state, "status": "skipped", "nonce": None, "tomorrow_at": None, "follow_close": False}
        )
        self.c.journal.record("auto_covered")
        await self._notify(
            "Cello · שעות התשלום הסתיימו",
            "כבר קיים תזמון לרכב זה באותו יום. ניתן לבדוק אותו בלוח החניה.",
        )
        return True

    async def _end_day(self, now: datetime) -> None:
        closes = self._time("closes_at")
        if now - closes > timedelta(minutes=15):
            await self._save({**self._base(), "status": "monitoring"})
            return
        s = self.state
        rate = None
        if s.get("tomorrow_at") or s.get("follow_close") or closes.weekday() == 4:
            rates = await self.c.client.tariffs(s["city"], s["zone"])
            rate = opening_after_close(
                closes,
                s["city"],
                s["zone"],
                s["key"][6],
                rates,
                excluded_dates=await self._calendar(closes.date()),
            )
            if not self._started or self._disabling or not self.c.last_update_success:
                return
            if any(p.vehicle == s["vehicle"] and _key(p) != s["key"] for p in self.c.data):
                return
        if not rate:
            await self._save(
                {**s, "status": "skipped", "nonce": None, "tomorrow_at": None, "follow_close": False}
            )
            await self._notify(
                "Cello · שעות התשלום הסתיימו",
                "לא ניתן לאמת את מועד הפתיחה הבא. לא נקבעה הפעלה חדשה. יש לבדוק את השילוט.",
            )
            return
        t = rate.opens
        if await self._tomorrow_covered(t.date()):
            return
        # A veto of the expired renewal stays with that renewal. This is a new, dated decision.
        self._veto = False
        await self._save(
            {
                **s,
                "status": "offer",
                "nonce": uuid4().hex,
                "follow_close": False,
                "tomorrow_at": _iso(t),
                "tomorrow_id": rate.tariff_id,
                "tomorrow_price": rate.price,
            }
        )
        day = "שבת" if t.weekday() == 5 else f"יום {WEEKDAYS[t.weekday()]}"
        sent = await self._notify(
            "Cello · שעות התשלום הסתיימו",
            f"הרכב עדיין חונה באותו מקום? לתזמן חניה ל{day} {t:%d.%m} ב־{t:%H:%M} "
            f"במחיר {rate.price:.2f} ₪ לשעה? ללא אישור לא תופעל חניה.",
            {"tomorrow": f"כן, לתזמן ל{day} ב־{t:%H:%M}", "cancel": "לא לתזמן"},
        )
        self.c.journal.record("auto_offer" if sent else "auto_offer_failed")

    async def _tomorrow(self, now: datetime) -> None:
        when = self._time("tomorrow_at")
        if now < when:
            return
        if self.status == "offer":
            await self._save({**self._base(), "status": "monitoring"})
            self.c.journal.record("auto_unanswered")
            await self._notify(
                "Cello · לא הופעלה חניה",
                "לא התקבל אישור להפעלה מחדש. אם הרכב עדיין חונה יש לבדוק את מצב החניה.",
            )
        elif now >= when + GRACE:
            await self._block("שעת ההפעלה חלפה. לא נשלחה הפעלה באיחור. יש לבדוק את החניה.")
        else:
            async with self._dispatch:
                await self._execute(None)

    async def _execute(self, p: Parking | None) -> None:
        """Consume one explicit approval before a morning start or verified two-step renewal."""
        s = self.state
        if p is not None and (
            self.status != "approved"
            or not s.get("nonce")
            or s.get("restart_approved") != s["nonce"]
            or not s.get("restart_max")
        ):
            return
        car, city, zone = s["vehicle"], s["city"], s["zone"]
        user = await self._require_admin(s["owner"])
        await self.phone_for(s["owner"], s["phone"])
        rates = await self.c.client.tariffs(city, zone)
        excluded = await self._calendar(_now().date())
        if p is None:
            if car not in await self.c.client.vehicles():
                await self._block("הרכב כבר אינו זמין בחשבון. החניה לא הופעלה.")
                return
            morning = rate_for_day(
                self._time("tomorrow_at").date(), city, zone, s["tomorrow_id"], rates, excluded_dates=excluded
            )
            if not morning or morning.price != s["tomorrow_price"]:
                await self._block("התעריף שאושר לבוקר לא אומת. החניה לא הופעלה.")
                return

        def permitted(before: Parking | None) -> bool:
            now = _now()
            if (
                self._veto
                or self._disabling
                or not self._started
                or (user is not None and (not user.is_active or not user.is_admin))
                or not self.c.last_update_success
                or stop_pending(self.c, car)
                or offer_pending(self.c, car)
                or s["phone"] not in self._phones(s["owner"])
            ):
                return False
            if p is None:
                return (
                    before is None
                    and not self.c.planner.conflicts(car, self._time("tomorrow_at").date())
                    and self._time("tomorrow_at") <= now < self._time("tomorrow_at") + GRACE
                    and valid_start(
                        now,
                        city,
                        zone,
                        s["tomorrow_id"],
                        s["tomorrow_price"],
                        rates,
                        excluded_dates=excluded,
                        expected_opening=self._time("tomorrow_at"),
                    )
                )
            win = window(p, rates, excluded_dates=excluded)
            return bool(
                before
                and _key(before) == s["key"]
                and before.minutes
                and win.extendable
                and win.closes == self._time("closes_at")
                and _price(p, rates) == s["price"]
                and self._time("extends_at") <= now < min(p.end, win.closes, self._time("extends_at") + GRACE)
                and abs((before.server_time - now).total_seconds()) < 90
            )

        if not permitted(p):
            await self._block("פרטי החניה, זמני התשלום או האישור אינם תואמים. יש לבדוק את החניה ב־Cello.")
            return
        await self._save({**s, "status": "checking"})
        attempted = None

        def before_send(before: Parking | None) -> bool:
            nonlocal attempted
            if not permitted(before):
                return False
            attempted = _now()
            return True

        try:
            if p:
                result = await self.c.renewal.from_phone(
                    p, s["owner"], s["price"], self._time("closes_at"), s["restart_max"], guard=before_send
                )
            else:
                result = await self.c.change(
                    "start_parking",
                    {
                        "vehicle": car,
                        "confirm": True,
                        "city_id": city,
                        "zone_id": zone,
                        "expected_tariff": morning.tariff_id,
                        "expected_price": morning.price,
                        "expected_close": morning.closes.isoformat(),
                    },
                    guard=before_send,
                    user_id=s["owner"],
                    notification_source="renewal",
                )
            if (
                not result.get("verified")
                or not result.get("app_verified")
                or result.get("vehicle", car) != car
            ):
                raise HomeAssistantError("Unverified operation")
        except SpendingBlocked as err:
            await self._block(str(err))
            return
        except (CelloError, HomeAssistantError, TimeoutError) as err:
            if p and attempted and getattr(err, "event", None) != "extension_restart_tariff":
                self._follow_up = (p, attempted)
            if offer_pending(self.c, car):
                await self._block(
                    "Cello מבקשת אישור אישי נוסף. יש לפתוח את לוח החניה ולבדוק את התנאים בתוך 90 שניות."
                )
                return
            reason = getattr(err, "parking_reason", None) or "לא ניתן לאמת את הפעולה."
            await self._block(f"{reason} בדקו כעת את מצב החניה ב־Cello. לא נשלחה בקשה חוזרת.")
            return
        await self._save({**self._base(keep_plan=True), "status": "monitoring"})
        if p:
            await self.notify_renewal(s["owner"])
            return
        title = "החניה הופעלה"
        end = (result.get("parking") or {}).get("ends")
        message = "הפעולה אומתה מול Cello."
        if end:
            message += f" החניה פעילה עד {datetime.fromisoformat(end).astimezone(ISRAEL):%H:%M}."
        await self._notify(f"Cello · {title}", message)
