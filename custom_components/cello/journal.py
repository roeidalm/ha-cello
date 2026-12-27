"""Local event codes and owner-scoped alerts when live parking data stops arriving."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING

from homeassistant.core import ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import Parking
from .automatic import dashboard_data
from .car_links import mobile_phone, person_matches
from .const import POLL_SECONDS

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

_LOGGER = logging.getLogger(__name__)
LIMIT = 100
STALE = timedelta(seconds=2 * POLL_SECONDS + 30)
TARIFF_WARNING = "התעריף בפועל לא אומת. ייתכן שהחניה פעילה. יש לבדוק ב־Cello לפני פעולה נוספת."
EXTENSION_REASONS = {
    "tariff": TARIFF_WARNING,
    "restart_tariff": "החניה הקודמת הסתיימה. " + TARIFF_WARNING,
    "stop_unknown": "סיום החניה לא אומת. לא נשלחה בקשה להפעלה מחדש. יש לבדוק מיד ב־Cello.",
    "restart_unknown": "החניה הקודמת הסתיימה. לא אומתה הארכה. יש לבדוק מיד את מצב החניה ב־Cello.",
    "http": "לא התקבל מענה תקין משרת ההארכות של Cello.",
    "provider": "Cello החזירה שגיאה בבקשת ההארכה.",
    "park": "Cello החזירה קוד חניה שאינו מאשר הארכה.",
    "free": "Cello דיווחה שהחניה ללא תשלום. יש לבדוק את השילוט.",
    "no_session": "בתשובת Cello לא התקבל אישור חניה מעודכן.",
    "unavailable": "אחד ממקורות המידע של Cello לא היה זמין לאימות ההארכה.",
    "disagree": "שני מקורות המידע של Cello הציגו פרטי חניה שונים.",
    "request": "לא התקבל אישור תקין לבקשת ההארכה.",
    "changed": "פרטי החניה השתנו. אין אישור להארכת החניה המקורית.",
    "pending": "Cello ענתה לבקשה, אך שעת הסיום עדיין לא השתנתה.",
    "progress": "Cello מדווחת על חניה פעילה ללא שינוי בשעת הסיום.",
    "unchanged": "שעת הסיום בשני מקורות המידע של Cello עדיין לא השתנתה.",
}
# Strict allowlist. Never persist an exception message, service arguments or identifiers.
EVENTS = {
    "payment_verified": ("ok", "אישור התשלום בחניון אומת ב־Cello"),
    "subscriptions_verified": ("ok", "השינוי במנוי החניון אומת ב־Cello"),
    "tolls_verified": ("ok", "השינוי ברישום לכבישי אגרה אומת ב־Cello"),
    "checkout_unknown": ("error", "פעולה בחניונים או באגרות לא אומתה. בדקו ב־Cello לפני פעולה נוספת."),
    "start_tariff_unverified": ("error", TARIFF_WARNING),
    "vehicle_add": ("ok", "הוספת רכב אומתה ב־Cello"),
    "vehicle_rename": ("ok", "שינוי כינוי אומת ב־Cello"),
    "vehicle_delete": ("ok", "הסרת רכב אומתה ב־Cello"),
    "vehicle_pending": ("info", "בקשה להוספת רכב ממתינה לאישור"),
    "vehicle_unverified": ("warning", "שינוי ברשימת הרכבים לא אומת. יש לרענן לפני ניסיון נוסף"),
    "auth_expired": ("error", "יש לחדש את הכניסה ל־Cello"),
    "stop_requested": ("info", "הוגשה בקשת סיום לאישור אישי"),
    "stop_cancelled": ("info", "בקשת הסיום בוטלה"),
    "stop_expired": ("warning", "תוקף בקשת הסיום פג"),
    "stop_approved": ("info", "התקבל אישור אישי לסיום"),
    "return_to_car_asked": ("info", "נשלחה שאלה על סיום החניה בעקבות חזרה לרכב"),
    "return_to_car_failed": ("warning", "לא ניתן היה להשלים את בדיקת החזרה לרכב. בדקו את מצב החניה"),
    "return_to_car_snoozed": ("info", "התזכורת על חזרה לרכב נדחתה בחמש דקות"),
    "offer_cancelled": ("info", "ההצעה של Cello נדחתה"),
    "offer_expired": ("warning", "תוקף ההצעה של Cello פג"),
    "offer_approved": ("info", "ההצעה של Cello אושרה"),
    "auto_enabled": ("ok", "תזכורות הארכה הופעלו"),
    "auto_disabled": ("info", "תזכורות הארכה כובו"),
    "auto_reminder": ("info", "נשלחה תזכורת בלבד. לא התקבל אישור להארכה"),
    "auto_asking": ("info", "נשלחה שאלת הארכה"),
    "auto_approved": ("ok", "התקבל אישור להארכה במועד שנקבע"),
    "auto_default": ("info", "לא התקבלה תשובה להארכה. החלה בדיקה לפני ביצוע"),
    "auto_skipped": ("info", "דילוג על ההארכה הקרובה"),
    "auto_final": ("info", "סוף שעות התשלום מתקרב. אין הארכה נוספת"),
    "auto_offer": ("info", "נשלחה הצעת תזמון לפתיחה הבאה"),
    "auto_offer_failed": ("warning", "שליחת ההצעה לטלפון נכשלה. ניתן לאשר בלוח החניה"),
    "auto_scheduled": ("ok", "הפעלה לבוקר אושרה"),
    "auto_cancelled": ("info", "הפעלה לבוקר בוטלה"),
    "auto_unanswered": ("info", "לא התקבל אישור להפעלה בבוקר"),
    "auto_covered": ("info", "כבר קיים תזמון לרכב באותו יום"),
    "auto_blocked": ("error", "הפעולה האוטומטית נעצרה. יש לבדוק ב־Cello"),
    "auto_follow_on": ("ok", "חניה חדשה באותו מקום אומתה בשני מקורות ב־Cello"),
    "auto_extended_late": ("ok", "שעת סיום מאוחרת יותר אומתה בבדיקה חוזרת מול Cello"),
    "plan_created": ("ok", "אושר תזמון חד־פעמי"),
    "plan_weekly": ("ok", "אושר תזמון שבועי"),
    "plan_changed": ("ok", "התזמון עודכן"),
    "plan_cancelled": ("info", "התזמון בוטל"),
    "plan_skipped": ("info", "דילוג על ההפעלה הקרובה"),
    "plan_reminder": ("info", "נשלחה תזכורת להפעלה מתוזמנת"),
    "plan_no_reminder": ("warning", "התזכורת לא נשלחה בזמן. ההפעלה בוטלה"),
    "plan_interrupted": ("error", "הפעלת התזמונים הושהתה עקב שגיאת שמירה"),
    "plan_blocked": ("warning", "הפעלה מתוזמנת לא בוצעה"),
    "plan_check": ("error", "הפעלה מתוזמנת דורשת בדיקה ב־Cello"),
    "plan_verified": ("ok", "הפעלה מתוזמנת אומתה"),
    "offline": ("error", "אבד הקשר עם Cello בזמן חניה"),
    "online": ("ok", "הקשר עם Cello חודש"),
    "alert_failed": ("warning", "שליחת עדכון התקשורת לטלפון נכשלה"),
    "cap_blocked": ("warning", "הפעולה נחסמה בבדיקת מגבלת ההוצאה"),
    "limits_changed": ("info", "מגבלות ההוצאה עודכנו"),
}
EVENTS.update({f"extension_{key}": ("warning", label) for key, label in EXTENSION_REASONS.items()})
for _action, _label in (
    ("start_parking", "הפעלת חניה"),
    ("extend_parking", "הארכת חניה"),
    ("stop_parking", "סיום חניה"),
):
    EVENTS.update(
        {
            f"{_action}_checking": ("info", f"{_label} · התחיל ביצוע"),
            f"{_action}_confirmation_required": ("warning", f"{_label} · נדרש אישור נוסף מ־Cello"),
            f"{_action}_verified": ("ok", f"{_label} · אומת מול שני מקורות ב־Cello"),
            f"{_action}_unverified": ("error", f"{_label} · התוצאה לא אומתה. יש לבדוק ב־Cello"),
            f"{_action}_blocked": ("warning", f"{_label} · הבדיקה המקדימה לא עברה"),
        }
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _parse(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _fingerprint(owner: str, phone: str, vehicle: str) -> str:
    """A changed owner, phone or car cannot inherit an earlier alert after reload."""
    return sha256("\0".join((owner, phone, vehicle)).encode()).hexdigest()


class Journal:
    """Observe only. Every alert is informational, with no mobile actions or parking requests."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self.hass, self.entry = coordinator.hass, coordinator.entry
        self._store = None
        self._write = asyncio.Lock()
        self._alerts = asyncio.Lock()
        self._dirty = self._queued = False
        self._rows: list[tuple[datetime, str]] = []
        self._last_ok: datetime | None = None
        self._since: datetime | None = None
        self._until: datetime | None = None
        self._active: dict[str, datetime] | None = None  # Memory only, as with coordinator.data.
        self._routes: dict[str, datetime] = {}
        self._sent: dict[str, bool] = {}
        self._recover_until: datetime | None = None
        self._closed = False
        self.auth_issue = False

    async def load(self) -> None:
        self._store = Store(self.hass, 1, f"cello.journal.{self.entry.entry_id}", private=True)
        try:
            data = await self._store.async_load()
        except (HomeAssistantError, ValueError, OSError):
            _LOGGER.warning("Unable to load Cello activity history")
            return
        if not isinstance(data, dict):
            return
        self.auth_issue = data.get("auth_issue") is True
        self._last_ok = _parse(data.get("last_ok"))
        self._since = _parse(data.get("since"))
        self._until = _parse(data.get("until"))
        if self._since is None:
            self._recover_until = _parse(data.get("recover_until"))
        if isinstance(rows := data.get("events"), list):
            for row in rows[:LIMIT]:
                if (
                    isinstance(row, list)
                    and len(row) == 2
                    and isinstance(row[1], str)
                    and row[1] in EVENTS
                    and (at := _parse(row[0]))
                ):
                    self._rows.append((at, row[1]))
        routes, sent = data.get("routes"), data.get("sent")
        for key in self._bindings():
            if isinstance(routes, dict) and (end := _parse(routes.get(key))):
                self._routes[key] = end
            if (
                (self._since or self._recover_until)
                and isinstance(sent, dict)
                and type(sent.get(key)) is bool
            ):
                self._sent[key] = sent[key]

    def setup(self) -> None:
        cancel = async_track_time_interval(self.hass, self.watchdog, timedelta(seconds=30))
        self.entry.async_on_unload(cancel)

    def _snapshot(self) -> dict:
        return {
            "events": [[at.isoformat(), event] for at, event in self._rows],
            "last_ok": _iso(self._last_ok),
            "since": _iso(self._since),
            "auth_issue": self.auth_issue,
            "until": _iso(self._until),
            "routes": {key: end.isoformat() for key, end in self._routes.items()},
            "sent": self._sent.copy(),
            "recover_until": _iso(self._recover_until),
        }

    async def _flush(self) -> None:
        async with self._write:
            while self._store and self._dirty:
                self._dirty = False
                try:
                    await self._store.async_save(self._snapshot())
                except (HomeAssistantError, OSError, ValueError):
                    # Never propagate a log write failure into a parking transaction.
                    self._dirty = True
                    _LOGGER.warning("Unable to save Cello activity history")
                    break

    async def close(self) -> None:
        self._closed = True
        async with self._alerts:
            self._dirty = True
            await self._flush()
            self._store = None

    @callback
    def record(self, event: str) -> None:
        if self._closed or event not in EVENTS:
            return
        self._rows.insert(0, (_now(), event))
        del self._rows[LIMIT:]
        self._dirty = True
        if self._store and not self._queued:
            self._queued = True
            self.entry.async_create_background_task(self.hass, self._save(), "Cello activity")

    async def _save(self) -> None:
        try:
            await self._flush()
        finally:
            self._queued = False

    def _bindings(self) -> dict[str, tuple[str, str, str]]:
        # An explicit binding takes precedence over automatic and detection preferences.
        bindings = {}
        assigned = [dict(pair, vehicle=car) for car, pair in self.c.fleet.bindings.items()]
        # Do not fall back to a saved renewal or planner profile for a reassigned Person.
        unavailable = {
            pair["vehicle"]
            for pair in assigned
            if pair.get("person") and not person_matches(self.hass, pair["owner"], pair["person"])
        }
        for profile in (
            *assigned,
            *self.c.auto.states,
            self.c.simulation.profile,
            *self.c.planner._plans.values(),
        ):
            owner, phone, car = (profile.get(k) for k in ("owner", "phone", "vehicle"))
            if (
                all(isinstance(v, str) and v for v in (owner, phone, car))
                and car not in bindings
                and car not in unavailable
            ):
                bindings[car] = owner, phone, car
        return {_fingerprint(*p): p for p in bindings.values()}

    def _recipients(self) -> dict[str, datetime]:
        # A single owner can have two active cars but needs just one outage alert.
        recipients = {}
        for key, (owner, phone, car) in self._bindings().items():
            end = (self._active or {}).get(car)
            previous = recipients.get((owner, phone))
            if end and (not previous or end > previous[1]):
                recipients[owner, phone] = key, end
        return dict(recipients.values())

    def _service(self, owner: str, phone: str) -> str | None:
        pair = mobile_phone(self.hass, owner, phone)
        return pair[1] if pair else None

    async def _admin(self, owner) -> bool:
        user = await self.hass.auth.async_get_user(owner) if owner else None
        return bool(user and user.is_active and user.is_admin)

    async def read(self, call: ServiceCall) -> dict:
        owner = call.context.user_id
        if call.context.parent_id or not await self._admin(owner):
            raise ServiceValidationError("היומן זמין בכניסה אישית מחשבון מנהל.")
        return {
            "status": "offline" if self._since else "online" if self._last_ok else "unknown",
            "last_ok": _iso(self._last_ok),
            "since": _iso(self._since),
            "alerts": any(
                user == owner and self._service(user, phone)
                for user, phone, _car in self._bindings().values()
            ),
            "entries": [
                {"at": at.isoformat(), "label": EVENTS[code][1], "status": EVENTS[code][0]}
                for at, code in self._rows
            ],
        }

    async def _notify(self, key: str, restored: bool) -> None:
        binding = self._bindings().get(key)
        if not binding:
            return
        owner, phone, _ = binding
        if not await self._admin(owner) or not (service := self._service(owner, phone)):
            return
        # Claim both outage and recovery pushes before dispatch, even across reloads.
        if restored:
            self._sent.pop(key, None)
        else:
            self._sent[key] = False
        self._dirty = True
        await self._flush()
        if (
            self._closed
            or not await self._admin(owner)
            or self._bindings().get(key) != binding
            or self._service(owner, phone) != service
        ):
            return
        title = "הקשר עם Cello חודש" if restored else "אבד הקשר עם Cello בזמן חניה"
        message = (
            "נתוני החניה התקבלו שוב. יש לבדוק את מצב החניה בלוח."
            if restored
            else "לא ניתן לאמת את מצב החניה. תזכורת או הארכה שאושרה עלולה להיכשל. בדקו את החניה בהקדם."
        )
        if not restored and self.auth_issue:
            title = "Cello · נדרשת כניסה מחדש"
            message = "יש לחדש את החיבור ל־Cello בהגדרות האינטגרציה ולבדוק חניות פעילות ותזמונים."
        try:
            async with asyncio.timeout(5):
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {
                        "title": title,
                        "message": message,
                        "data": dashboard_data(f"cello_connection_{self.entry.entry_id}"),
                    },
                    blocking=True,
                )
        except Exception:
            # Third-party notification errors cannot affect a verified parking action.
            self.record("alert_failed")
        else:
            if not restored:
                self._sent[key] = True
                self._dirty = True

    async def watchdog(self, _now_event) -> None:
        await self.failed(silent=True)

    async def failed(self, *, silent=False, auth=False) -> None:
        """Limit outage alerts to active cars. Expired credentials also affect future plans."""
        async with self._alerts:
            now = _now()
            if self._closed or (silent and (not self._last_ok or now - self._last_ok < STALE)):
                return
            if not self._since:
                # A phone may have been linked since the previous successful poll.
                if self._active is not None:
                    self._routes = self._recipients()
                self._recover_until = None
                self._sent.clear()
                self._since = now
                self._dirty = True
                if self._until and self._until > now:
                    self.record("offline")
            if auth and not self.auth_issue:
                self.auth_issue = True
                self._dirty = True
                if not self._until or self._until <= now:
                    self.record("auth_expired")
                self._sent.clear()
            if self.auth_issue:
                # Also alert an idle driver before a future schedule fails. One push per phone.
                bindings = self._bindings()
                sent = {pair[:2] for k, pair in bindings.items() if k in self._sent}
                for key, pair in bindings.items():
                    if pair[:2] not in sent:
                        await self._notify(key, False)
                        sent.add(pair[:2])
            else:
                for key, end in self._routes.items():
                    if key not in self._sent and end > now:
                        await self._notify(key, False)
            await self._flush()

    async def connected(self, sessions: list[Parking]) -> None:
        """Avoid writing unchanged, successful minute polls to flash."""
        async with self._alerts:
            if self._closed:
                return
            now = _now()
            self._active = {p.vehicle: p.end for p in sessions if p.minutes > 0 and p.end > now}
            until = max(self._active.values(), default=None)
            routes = self._recipients()
            if self._last_ok is None or self._since or (until, routes) != (self._until, self._routes):
                self._dirty = True
            self._last_ok = now
            if self._since:
                if self.auth_issue or (self._until and self._until > self._since):
                    self.record("online")
                self._since = None
                self.auth_issue = False
                self._sent = {key: True for key, delivered in self._sent.items() if delivered}
                self._recover_until = now + timedelta(minutes=5) if self._sent else None
            self._until, self._routes = until, routes
            if self._recover_until:
                # At startup the mobile integration may load after the first valid poll.
                if self._recover_until > now:
                    for key in list(self._sent):
                        await self._notify(key, True)
                if not self._sent or now >= self._recover_until:
                    self._sent.clear()
                    self._recover_until = None
                    self._dirty = True
            await self._flush()
