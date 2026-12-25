"""Opt-in iPhone parking hints. Only read operations and feedback notifications are available here."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify

from .api import ISRAEL, CelloError
from .automatic import DASHBOARD
from .availability import availability
from .detection import ACTIVITY_AGE, GPS_AGE, MAX_ACCURACY, Detector
from .geo import resolve_geo
from .zone_memory import ZoneCheck, suggest

ERRORS = (CelloError, HomeAssistantError, TimeoutError, OSError, ValueError)
INVALID = ("unknown", "unavailable", "", None)
TTL = 300


def _now():
    return datetime.now(UTC)


def _number(x):
    return type(x) in (float, int) and math.isfinite(x)


def _fresh(state, since, age):
    if state is None or state.state in INVALID or state.attributes.get("restored"):
        return False
    stamp = state.last_reported
    return stamp >= since and -5 <= (_now() - stamp).total_seconds() <= age


def _phone(hass, owner, phone=None):
    """One enabled, unambiguously addressed iPhone. Never infer ownership from a device name."""
    apps = [p for p in hass.config_entries.async_entries("mobile_app") if not p.disabled_by]
    matches = [
        p
        for p in apps
        if owner
        and p.data.get("user_id") == owner
        and p.data.get("os_name") == "iOS"
        and str(p.data.get("model", "")).startswith("iPhone")
        and (not phone or phone == p.entry_id)
        and p.state is ConfigEntryState.LOADED
    ]
    if len(matches) != 1:
        return None
    mobile = matches[0]
    name = mobile.data.get("device_name")
    service = slugify(f"mobile_app_{name}")
    names = [slugify("mobile_app_" + (app.data.get("device_name") or "")) for app in apps]
    if not name or names.count(service) != 1 or not hass.services.has_service("notify", service):
        return None
    return mobile, service


def _sources(hass, phone):
    rows = [
        r
        for r in er.async_entries_for_config_entry(er.async_get(hass), phone.entry_id)
        if r.platform == "mobile_app" and r.device_id and not r.disabled_by
    ]
    trackers = [
        r for r in rows if r.domain == "device_tracker" and r.unique_id == phone.data.get("device_id")
    ]
    if len(trackers) != 1:
        return {}
    tracker = trackers[0]
    ids = {"gps": tracker.entity_id}
    for key in ("activity", "location_permission"):
        matches = [
            r.entity_id
            for r in rows
            if r.domain == "sensor"
            and r.device_id == tracker.device_id
            and (
                r.unique_id.endswith("_" + key)
                or (key == "location_permission" and r.entity_id.endswith("_location_permission"))
            )
        ]
        if len(matches) == 1:
            ids[key] = matches[0]
    return ids


def _summary(info):
    """Show what was resolved, never suggest that the street sign has been read."""
    if choice := info.get("suggestion"):
        return f"בפעם הקודמת בחרת כאן {choice['city']} · {choice['zone'][:110]}. יש לבדוק את השלט."
    if info["status"] == "ambiguous":
        labels = " / ".join(
            dict.fromkeys(f"{z['city']} · {z['zone'].split(' · ')[0][:20]}" for z in info["candidates"][:4])
        )
        return "נמצאו כמה אזורים אפשריים · " + labels + ". יש לבדוק את השלט."
    if info["status"] != "matched":
        return "לא נמצא אזור ודאי. יש לבדוק את השלט."
    match = info["match"]
    msg = f"{match['city']} · {match['zone'].split(' – ')[0][:65]}"
    hours = info.get("hours") or {}
    if hours.get("status") == "open":
        return msg + f" · תעריף אורח משוער {hours['price']:.2f} ₪ לשעה."
    if hours.get("status") in ("before", "after", "closed"):
        return msg + " · מחוץ לשעות התשלום הרגילות."
    return msg + " · שעות התשלום לא אומתו."


class ParkingSimulation:
    """Keep coordinates in RAM and credentials inside the mobile integration."""

    def __init__(self, coordinator):
        self.c = coordinator
        self.hass, self.entry = coordinator.hass, coordinator.entry
        self.profile = {}
        self.detector = Detector()
        self.status = "off"
        self.attributes = {}
        self.listeners = set()
        self._bound = {}
        self._subscriptions = []
        self._started = False
        self._lock = asyncio.Lock()
        self._generation = 0
        self._zone_check: ZoneCheck | None = None
        self._pending = None
        self._feedback = None
        self._timer = self._follow = None
        self._next_ping = 0
        self._follow_issue = None
        self._since = _now()

    @property
    def enabled(self):
        return bool(self.profile.get("owner"))

    @callback
    def publish(self, status):
        self.status = status
        # Keep this completely separate from coordinator and renewal callbacks.
        for listener in tuple(self.listeners):
            listener()

    async def load(self):
        self.store = Store(self.hass, 1, f"cello.detection.{self.entry.entry_id}", private=True)
        self.profile = await self.store.async_load() or {}
        if self.enabled:
            self.status = "waiting_gps"

    def setup(self):
        self.entry.async_on_unload(self.close)
        self.entry.async_on_unload(self.hass.bus.async_listen("mobile_app_notification_action", self.mobile))
        self.entry.async_on_unload(async_at_started(self.hass, self.start))

    @callback
    def start(self, hass):
        self._started = True
        self._since = _now()
        self._start_watching()

    @callback
    def _start_watching(self):
        if self._started and self.enabled:
            self._subscriptions.append(
                async_track_time_interval(self.hass, self.queue, timedelta(seconds=30))
            )
            self.queue()

    @callback
    def _unbind(self):
        self._generation += 1
        self._zone_check = None
        for cancel in self._subscriptions:
            cancel()
        self._subscriptions.clear()
        for cancel in (self._timer, self._follow):
            if cancel:
                cancel()
        self._timer = self._follow = self._follow_issue = None
        self._pending = self._feedback = None
        self._bound = {}
        self.attributes = {}
        self.detector.reset()
        self._since = _now()

    @callback
    def close(self):
        self._started = False
        self._unbind()

    async def _owner(self, user_id):
        if not user_id or (self.enabled and user_id != self.profile["owner"]):
            return False
        user = await self.hass.auth.async_get_user(user_id)
        return bool(user and user.is_active and user.is_admin)

    async def configure(self, user_id, enable):
        async with self._lock:
            if not await self._owner(user_id):
                raise ServiceValidationError("נדרש חשבון המנהל שהפעיל את הזיהוי.")
            if self.enabled == enable:
                return
            new = {}
            if enable:
                car = self.c.vehicle
                fleet = getattr(self.c, "fleet", None)
                binding = await fleet.check_owner(car, user_id) if fleet else None
                phone = _phone(self.hass, user_id, binding["phone_id"] if binding else None)
                if not phone or car not in self.c.vehicles or car != self.c.vehicle:
                    raise ServiceValidationError("יש לבחור רכב ולחבר אייפון יחיד לחשבון.")
                new = {"owner": user_id, "phone": phone[0].entry_id, "vehicle": self.c.vehicle}
            await self.store.async_save(new)
            self._unbind()
            self.profile = new
            self.publish("waiting_gps" if enable else "off")
            self._start_watching()

    def _pair(self):
        if self.enabled and self._started:
            return _phone(self.hass, self.profile["owner"], self.profile["phone"])
        return None

    @callback
    def queue(self, event=None):
        if not self._started or not self.enabled or self._timer:
            return
        # GPS and motion frequently arrive in different event-loop turns.
        self._timer = async_call_later(self.hass, 1, self._process)

    async def _process(self, now):
        self._timer = None
        async with self._lock:
            if not self._started or not self.enabled:
                return
            try:
                await self.tick()
            except ERRORS:
                self.publish("error")

    def _state(self, key):
        return self.hass.states.get(self._bound[key]) if key in self._bound else None

    def _permission(self):
        permission = self._state("location_permission")
        if not permission or permission.state in INVALID:
            return None
        return permission.state.strip().lower() not in ("denied", "restricted", "not determined", "never")

    def _allowed(self):
        return self._permission() is not False

    def _sample(self, phone):
        ids = _sources(self.hass, phone)
        if ids != self._bound:
            if self._bound:
                self._unbind()
                self._start_watching()
            self._bound = ids
            if ids:
                for helper in (async_track_state_change_event, async_track_state_report_event):
                    self._subscriptions.append(helper(self.hass, list(ids.values()), self.queue))
        allowed = self._permission()
        gps, motion = self._state("gps"), self._state("activity")
        data = gps.attributes if gps else {}
        acc = data.get("gps_accuracy")
        lat, lon = data.get("latitude"), data.get("longitude")
        fresh = _fresh(gps, self._since, GPS_AGE)
        activity_ok = _fresh(motion, self._since, ACTIVITY_AGE)
        self.attributes = {
            "permission": allowed,
            "activity_ok": activity_ok,
            "vehicle_suffix": self.profile["vehicle"][-3:],
            "accuracy_m": round(acc) if fresh and _number(acc) else None,
            "gps_at": gps.last_reported.isoformat() if fresh else None,
        }
        if allowed is False:
            self._zone_check = None
            self.detector.reset()
            return "permission", None
        if (
            not fresh
            or data.get("source_type") != "gps"
            or not (
                _number(lat) and _number(lon) and -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon)
            )
        ):
            self._zone_check = None
            return "waiting_gps", None
        if not _number(acc) or not 0 < acc <= MAX_ACCURACY:
            self._zone_check = None
            return "poor_accuracy", None
        fix = {
            "latitude": lat,
            "longitude": lon,
            "gps_at": gps.last_reported,
            "accuracy": acc,
            "speed": data.get("speed"),
            "activity_at": motion.last_reported if activity_ok else None,
            "activity": motion.state if activity_ok else None,
            "confidence": motion.attributes.get("confidence") if activity_ok else None,
        }
        if self._zone_check and not self._zone_check.valid(fix, monotonic()):
            self._zone_check = None
        return ("monitoring" if activity_ok else "waiting_activity"), fix

    def _active(self):
        return next((p for p in self.c.data or [] if p.vehicle == self.profile["vehicle"]), None)

    async def lookup(self, latitude, longitude, accuracy, *, passive=False):
        doc = await self.c.client.geo_locations(latitude, longitude)
        current = self._active()
        active = (current.city_id, current.zone_id) if current else None
        result = resolve_geo(doc, self.c.locations, active=active)
        result["accuracy_m"] = round(accuracy)
        if choice := suggest(self.profile, latitude, longitude, accuracy, result):
            result["suggestion"] = choice
        if passive:
            result["active_match"] = None
            return result
        result["active_candidate"] = any((v["city_id"], v["zone_id"]) == active for v in result["candidates"])
        if match := result["match"]:
            city, zone = match["city_id"], match["zone_id"]
            try:
                rows = await self.c.client.tariffs(city, zone)
                now = _now().astimezone(ISRAEL)
                excluded = await self.c.auto._calendar(now.date())
                result["hours"] = availability(now, city, zone, rows, excluded_dates=excluded)
            except ERRORS:
                result["hours"] = {"status": "unknown"}
        return result

    def _session_key(self):
        p = self._active()
        return (p.id, p.vehicle, p.city_id, p.zone_id) if p else None

    async def _registered(self):
        """Compare the registered permit, never equate it with the iPhone's location."""
        current = self._active()
        if not current:
            return None
        try:
            rows, app = await asyncio.gather(self.c.client.active(), self.c.client.app_active())
        except ERRORS:
            return None
        for view in (rows, app):
            if not isinstance(view, list):
                return None
            found = [p for p in view if p.vehicle == current.vehicle]
            if len(found) != 1 or (found[0].id, found[0].city_id, found[0].zone_id) != (
                current.id,
                current.city_id,
                current.zone_id,
            ):
                return None
        if (current.id, current.vehicle, current.city_id, current.zone_id) != self._session_key():
            return None
        city, zones = self.c.locations.get(current.city_id, ("", {}))
        if not city or current.zone_id not in zones:
            return None
        return {"city": city, "zone": zones[current.zone_id]}

    async def _remember(self, data, fix):
        check = self._zone_check
        pair = (data["city_id"], data["zone_id"])
        if (
            not check
            or data["location_token"] != check.token
            or not check.valid(fix, monotonic())
            or pair not in check.options
            or self.profile["vehicle"] not in self.c.vehicles
        ):
            raise ServiceValidationError("יש לבדוק שוב את המיקום ולבחור אזור מהרשימה העדכנית.")
        profile = check.remember(self.profile, pair)
        if profile != self.profile:
            await self.store.async_save(profile)
            self.profile = profile
        return {"saved": True}

    async def action(self, call):
        """Owner-scoped hints and local preferences. Never accept coordinates from a caller."""
        owner = call.context.user_id
        async with self._lock:
            if call.context.parent_id or not self.enabled or not await self._owner(owner):
                raise ServiceValidationError("יש להפעיל את הזיהוי בלוח החניה מהחשבון האישי.")
            pair = self._pair()
            if not pair:
                raise ServiceValidationError("האייפון המקושר אינו זמין.")
            if call.service == "test_detection":
                kind = call.data["kind"]
                await self.prompt(kind, "דוגמה בלבד. לא זוהתה תנועה בפועל.", demo=True)
                return {"sent": True}
            passive = call.data.get("passive", False)
            if call.data.get("vehicle", self.profile["vehicle"]) != self.profile["vehicle"]:
                return {"status": "unavailable", "candidates": []}
            status, fix = self._sample(pair[0])
            if call.service == "remember_zone":
                return await self._remember(call.data, fix)
            self._zone_check = None
            if not fix:
                if not passive and status == "waiting_gps" and self.attributes.get("permission"):
                    await self._ask_for_update()
                reason = {
                    "permission": "יש לאפשר מיקום מדויק ל־Home Assistant באייפון.",
                    "waiting_gps": "אין מיקום עדכני. רעננו את האפליקציה באייפון ונסו שוב.",
                    "poor_accuracy": "דיוק המיקום נמוך מדי. נסו שוב ליד הרכב בשטח פתוח.",
                }
                return {
                    "status": "unavailable",
                    "reason": reason[status],
                    "candidates": [],
                    "registered": None if passive else await self._registered(),
                    "accuracy_m": self.attributes.get("accuracy_m"),
                }
            try:
                before = self._session_key()
                generation = self._generation
                lookup = self.lookup(fix["latitude"], fix["longitude"], fix["accuracy"], passive=passive)
                if passive:
                    result, registered = await lookup, None
                else:
                    result, registered = await asyncio.gather(lookup, self._registered())
                current = self._pair()
                if not current or not self._allowed() or generation != self._generation:
                    raise ServiceValidationError("המיקום אינו זמין.")
                check = ZoneCheck.create(fix, result, monotonic() + GPS_AGE)
                if check:
                    _, latest = self._sample(current[0])
                    if not check.valid(latest, monotonic()) or generation != self._generation:
                        return {"status": "unavailable", "candidates": []}
                    self._zone_check = check
                    result["location_token"] = check.token
                if registered is None or self._session_key() != before:
                    registered = None
                    result.update(active_match=None, active_candidate=False)
                return {**result, "registered": registered}
            except ERRORS as exc:
                raise ServiceValidationError("לא ניתן לבדוק את אזור החניה מול Cello.") from exc

    async def _ask_for_update(self):
        """A bounded follow-up only. iOS may skip this push, so no reply never counts as motion."""
        pair = self._pair()
        if not pair or monotonic() < self._next_ping or not self.attributes.get("permission"):
            return
        self._next_ping = monotonic() + 60
        try:
            async with asyncio.timeout(12):
                await self.hass.services.async_call(
                    "notify", pair[1], {"message": "request_location_update"}, blocking=True
                )
        except ERRORS:
            pass

    def _follow_up(self, issue, motion):
        if issue == "duplicate" or (issue, motion) == self._follow_issue:
            return
        if self._follow:
            self._follow()
            self._follow = None
        self._follow_issue = (issue, motion)
        delay = {
            "confirming_stop": 25 if motion.lower() == "walking" else 125,
            "confirming_drive": 25,
            "awaiting_anchor": 36 if motion.lower() == "stationary" else None,
        }.get(issue)
        if delay:
            self._follow = async_call_later(self.hass, delay, self._ping)

    async def _ping(self, now):
        self._follow = None
        async with self._lock:
            pair = self._pair()
            if not pair or not await self._owner(self.profile["owner"]):
                return
            self._sample(pair[0])
            await self._ask_for_update()

    async def tick(self):
        pair = self._pair()
        if not pair or not await self._owner(self.profile["owner"]):
            self.detector.reset()
            self._pending = None
            self.attributes = {}
            self.publish("phone_missing")
            return
        state, sample = self._sample(pair[0])
        if self._pending and not self._pending["demo"] and state == "permission":
            self._pending = self._feedback = None
        if self._pending and self._pending["deadline"] <= monotonic():
            self._clear_prompt("expired")
        if self._pending:
            self.publish(self._pending["status"])
            return
        if not self.c.last_update_success or self.profile["vehicle"] not in self.c.vehicles:
            self.publish("error")
            return
        current = self._active()
        hit = None
        if sample and sample["activity"]:
            hit = self.detector.observe(
                now=_now(), parked=current is not None, session_id=current.id if current else None, **sample
            )
            self._follow_up(self.detector.issue, sample["activity"])
            if self.detector.issue in ("low_confidence", "activity_unavailable", "unsynced"):
                state = "waiting_activity"
        if not hit:
            if self._feedback and self._feedback[1] > monotonic():
                state = self._feedback[0]
            self.publish(state)
            return
        generation = self._generation
        self.publish("checking")
        if hit.kind == "arrival":
            try:
                info = await self.lookup(hit.latitude, hit.longitude, hit.accuracy)
                description = _summary(info)
            except ERRORS:
                description = "לא הצלחנו לאמת אזור מול Cello. בדקו את השלט."
        else:
            description = "נראה שהתחלת לנסוע. אם החניה עדיין פעילה, יש לבדוק אותה בנפרד."
        if (
            generation != self._generation
            or not self._pair()
            or (getattr(self._active(), "id", None) != getattr(current, "id", None))
        ):
            return
        if not self._allowed():
            self.detector.reset()
            self.publish("permission")
            return
        await self.prompt(hit.kind, description, demo=False)

    async def prompt(self, kind, description, *, demo):
        if kind not in ("arrival", "departure") or not (pair := self._pair()):
            raise ServiceValidationError("אין יעד מתאים להודעת בדיקה.")
        if self._pending and self._pending["deadline"] > monotonic() and not self._pending["demo"]:
            raise ServiceValidationError("ממתינה תגובה לזיהוי קודם.")
        arrival = kind == "arrival"
        nonce = uuid4().hex
        tag = "cello_sim_" + self.entry.entry_id
        label = "חנית עכשיו?" if arrival else "יצאת מהחניה?"
        yes = "כן, חניתי" if arrival else "כן, יצאתי"
        choices = {"yes": yes, "no": "לא, זיהוי שגוי"}
        data = {
            "title": "Cello · בדיקה בלבד · " + label,
            "message": description + "\nהאישור הוא משוב בלבד. לא תופעל או תסתיים חניה.",
            "data": {
                "url": DASHBOARD,
                "tag": tag,
                "actions": [
                    {"action": f"CELLO_SIM_{nonce}_{key}", "title": title, "authenticationRequired": True}
                    for key, title in choices.items()
                ],
            },
        }
        display = ("demo_" if demo else "") + kind
        self._pending = {
            "status": display,
            "nonce": nonce,
            "kind": kind,
            "demo": demo,
            "deadline": monotonic() + TTL,
            "session": getattr(self._active(), "id", None),
        }
        self._feedback = None
        try:
            async with asyncio.timeout(12):
                await self.hass.services.async_call("notify", pair[1], data, blocking=True)
        except ERRORS as exc:
            self._clear_prompt("error")
            raise ServiceValidationError("לא ניתן לשלוח הודעת בדיקה לאייפון.") from exc
        if self._started:
            self.publish(display)

    def _clear_prompt(self, status):
        pending = self._pending
        if pending and not pending["demo"]:
            if pending["kind"] == "arrival" and status == "accepted_arrival":
                self.detector.acknowledge()
            elif pending["kind"] == "departure" and pending["session"] is None:
                self.detector.reset()
        self._pending = None
        self._feedback = (status, monotonic() + TTL)
        self.publish(status)

    async def mobile(self, event):
        action = event.data.get("action")
        if not isinstance(action, str) or not action.startswith("CELLO_SIM_") or event.context.parent_id:
            return
        async with self._lock:
            pending = self._pending
            if not pending or not self._pair() or not await self._owner(event.context.user_id):
                return
            if event.context.user_id != self.profile.get("owner"):
                return
            prefix = "CELLO_SIM_" + pending["nonce"] + "_"
            if action not in (prefix + "yes", prefix + "no"):
                return
            device = event.data.get("device_id")
            if device and device != self._pair()[0].data.get("device_id"):
                return
            if not pending["demo"] and not self._allowed():
                self.detector.reset()
                self._pending = self._feedback = None
                self.publish("permission")
                return
            if monotonic() >= pending["deadline"] or (
                not pending["demo"] and pending["session"] != getattr(self._active(), "id", None)
            ):
                self._clear_prompt("expired")
                return
            result = "accepted_" + pending["kind"] if action == prefix + "yes" else "dismissed"
            self._clear_prompt(result)
