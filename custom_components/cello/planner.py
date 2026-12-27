"""Owner-approved, dated and weekly starts. Only the coordinator can send a parking request."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .api import ISRAEL, CelloError
from .automatic import (
    BAD_STORAGE,
    GRACE,
    STORE_ERRORS,
    ApprovalStorageError,
    dashboard_data,
    load_approvals,
    offer_pending,
    save_approvals,
    stop_pending,
    valid_mobile_reply,
    vehicle_label,
)
from .availability import availability as check_availability
from .hours import _clock
from .plan_rates import Quote, quote
from .preferences import SpendingBlocked

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

ERRORS = (CelloError, HomeAssistantError, TimeoutError, OSError, ValueError, KeyError)
FIELDS = ("vehicle", "city_id", "zone_id", "date", "time", "weekdays", "reminder_minutes", "auto_extend")
PUBLIC = (*FIELDS, "plan_id", "revision", "location", "price", "next_at")


def _now() -> datetime:
    return datetime.now(ISRAEL)


def _terms(q: Quote) -> dict:
    return {
        "weekday": q.at.isoweekday() % 7,
        "opens": q.opens.strftime("%H:%M"),
        "closes": q.closes.strftime("%H:%M"),
        "price": q.price,
        "max_minutes": q.max_minutes,
        "tariff_id": q.tariff_id,
        "category_id": q.category_id,
    }


def _public(p: dict) -> dict:
    return {
        **{k: p[k] for k in PUBLIC if k in p},
        "weekdays": list(p["weekdays"]),
        "rates": [{k: v for k, v in r.items() if k not in ("tariff_id", "category_id")} for r in p["rates"]],
    }


def _at(p: dict) -> datetime:
    return datetime.fromisoformat(p["next_at"]).astimezone(ISRAEL)


def _wake_at(p: dict) -> datetime:
    # The reminder is an elapsed interval, even across a daylight-saving change.
    lead = p["reminder_minutes"] if p.get("reminded") is None else 0
    return _at(p).astimezone(UTC) - timedelta(minutes=lead)


def _rate(p: dict, day: date) -> dict:
    matches = [r for r in p["rates"] if r["weekday"] == day.isoweekday() % 7]
    if len(matches) != 1:
        raise ValueError
    return matches[0]


def _slot(p: dict, rate: dict) -> str:
    return rate["opens"] if p["time"] == "opening" else p["time"]


def _occurrence(p: dict, day: date) -> datetime | None:
    """Project a saved occurrence without moving a previously skipped start back into scope."""
    first = _at(p)
    if day == first.date():
        return first
    if day < first.date() or day.isoweekday() % 7 not in p["weekdays"]:
        return None
    return _clock(day, _slot(p, _rate(p, day)))


def _requested_at(args: dict) -> datetime | None:
    if "date" not in args and "time" not in args:
        return None
    day = date.fromisoformat(args["date"])
    clock = args["time"]
    at = _clock(day, clock)
    if day.isoformat() != args["date"] or not at or len(clock) != 5:
        raise ServiceValidationError("יש לבחור תאריך מלא ושעה תקינה לפי שעון ישראל.")
    return at


def _overlap(a: dict, b: dict) -> bool:
    """Compare actual weekly wall times, including one-time exceptions."""
    if a["vehicle"] != b["vehicle"] or a["plan_id"] == b.get("plan_id"):
        return False
    if not a["weekdays"] and not b["weekdays"]:
        return a["next_at"] == b["next_at"]
    if not (a["weekdays"] and b["weekdays"]):
        single, weekly = (b, a) if a["weekdays"] else (a, b)
        if _at(single) < _at(weekly):
            return False
    return any(
        x["weekday"] == y["weekday"] and _slot(a, x) == _slot(b, y) for x in a["rates"] for y in b["rates"]
    )


class Planner:
    """One timer for all plans. Persist each claim before the first possible paid request."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self.entry, self.hass = coordinator.entry, coordinator.hass
        self._lock = asyncio.Lock()
        self._plans: dict[str, dict] = {}
        self._previews: dict[str, tuple[str, float, dict]] = {}
        self._veto: set[str] = set()
        self._dispatched: str | None = None
        self._timer = None
        self._started = False

    async def load(self) -> None:
        self._store = Store(
            self.hass, 1, f"cello.planner.{self.entry.entry_id}", private=True, atomic_writes=True
        )
        try:
            plans = await load_approvals(self.hass, self._store)
            for plan_id, p in plans.items():
                if not isinstance(p, dict) or p.get("plan_id") != plan_id or not set(PUBLIC) <= p.keys():
                    raise ValueError
                if not all(isinstance(p[k], str) and p[k] for k in ("owner", "phone", "revision", "vehicle")):
                    raise ValueError
                if type(p["auto_extend"]) is not bool or not datetime.fromisoformat(p["next_at"]).tzinfo:
                    raise ValueError
                if not isinstance(p["weekdays"], list) or not isinstance(p["rates"], list):
                    raise ValueError
                if any(type(p.get(k, False)) is not bool for k in ("reminded", "sending", "claimed")):
                    raise ValueError
                _rate(p, _at(p).date())
                _wake_at(p)
            self._plans = plans
        except (*STORE_ERRORS, OverflowError) as err:
            raise ApprovalStorageError(BAD_STORAGE) from err

    def setup(self) -> None:
        self.entry.async_on_unload(self.close)
        self.entry.async_on_unload(self.hass.bus.async_listen("mobile_app_notification_action", self.mobile))
        self.entry.async_on_unload(async_at_started(self.hass, self._start))

    @callback
    def _start(self, hass) -> None:
        self._started = True
        self._arm()

    @callback
    def close(self) -> None:
        self._started = False
        self._previews.clear()
        self._dispatched = None
        self._arm()

    @callback
    def _arm(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None
        if self._started and self._plans:
            target = min(map(_wake_at, self._plans.values()))
            self._timer = async_track_point_in_utc_time(self.hass, self._wake, target)

    async def _put(self, plan_id: str, value: dict | None) -> None:
        plans = self._plans.copy()
        if value:
            plans[plan_id] = value
        else:
            del plans[plan_id]
        try:
            await save_approvals(self.hass, self._store, plans, self._plans)
        except STORE_ERRORS as err:
            self.close()
            raise ApprovalStorageError(BAD_STORAGE) from err
        self._plans = plans

    def conflicts(self, vehicle: str, day: date) -> bool:
        for p in self._plans.values():
            if p["vehicle"] == vehicle and (
                _at(p).date() == day or (_at(p).date() < day and day.isoweekday() % 7 in p["weekdays"])
            ):
                return True
        return False

    def _check(self, p: dict) -> None:
        auto = self.c.auto.for_vehicle(p["vehicle"])
        auto.check_plan(p["owner"], p["phone"], p["vehicle"], p["auto_extend"])
        if auto.status == "scheduled" and auto.state["vehicle"] == p["vehicle"]:
            day = auto._time("tomorrow_at").date()
            if _at(p).date() == day or (_at(p).date() < day and day.isoweekday() % 7 in p["weekdays"]):
                raise ServiceValidationError("כבר אושרה הפעלה לבוקר זה. בטלו אותה תחילה.")
        if any(_overlap(other, p) for other in self._plans.values()):
            raise ServiceValidationError("כבר קיים תזמון לרכב בשעה זו.")
        if _wake_at(p) <= _now():
            raise ServiceValidationError("שעת ההתחלה או התזכורת כבר חלפה. בחרו שעה מאוחרת יותר.")

    async def list_plans(self, user_id: str) -> dict:
        return {
            "plans": [
                _public(p) for p in sorted(self._plans.values(), key=_at) if user_id and p["owner"] == user_id
            ]
        }

    async def availability(self, user_id: str, args: dict) -> dict:
        """Report paid hours and collisions without arming a plan, preview or notification."""
        if not user_id:
            raise ServiceValidationError("נדרשת כניסה אישית.")
        car, city, zone = (args.get(k) for k in ("vehicle", "city_id", "zone_id"))
        if (
            car not in self.c.vehicles
            or type(city) is not int
            or type(zone) is not int
            or city not in self.c.locations
            or zone not in self.c.locations[city][1]
        ):
            raise ServiceValidationError("יש לבחור רכב, עיר ואזור תקינים.")
        location = f"{self.c.locations[city][0]} · {self.c.locations[city][1][zone]}"
        try:
            requested = _requested_at(args)
            # Read both directly: refreshing the coordinator would also wake its automations.
            sessions, rows = await asyncio.gather(self.c.client.active(), self.c.client.tariffs(city, zone))
            now = requested or _now().astimezone(ISRAEL)
            excluded = await self.c.auto._calendar(now.date())
            result = check_availability(now, city, zone, rows, excluded_dates=excluded)
        except (CelloError, TimeoutError, OSError) as err:
            raise ServiceValidationError("לא ניתן לאמת את מצב הרכב ואת שעות התשלום מול Cello.") from err
        except (KeyError, ValueError, TypeError, OverflowError) as err:
            raise ServiceValidationError("יש לבחור תאריך מלא ושעה תקינה לפי שעון ישראל.") from err
        result.update(
            as_of=now.isoformat(),
            location=location,
            active=any(s.vehicle == car for s in sessions),
            covered=False,
            existing=None,
            existing_at=None,
            exact_match=False,
            scheduled_morning=False,
        )
        if not result.get("next_at"):
            return result
        # A separate start for the same car that day supersedes the morning shortcut.
        # Only the owner may inspect the time, location, revision or kind of prior approval.
        opening = datetime.fromisoformat(result["next_at"]).astimezone(ISRAEL)
        day = opening.date()
        auto = self.c.auto.for_vehicle(car)
        if auto.status == "scheduled" and auto.state.get("vehicle") == car:
            morning = auto._time("tomorrow_at")
            if morning.date() == day:
                result["covered"] = True
                if auto.state.get("owner") == user_id:
                    result.update(
                        scheduled_morning=True,
                        existing_at=morning.isoformat(),
                        exact_match=(auto.state.get("city"), auto.state.get("zone"), morning)
                        == (city, zone, opening),
                    )
        best = None
        for plan in self._plans.values():
            if plan["vehicle"] != car or not (at := _occurrence(plan, day)):
                continue
            result["covered"] = True
            if plan["owner"] != user_id:
                continue
            same = (plan["city_id"], plan["zone_id"]) == (city, zone)
            priority = (not same, at != opening, at)
            if best is None or priority < best:
                best = priority
                result.update(
                    existing=_public(plan), existing_at=at.isoformat(), exact_match=same and at == opening
                )
        return result

    def _owned(self, owner: str, args: dict) -> dict:
        p = self._plans.get(args.get("plan_id"))
        if (
            not owner
            or not p
            or p["owner"] != owner
            or p["revision"] != args.get("revision")
            or p["revision"] == self._dispatched
        ):
            raise ServiceValidationError("התזמון השתנה או אינו זמין. יש לרענן את הרשימה.")
        return p

    async def preview(self, user_id: str, args: dict) -> dict:
        """Quote all approved days, including when the selected car has never been parked."""
        try:
            return await self._preview(user_id, args)
        except (CelloError, KeyError, ValueError, TypeError, OverflowError) as err:
            raise ServiceValidationError("לא ניתן לאמת את פרטי התזמון או התעריפים.") from err

    async def _preview(self, owner: str, args: dict) -> dict:
        if not self._started:
            raise ServiceValidationError("התזמונים אינם זמינים. בדקו את מצב הרכיב.")
        if not owner:
            raise ServiceValidationError("נדרשת כניסה אישית.")
        if "plan_id" in args or "revision" in args:
            self._owned(owner, args)
        p = {k: args[k] for k in FIELDS}
        city, zone = p["city_id"], p["zone_id"]
        weekdays = p["weekdays"]
        if (
            p["vehicle"] not in self.c.vehicles
            or type(city) is not int
            or type(zone) is not int
            or zone not in self.c.locations[city][1]
            or type(p["auto_extend"]) is not bool
            or type(p["reminder_minutes"]) is not int
            or p["reminder_minutes"] not in (0, 5, 10, 15, 30, 60)
            or not isinstance(weekdays, list)
            or any(type(d) is not int or not 0 <= d <= 6 for d in weekdays)
            or len(set(weekdays)) != len(weekdays)
        ):
            raise ServiceValidationError("יש לבדוק את הרכב, האזור, ההתראה וימי החזרה.")
        p.update(
            owner=owner,
            phone=await self.c.auto.for_vehicle(p["vehicle"]).phone_for(owner),
            weekdays=sorted(weekdays),
            location=f"{self.c.locations[city][0]} · {self.c.locations[city][1][zone]}",
        )
        if "plan_id" in args:
            p.update(plan_id=args["plan_id"], revision=args["revision"])
        start = date.fromisoformat(p["date"])
        if start.isoformat() != p["date"]:
            raise ServiceValidationError("יש לבחור תאריך מלא.")
        now = _now()
        if start < now.date() and not (weekdays and "plan_id" in p):
            raise ServiceValidationError("יש לבחור תאריך מהיום והלאה.")
        start = max(start, now.date())
        rows = await self.c.client.tariffs(city, zone)
        quotes = []
        for weekday in p["weekdays"] or [start.isoweekday() % 7]:
            day = start + timedelta(days=(weekday - start.isoweekday()) % 7)
            excluded = await self.c.auto._calendar(day)
            # A weekly subscription may start after a holiday, never on a holiday.
            while weekdays and day in excluded:
                day += timedelta(days=7)
            q = quote(day, p["time"], city, zone, rows, excluded_dates=excluded)
            if q and weekdays and q.at <= now:
                day += timedelta(days=7)
                while day in excluded:
                    day += timedelta(days=7)
                q = quote(day, p["time"], city, zone, rows, excluded_dates=excluded)
            if not q:
                raise ServiceValidationError(
                    f"ב־{day:%d/%m} לא נמצא תעריף ודאי בשעה זו. בדקו שעות תשלום, חגים וימי חזרה."
                )
            quotes.append(q)
        p.update(
            rates=[_terms(q) for q in quotes],
            price=max(q.price for q in quotes),
            next_at=min(q.at for q in quotes).isoformat(),
        )
        self._check(p)
        preview_id = uuid4().hex
        self._previews[owner] = preview_id, monotonic() + 300, p
        return {**_public(p), "preview_id": preview_id}

    async def save(self, user_id: str, args: dict) -> dict:
        preview = self._previews.get(user_id)
        if (
            not user_id
            or not preview
            or args.get("confirm") is not True
            or args.get("preview_id") != preview[0]
            or monotonic() >= preview[1]
        ):
            raise ServiceValidationError("האישור אינו בתוקף. יש לבדוק את התזמון מחדש.")
        _, deadline, p = self._previews.pop(user_id)
        revision = p.get("revision")
        if revision:
            self._owned(user_id, p)
            self._veto.add(revision)
        previous = None
        try:
            auto = self.c.auto.for_vehicle(p["vehicle"])
            async with self._lock, auto._lock:
                if revision:
                    previous = self._owned(user_id, p)
                await auto.phone_for(user_id, p["phone"])
                if not self._started or monotonic() >= deadline or p["vehicle"] not in self.c.vehicles:
                    raise ServiceValidationError("הטלפון או האישור אינם זמינים. נסו שוב.")
                self._check(p)
                plan_id = p.get("plan_id") or uuid4().hex
                await self._put(plan_id, {**p, "plan_id": plan_id, "revision": uuid4().hex})
        finally:
            if revision:
                self._veto.discard(revision)
            self._arm()
        self.c.journal.record(
            "plan_changed" if previous else "plan_weekly" if p["weekdays"] else "plan_created"
        )
        if previous and previous.get("reminded"):
            await self._notify(previous, "התזמון עודכן", "התזכורת הקודמת אינה בתוקף. המועד החדש מופיע בלוח.")
        return await self.list_plans(user_id)

    async def cancel(self, user_id: str, args: dict) -> dict:
        if args.get("confirm") is not True:
            raise ServiceValidationError("נדרש אישור לביטול התזמון.")
        p = self._owned(user_id, args)
        self._veto.add(p["revision"])
        try:
            async with self._lock:
                p = self._owned(user_id, args)
                await self._put(p["plan_id"], None)
        finally:
            self._veto.discard(p["revision"])
            self._arm()
        self.c.journal.record("plan_cancelled")
        if p.get("reminded"):
            await self._notify(p, "התזמון בוטל", "לא תתבצע הפעלה לפי התזמון שבוטל.")
        return await self.list_plans(user_id)

    async def mobile(self, event) -> None:
        """A phone can only skip this occurrence. An old reminder cannot cancel a later one."""
        if not event.context.user_id or event.context.parent_id:
            return
        for p in self._plans.values():
            if (
                p["owner"] == event.context.user_id
                and (p.get("reminded") or p.get("sending"))
                and p["revision"] != self._dispatched
                and event.data.get("action") == f"CELLO_SKIP_PLAN_{p['revision']}"
                and valid_mobile_reply(self.hass, event, p["owner"], p["phone"])
            ):
                self._veto.add(p["revision"])
                try:
                    async with self._lock:
                        if self._plans.get(p["plan_id"], {}).get("revision") == p["revision"]:
                            await self._advance(p)
                            self.c.journal.record("plan_skipped")
                            await self._notify(p, "דילוג על ההפעלה", "ההפעלה הקרובה בוטלה.")
                finally:
                    self._veto.discard(p["revision"])
                    self._arm()
                return

    async def _notify(self, p: dict, title: str, text: str, *, reminder=False) -> bool:
        title = f"Cello · {title}"
        text = f"{vehicle_label(self.c, p['vehicle'])} · {p['location']}\n{text}"
        extra = dashboard_data(f"cello_plan_{p['plan_id']}")
        persistent_notification.async_create(self.hass, text, title, extra["tag"])
        auto = self.c.auto.for_vehicle(p["vehicle"])
        try:
            await auto.phone_for(p["owner"], p["phone"])
        except ServiceValidationError:
            return False
        phone = auto._phones(p["owner"]).get(p["phone"])
        if not phone:
            return False
        if reminder:
            extra["actions"] = [
                {
                    "title": "לדלג הפעם",
                    "action": f"CELLO_SKIP_PLAN_{p['revision']}",
                    "authenticationRequired": True,
                }
            ]
        try:
            async with asyncio.timeout(12):
                await self.hass.services.async_call(
                    "notify", phone, {"title": title, "message": text, "data": extra}, blocking=True
                )
        except ERRORS:
            return False
        return True

    async def _advance(self, p: dict) -> None:
        """Consume a single occurrence, never replay missed starts after a restart."""
        if p["weekdays"]:
            start = max(_now().date(), _at(p).date() + timedelta(days=1))
            excluded = await self.c.auto._calendar(start)
            for offset in range(35):
                day = start + timedelta(days=offset)
                if day.isoweekday() % 7 not in p["weekdays"] or day in excluded:
                    continue
                at = _clock(day, _slot(p, _rate(p, day)))
                if at and at > _now():
                    updated = {**p, "next_at": at.isoformat(), "revision": uuid4().hex}
                    updated.pop("reminded", None)
                    updated.pop("claimed", None)
                    updated.pop("sending", None)
                    await self._put(p["plan_id"], updated)
                    return
        await self._put(p["plan_id"], None)

    async def _wake(self, _timestamp: datetime) -> None:
        async with self._lock:
            if not self._started:
                return
            for p in sorted(self._plans.values(), key=_wake_at):
                if self._started and _wake_at(p) <= _now() and p["revision"] not in self._veto:
                    try:
                        await self._process(p)
                    except ERRORS:
                        # A failed disk write must never lead to a payment or a retry loop.
                        self.close()
                        self.c.journal.record("plan_interrupted")
                        await self._notify(p, "התזמונים הושהו", "שמירת המצב נכשלה. בדקו את החניה ואת השרת.")
                        return
            self._arm()

    async def _process(self, p: dict) -> None:
        at = _at(p)
        now = _now()
        if now < at:
            if p.get("sending") or now - _wake_at(p) >= GRACE:
                await self._advance(p)
                self.c.journal.record("plan_no_reminder")
                await self._notify(p, "ההפעלה בוטלה", "לא ניתן היה לשלוח את התזכורת בזמן.")
                return
            await self._put(p["plan_id"], {**p, "sending": True})
            sent = await self._notify(
                p,
                "חניה מתוזמנת בקרוב",
                f"הפעלה בתשלום ב־{at:%H:%M}, {_rate(p, at.date())['price']:.2f} ₪ לשעה. אפשר לדלג הפעם.",
                reminder=True,
            )
            await self._put(p["plan_id"], {**p, "reminded": sent})
            self.c.journal.record("plan_reminder" if sent else "plan_no_reminder")
            if not sent:
                await self._advance(p)
                await self._notify(p, "ההפעלה בוטלה", "שליחת ההתראה מראש נכשלה.")
            return
        outcome = "plan_blocked"
        if p.get("claimed"):
            outcome, reason = "plan_check", "הפעלה קודמת נקטעה. בדקו את החניה ב־Cello."
        elif now.timestamp() >= at.timestamp() + GRACE.total_seconds():
            reason = "מועד ההפעלה חלף."
        elif p["reminder_minutes"] and not p.get("reminded"):
            reason = "לא נשלחה התראה מראש."
        else:
            await self._put(p["plan_id"], {**p, "claimed": True})
            try:
                outcome, reason = await self._execute(p)
            except SpendingBlocked as err:
                outcome, reason = "plan_blocked", str(err)
            except ERRORS as err:
                detail = getattr(err, "parking_reason", None) or "לא ניתן לאמת את ההפעלה."
                outcome, reason = "plan_check", f"{detail} בדקו ב־Cello. לא יישלח ניסיון חוזר."
                if offer_pending(self.c, p["vehicle"]):
                    reason = "נדרש אישור אישי נוסף. בדקו את ההצעה בלוח החניה בתוך 90 שניות."
        if p["revision"] in self._veto:
            # The owner requested cancellation or an edit before the final guard.
            return
        await self._advance(p)
        self._dispatched = None
        self.c.journal.record(outcome)
        title = {
            "plan_verified": "החניה הופעלה",
            "plan_check": "נדרשת בדיקה",
            "plan_blocked": "החניה לא הופעלה",
        }[outcome]
        await self._notify(p, title, reason)

    async def _execute(self, p: dict) -> tuple[str, str]:
        at = _at(p)
        city, zone = p["city_id"], p["zone_id"]
        owner, phone = p["owner"], p["phone"]
        auto = self.c.auto.for_vehicle(p["vehicle"])
        user = await self.hass.auth.async_get_user(owner)
        if not user or not user.is_active or not user.is_admin:
            return "plan_blocked", "הרשאת התזמון אינה בתוקף."
        await self.c.async_refresh()
        if not self.c.last_update_success:
            return "plan_blocked", "לא ניתן לאמת את מצב החניה."
        if any(s.vehicle == p["vehicle"] for s in self.c.data):
            return "plan_blocked", "כבר קיימת חניה לרכב. החניה הקיימת לא שונתה."
        if p["vehicle"] not in await self.c.client.vehicles():
            return "plan_blocked", "הרכב אינו זמין בחשבון."
        places = await self.c.client.locations()
        if p["location"] != f"{places[city][0]} · {places[city][1][zone]}":
            return "plan_blocked", "פרטי האזור השתנו."
        rows = await self.c.client.tariffs(city, zone)
        excluded = await self.c.auto._calendar(at.date())
        q = quote(at.date(), p["time"], city, zone, rows, excluded_dates=excluded)
        if not q or q.at != at or _terms(q) != _rate(p, at.date()):
            return "plan_blocked", "לא ניתן לאמת את התעריף או את שעות התשלום שאושרו."

        deadline = min(at.timestamp() + GRACE.total_seconds(), q.closes.timestamp())

        def permitted(before) -> bool:
            return (
                before is None
                and user.is_active
                and user.is_admin
                and self._started
                and p["revision"] not in self._veto
                and not stop_pending(self.c, p["vehicle"])
                and not offer_pending(self.c, p["vehicle"])
                and at.timestamp() <= _now().timestamp() < deadline
                and phone in auto._phones(owner)
            )

        def before_send(before) -> bool:
            if permitted(before):
                self._dispatched = p["revision"]
                return True
            return False

        if not permitted(None):
            return "plan_blocked", "תנאי ההפעלה השתנו. יש לבדוק את החניה."
        params = {
            "vehicle": p["vehicle"],
            "city_id": city,
            "zone_id": zone,
            "confirm": True,
            "expected_tariff": q.tariff_id,
            "expected_price": q.price,
            "expected_close": q.closes.isoformat(),
        }
        result = await auto.start_planned(owner, phone, params, p["auto_extend"], before_send)
        if not result.get("verified") or not result.get("app_verified"):
            return "plan_check", "ההפעלה לא אומתה. בדקו את מצב החניה ב־Cello."
        end = datetime.fromisoformat(result["parking"]["ends"]).astimezone(ISRAEL)
        return "plan_verified", f"ההפעלה המתוזמנת אומתה מול Cello. החניה פעילה עד {end:%H:%M}."
