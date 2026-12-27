"""A connection can ask a question. Only a separate, personal reply can authorize a stop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.core import CoreState, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from . import automatic
from .api import ISRAEL, CelloError, Parking
from .automatic import _key, stop_pending, vehicle_label
from .car_links import connected, resolve_link

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

_LOGGER = logging.getLogger(__name__)
_PREFIX = "CELLO_RETURN_"
_PROMPT = {"stop": "סיום חניה", "stay": "עדיין חונה", "later": "הזכר בעוד 5 דקות"}
_CONFIRM = {"confirm": "אישור סיום החניה", "cancel": "ביטול"}
_NO_LINK = "יש לשייך את הרכב לאדם, לטלפון ולמקור זיהוי מתאים בלוח החניה."
_ASK_SECONDS = 180
_RECONNECT_SECONDS = 600
_SNOOZE = 300


def _now() -> datetime:
    return datetime.now(ISRAEL)


def _current(p: Parking) -> bool:
    now = _now()
    return (
        p.start <= p.server_time < p.end
        and p.start <= now < p.end
        and abs((p.server_time - now).total_seconds()) <= 90
    )


@dataclass(frozen=True, repr=False)
class _Visit:
    parking: Parking
    binding: dict
    link: dict
    tag: str


@dataclass(frozen=True, repr=False)
class _Question:
    visit: _Visit
    stage: str
    nonce: str
    deadline: float


class CarReturn:
    """Ephemeral prompts per vehicle. No location, polling timer or stored stop authorizations."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self.hass = coordinator.hass
        self._closed = False
        self._pending: dict[str, _Question] = {}
        self._timers: dict[str, Callable] = {}
        self._last: dict[str, tuple[list, float]] = {}
        self._busy: set[str] = set()
        self._watch: dict[str, str] = {}
        self._unsubscribe = None
        self._syncing = False

    @callback
    def setup(self) -> None:
        unload = self.c.entry.async_on_unload
        unload(self.hass.bus.async_listen("mobile_app_notification_action", self.mobile))
        unload(self.c.async_add_listener(self.sync))
        unload(async_at_started(self.hass, self.sync))

    @callback
    def close(self) -> None:
        self._closed = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for car in tuple(self._pending):
            self._clear(car)
        self._last.clear()
        self._watch.clear()

    @callback
    def _clear(self, car: str) -> None:
        if cancel := self._timers.pop(car, None):
            cancel()
        self._pending.pop(car, None)

    def _local(self, car: str) -> Parking | None:
        if (
            self._closed
            or self.hass.state != CoreState.running
            or not self.c.last_update_success
            or car not in self.c.vehicles
            or stop_pending(self.c, car)
            or self.c.has_offer(car)
            or self.c.auto.for_vehicle(car).status in ("approved", "checking")
            or monotonic() < self.c._cooldown.get(car, 0)
            or monotonic() < self.c._completed.get(("stop_parking", car), 0)
        ):
            return None
        matches = [p for p in self.c.data or [] if p.vehicle == car]
        if len(matches) == 1 and matches[0].start <= _now() < matches[0].end:
            pending = self.c.renewal.pending
            if pending and monotonic() < pending.deadline and _key(pending.parking) == _key(matches[0]):
                return None
            return matches[0]
        return None

    def _same(self, visit: _Visit) -> bool:
        car = visit.parking.vehicle
        p = self._local(car)
        return bool(p and _key(p) == _key(visit.parking) and self.c.fleet.bindings.get(car) == visit.binding)

    @callback
    def sync(self, *_args) -> None:
        """Invalidate stale prompts and rebind renamed/reloaded Android sensors."""
        for car, question in list(self._pending.items()):
            if not self._same(question.visit):
                self._clear(car)
        if self._closed or self._syncing or self.hass.state != CoreState.running:
            return
        if self._watch or any(
            b.get("source") in ("bluetooth", "android_auto") for b in self.c.fleet.bindings.values()
        ):
            self._syncing = True
            self.hass.async_create_task(self._sync_android())

    async def _sync_android(self) -> None:
        try:
            targets = {}
            for car, b in list(self.c.fleet.bindings.items()):
                if b.get("source") in ("bluetooth", "android_auto"):
                    link = await resolve_link(self.hass, b)
                    if link and link["entity_id"] and b == self.c.fleet.bindings.get(car):
                        targets[car] = link["entity_id"]
            if self._closed or self._watch == targets:
                return
            if self._unsubscribe:
                self._unsubscribe()
                self._unsubscribe = None
            self._watch = targets
            if targets:
                self._unsubscribe = async_track_state_change_event(
                    self.hass, set(targets.values()), self.android
                )
        finally:
            self._syncing = False

    async def android(self, event) -> None:
        """An actual disconnected → connected edge, never an initial/restored state."""
        entity = event.data.get("entity_id")
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if not old or not new or old.attributes.get("restored") or new.attributes.get("restored"):
            return
        if not -5 <= (_now() - new.last_updated).total_seconds() <= 60:
            return
        for car, source in list(self._watch.items()):
            b = self.c.fleet.bindings.get(car)
            if not b or entity != source or b.get("source") not in ("bluetooth", "android_auto"):
                continue
            if connected(old, b) is False and connected(new, b) is True:
                await self._arrive(car, b, source, new.last_updated)

    async def signal(self, call: ServiceCall) -> None:
        """Shortcuts Perform action. Even a forged signal can only request a notification."""
        car = call.data["vehicle"]
        b = self.c.fleet.bindings.get(car)
        if (
            not call.context.user_id
            or call.context.parent_id
            or not b
            or b.get("source") != "ios"
            or b.get("owner") != call.context.user_id
            or not b.get("person")
        ):
            raise ServiceValidationError(_NO_LINK)
        self.c.fleet.authorize(car, call.context.user_id)
        await self._arrive(car, b, None, _now())

    async def _arrive(self, car, binding, sensor, at) -> None:
        p = self._local(car)
        if not p or at < p.start or car in self._busy or car in self._pending or car in self.c._changing:
            return
        if (last := self._last.get(car)) and last[0] == _key(p) and monotonic() < last[1]:
            return
        self._busy.add(car)
        try:
            link = await resolve_link(self.hass, binding)
            if not link or sensor != link["entity_id"]:
                return
            if sensor and connected(self.hass.states.get(sensor), binding) is not True:
                return
            visit = _Visit(p, dict(binding), link, "cello_return_" + uuid4().hex)
            if await self._check(visit):
                self._last[car] = (_key(p), monotonic() + _RECONNECT_SECONDS)
                await self._prompt(visit, "ask")
        finally:
            self._busy.discard(car)

    async def _check(self, visit: _Visit, before: Parking | None = None) -> bool:
        """Match the same car, session, tariff and time window in both fresh Cello views."""
        car = visit.parking.vehicle
        if not self._same(visit) or (before is None and car in self.c._changing):
            return False
        try:
            if before is None:
                live, app = await asyncio.gather(self.c.client.active(), self.c.client.app_active())
            else:
                # The coordinator has just read the live list while holding its write lock.
                live, app = [before], await self.c.client.app_active()
            for rows in (live, app):
                matches = [p for p in rows if p.vehicle == car]
                if len(matches) != 1 or _key(matches[0]) != _key(visit.parking) or not _current(matches[0]):
                    return False
            if await resolve_link(self.hass, visit.binding) != visit.link:
                return False
            self.c.fleet.authorize(car, visit.binding["owner"])
            return self._same(visit) and (before is not None or car not in self.c._changing)
        except (CelloError, HomeAssistantError, OSError):
            return False

    async def _send(self, visit, title, message, actions=None) -> bool:
        if self._closed or await resolve_link(self.hass, visit.binding) != visit.link:
            return False
        if self._closed or self.c.fleet.bindings.get(visit.parking.vehicle) != visit.binding:
            return False
        if actions and not self._same(visit):
            return False
        data = automatic.dashboard_data(visit.tag)
        if actions:
            data["actions"] = actions
        try:
            async with asyncio.timeout(15):
                await self.hass.services.async_call(
                    "notify",
                    visit.link["service"],
                    {"title": title, "message": message, "data": data},
                    blocking=True,
                )
            return True
        except Exception as exc:
            _LOGGER.warning("Could not send return prompt (%s)", type(exc).__name__)
            self.c.journal.record("return_to_car_failed")
            return False

    def _schedule(self, question, delay) -> None:
        car = question.visit.parking.vehicle
        self._clear(car)
        self._pending[car] = question

        async def timeout(_when):
            if self._pending.get(car) is not question:
                return
            self._timers.pop(car, None)
            self._pending.pop(car, None)
            if question.stage == "snoozed" and 0 <= monotonic() - question.deadline < 90:
                if await self._check(question.visit) and car not in self._pending:
                    await self._prompt(question.visit, "ask")

        self._timers[car] = async_call_later(self.hass, delay, timeout)

    async def _prompt(self, visit, stage) -> None:
        from .coordinator import STOP_WINDOW

        p = visit.parking
        car = p.vehicle
        confirm = stage == "confirm"
        if self._closed or not self._same(visit):
            return
        delay = min(STOP_WINDOW if confirm else _ASK_SECONDS, (p.end - _now()).total_seconds())
        if delay <= 0:
            return
        q = _Question(visit, stage, uuid4().hex, monotonic() + delay)
        self._schedule(q, delay)
        elapsed = max(0, int((_now() - p.start).total_seconds() / 60))
        title = "Cello · לאשר את סיום החניה עכשיו?" if confirm else "Cello · חזרת לרכב?"
        msg = (
            f"{vehicle_label(self.c, car)} · {self.c.location_name(p)}\n"
            f"חניה מ־{p.start:%H:%M} עד {p.end:%H:%M} · עברו {elapsed // 60}:{elapsed % 60:02d} שעות. "
        )
        if confirm:
            msg += f"החניה תיסגר לחיוב והכיסוי יסתיים מיד. האישור תקף ל־{int(delay)} שניות."
        else:
            msg += "לסיים את החניה? בלי אישור נוסף היא תישאר פעילה."
        actions = [
            {"action": f"{_PREFIX}{q.nonce}_{key}", "title": label, "authenticationRequired": True}
            for key, label in (_CONFIRM if confirm else _PROMPT).items()
        ]
        ok = await self._send(visit, title, msg, actions)
        if not ok and self._pending.get(car) is q:
            self._clear(car)
            self._last.pop(car, None)
        if ok:
            self.c.journal.record("stop_requested" if confirm else "return_to_car_asked")

    async def mobile(self, event) -> None:
        action = event.data.get("action")
        if not isinstance(action, str) or not action.startswith(_PREFIX) or self._closed:
            return
        nonce, _, choice = action[len(_PREFIX) :].partition("_")
        for car, q in list(self._pending.items()):
            if q.stage == "snoozed" or nonce != q.nonce or monotonic() >= q.deadline:
                continue
            visit = q.visit
            b = visit.binding
            if choice not in (_CONFIRM if q.stage == "confirm" else _PROMPT):
                return
            if not automatic.valid_mobile_reply(self.hass, event, b["owner"], b["phone"]):
                return
            # Consume before the first await. No double tap, stale notification or repeated webhook.
            self._clear(car)
            if not self._same(visit):
                return
            self._busy.add(car)
            try:
                if await resolve_link(self.hass, b) != visit.link or not self._same(visit):
                    return
                if choice in ("stay", "cancel"):
                    if choice == "cancel":
                        self.c.journal.record("stop_cancelled")
                elif choice == "later":
                    self._schedule(_Question(visit, "snoozed", "", monotonic() + _SNOOZE), _SNOOZE)
                    self.c.journal.record("return_to_car_snoozed")
                elif choice == "stop":
                    if await self._check(visit):
                        await self._prompt(visit, "confirm")
                    else:
                        await self._unconfirmed(visit)
                elif choice == "confirm" and monotonic() < q.deadline:
                    await self._confirm(q)
            finally:
                self._busy.discard(car)
            return

    async def _unconfirmed(self, visit):
        await self._send(
            visit,
            "Cello · לא ניתן לאמת את סיום החניה",
            "יש לבדוק את מצב החניה בלוח לפני כל פעולה נוספת.",
        )

    async def _confirm(self, q: _Question) -> None:
        from .coordinator import StopRequest

        visit = q.visit
        p = visit.parking
        owner = visit.binding["owner"]

        async def preflight(before):
            return await self._check(visit, before)

        approval = StopRequest(
            p, owner, q.deadline, _now() + timedelta(seconds=q.deadline - monotonic()), preflight
        )
        self.c.journal.record("stop_approved")
        try:
            # The normal coordinator performs the only write and checks both views again afterwards.
            result = await self.c.change(
                "stop_parking",
                {"vehicle": p.vehicle, "session_id": p.id, "confirm": True},
                approval=approval,
                user_id=owner,
                notification_source="return_to_car",
            )
        except (HomeAssistantError, CelloError, OSError):
            await self._unconfirmed(visit)
            return
        if result.get("verified") is True and result.get("app_verified") is True:
            await self._send(
                visit,
                "Cello · החניה הסתיימה",
                f"{vehicle_label(self.c, p.vehicle)} · {self.c.location_name(p)}\nסיום החניה אומת מול Cello.",
            )
        else:
            await self._unconfirmed(visit)
