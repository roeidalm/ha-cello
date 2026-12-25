"""Personal dashboard controls for the Cello vehicle list and local owner bindings."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import voluptuous as vol
from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store

from .api import CelloError, _rows
from .planning_services import CONSENT
from .preferences import _has_storage
from .simulation import _phone
from .vehicles_api import change_vehicle, list_vehicles, normalize_nickname, normalize_vehicle

if TYPE_CHECKING:
    from .coordinator import CelloCoordinator

CAR = {vol.Required("vehicle"): str}
FLEET_SERVICES = {
    "fleet": {},
    "renewal_action": {
        **CAR,
        **CONSENT,
        vol.Required("expected_at"): str,
        vol.Required("action"): vol.In(("skip", "tomorrow", "cancel")),
    },
    "vehicle_preview": {
        **CAR,
        vol.Required("operation"): vol.In(("add", "rename", "delete")),
        vol.Optional("nickname"): str,
    },
    "vehicle_commit": {vol.Required("preview_id"): str, **CONSENT},
    "vehicle_settings": {
        **CAR,
        **CONSENT,
        vol.Optional("default_vehicle"): bool,
        vol.Optional("phone_id"): str,
    },
    "set_renewal": {**CAR, **CONSENT, vol.Required("enabled"): bool},
}
BUSY = "מתבצעת פעולה אחרת לרכב. יש לרענן ולנסות שוב."
STALE = "נתוני הרכבים השתנו או שהאישור פג. יש לבדוק ולאשר שוב."
OWNER = "הרכב משויך למשתמש אחר. יש לבדוק את השיוך במסך הרכבים."
BAD_STORE = "לא ניתן לאמת את שיוכי הרכבים. יש לבדוק את האחסון בשרת."
LABELS = {"add": "הוספת רכב", "rename": "עדכון כינוי", "delete": "הסרת רכב"}
STORE_ERRORS = (HomeAssistantError, ValueError, TypeError, OSError, NotImplementedError)


@dataclass(frozen=True, repr=False)
class Review:
    key: str
    operation: str
    vehicle: str
    nickname: str
    catalog: dict
    deadline: float


def _decode(data: dict) -> tuple[dict, dict]:
    if not isinstance(data, dict) or set(data) != {"defaults", "bindings"}:
        raise ValueError
    defaults, bindings = data["defaults"], data["bindings"]
    if not isinstance(defaults, dict) or not isinstance(bindings, dict):
        raise ValueError
    for owner, car in defaults.items():
        if not all(isinstance(v, str) and v for v in (owner, car)):
            raise ValueError
    for car, binding in bindings.items():
        if not isinstance(binding, dict) or set(binding) != {"owner", "phone"}:
            raise ValueError
        if not all(isinstance(v, str) and v for v in (car, *binding.values())):
            raise ValueError
    return defaults, bindings


class Fleet:
    """The coordinator lock serializes write preflights against parking requests."""

    def __init__(self, coordinator: CelloCoordinator):
        self.c = coordinator
        self._store = None
        self._failed = False
        self.defaults: dict[str, str] = {}
        self.bindings: dict[str, dict] = {}
        self._reviews: dict[str, Review] = {}
        self.mutating: set[str] = set()

    async def load(self) -> None:
        self._store = Store(
            self.c.hass, 1, f"cello.fleet.{self.c.entry.entry_id}", private=True, atomic_writes=True
        )
        try:
            data = await self._store.async_load()
            if data is None:
                if await self.c.hass.async_add_executor_job(_has_storage, self._store.path):
                    raise ValueError
                data = {"defaults": {}, "bindings": {}}
            self.defaults, self.bindings = _decode(data)
        except STORE_ERRORS as err:
            raise HomeAssistantError(BAD_STORE) from err

    async def _save(self, defaults: dict, bindings: dict) -> None:
        if (defaults, bindings) == (self.defaults, self.bindings):
            return
        try:
            await self._store.async_save({"defaults": defaults, "bindings": bindings})
            if _decode(await self._store.async_load()) != (defaults, bindings):
                raise ValueError
        except STORE_ERRORS as err:
            self._failed = True
            raise HomeAssistantError(BAD_STORE) from err
        self.defaults, self.bindings = defaults, bindings

    def authorize(self, vehicle: str, user_id: str | None) -> None:
        if self._failed:
            raise ServiceValidationError(BAD_STORE)
        if vehicle in self.mutating:
            raise ServiceValidationError(BUSY)
        if (binding := self.bindings.get(vehicle)) and binding["owner"] != user_id:
            raise ServiceValidationError(OWNER)

    async def _phones(self) -> list[dict]:
        hass = self.c.hass
        phones = []
        for app in hass.config_entries.async_entries("mobile_app"):
            owner = app.data.get("user_id")
            if not owner or app.disabled_by:
                continue
            user = await hass.auth.async_get_user(owner)
            if not user or not user.is_active or not user.is_admin:
                continue
            if pair := _phone(hass, owner, app.entry_id):
                phones.append(
                    {
                        "user_id": owner,
                        "phone_id": app.entry_id,
                        "user_name": user.name or "",
                        "phone_name": app.data["device_name"],
                        "service": pair[1],
                    }
                )
        return phones

    async def check_owner(self, vehicle: str, user_id: str) -> dict | None:
        self.authorize(vehicle, user_id)
        binding = self.bindings.get(vehicle)
        if not binding:
            return None
        choices = await self._phones()
        self.authorize(vehicle, user_id)
        for phone in choices:
            if (phone["user_id"], phone["phone_id"]) == (user_id, binding["phone"]) and (
                binding == self.bindings.get(vehicle)
            ):
                return phone
        raise ServiceValidationError("האייפון המשויך לרכב אינו זמין. יש לבדוק את השיוך.")

    def _dependencies(self, vehicle: str) -> list[dict]:
        return [
            row
            for row in (*self.c.auto.states, self.c.simulation.profile, *self.c.planner._plans.values())
            if row.get("vehicle") == vehicle
        ]

    def _blocked(self, vehicle: str) -> str:
        c = self.c
        if not c.last_update_success:
            return "יש לוודא שהחיבור ל־Cello פעיל."
        if any(p.vehicle == vehicle for p in c.data or []):
            return "יש חניה פעילה לרכב."
        if any(plan.get("vehicle") == vehicle for plan in c.planner._plans.values()):
            return "יש לבטל קודם את התזמונים של הרכב."
        if c.auto.for_vehicle(vehicle).enabled:
            return "יש לבדוק אם נקבעה הפעלה לבוקר ולכבות את תזכורות ההארכה."
        if c.simulation.profile.get("vehicle") == vehicle:
            return "יש לכבות קודם את זיהוי החניה של הרכב."
        if c.has_offer(vehicle):
            return "ממתינה הצעת חניה לאישור."
        if (c.stop_request and c.stop_request.parking.vehicle == vehicle) or vehicle in c._changing:
            return BUSY
        return ""

    async def read(self, owner: str) -> dict:
        c = self.c
        phones = await self._phones()
        catalog = getattr(c.client, "catalog", None) or {}
        names = {r["vehicle"]: r["nickname"] for r in catalog.get("vehicles", [])}
        default = self.defaults.get(owner)
        cars = []
        for vehicle in c.vehicle_choices:
            active = next((p for p in c.data or [] if p.vehicle == vehicle), None)
            auto = c.auto.for_vehicle(vehicle)
            binding = self.bindings.get(vehicle, {})
            reason = self._blocked(vehicle)
            if binding and binding["owner"] != owner:
                reason = OWNER
            if vehicle not in c.vehicles:
                reason = "הרכב אינו מופיע ברשימת הרכבים של Cello."
            cars.append(
                {
                    "vehicle": vehicle,
                    "nickname": names.get(vehicle, ""),
                    "active": c.session_details(active) if active else None,
                    "auto": {
                        **auto.attributes,
                        "status": auto.status,
                        "enabled": auto.enabled,
                        "can_skip": auto.can_skip,
                    },
                    "assigned_user": binding.get("owner"),
                    "phone_id": binding.get("phone"),
                    "removable": not reason,
                    "reason": reason,
                    "totals": asdict(c.stats.summary(c.data or [], vehicle)),
                }
            )
        return {
            "cars": cars,
            "pending": catalog.get("pending") or [],
            "default_vehicle": default if default in c.vehicles else None,
            "phones": [{k: v for k, v in p.items() if k != "service"} for p in phones],
            "user_id": owner,
            "auth_issue": c.journal.auth_issue,
        }

    @contextmanager
    def _reserve(self, vehicle: str):
        """Don't wait on locks held by a plan or renewal that itself needs the coordinator."""
        c = self.c
        if (
            vehicle in self.mutating
            or vehicle in c._changing
            or any(
                lock.locked()
                for lock in (c.planner._lock, c.auto.for_vehicle(vehicle)._lock, c.simulation._lock)
            )
        ):
            raise ServiceValidationError(BUSY)
        self.mutating.add(vehicle)
        try:
            yield
        finally:
            self.mutating.discard(vehicle)

    async def _check_inactive(self, vehicle: str) -> None:
        if reason := self._blocked(vehicle):
            raise ServiceValidationError(reason)
        client = self.c.client
        sessions, doc = await asyncio.gather(client.active(), client._request("App/GetStatus", fresh=True))
        app_sessions = client._parse_active(_rows(doc, "ActiveParkingSessions"))
        lots = _rows(doc, "ActiveParkingLotSessions")
        if any(p.vehicle == vehicle for p in sessions + app_sessions):
            raise ServiceValidationError("זוהתה חניה פעילה לרכב ב־Cello.")
        for lot in lots:
            plate = lot.get("CarNumber") or lot.get("VehicleNumber")
            if not isinstance(plate, str) or not plate.strip() or normalize_vehicle(plate) == vehicle:
                raise ServiceValidationError("זוהתה חניה בחניון. יש לבדוק את מצב הרכב ב־Cello.")

    async def preview(self, owner: str, data: dict) -> dict:
        self._reviews.pop(owner, None)
        op = data["operation"]
        vehicle = normalize_vehicle(data["vehicle"])
        name = normalize_nickname(data.get("nickname", ""))
        self.authorize(vehicle, owner)
        if op == "delete" and name:
            raise ServiceValidationError(STALE)
        catalog = await list_vehicles(self.c.client)
        cars = {row["vehicle"]: row["nickname"] for row in catalog["vehicles"]}
        if catalog["pending"] is None or any(
            vehicle in (p["vehicle"], p.get("replacing_vehicle")) for p in catalog["pending"]
        ):
            raise ServiceValidationError("יש לבדוק בקשות רכב ממתינות ב־Cello.")
        if op == "add":
            if vehicle in cars or vehicle in self.c.vehicle_choices:
                raise ServiceValidationError("הרכב כבר קיים בחשבון.")
            if self._dependencies(vehicle) or vehicle in self.bindings:
                raise ServiceValidationError("נשאר שיוך קודם לרכב. יש לבדוק אותו תחילה.")
        elif vehicle not in cars or vehicle not in self.c.vehicles:
            raise ServiceValidationError(STALE)
        elif op == "rename" and cars[vehicle] == name:
            raise ServiceValidationError("הכינוי זהה לכינוי הקיים.")
        elif op == "delete":
            await self._check_inactive(vehicle)
        key = uuid4().hex
        self._reviews[owner] = Review(key, op, vehicle, name, catalog, monotonic() + 90)
        message = f"{LABELS[op]} · {vehicle}"
        if op != "delete":
            message += f" · {name or 'ללא כינוי'}"
        else:
            message += " · הרכב יוסר מחשבון Cello ומברירות המחדל של הבית."
        return {"preview_id": key, "operation": op, "vehicle": vehicle, "nickname": name, "message": message}

    async def commit(self, owner: str, key: str) -> dict:
        review = self._reviews.get(owner)
        if not review or review.key != key or monotonic() >= review.deadline:
            raise ServiceValidationError(STALE)
        del self._reviews[owner]
        car, op = review.vehicle, review.operation
        self.authorize(car, owner)
        c = self.c
        with self._reserve(car):
            if op == "delete":
                await self._check_inactive(car)
            if op == "add" and (self._dependencies(car) or car in self.bindings):
                raise ServiceValidationError(STALE)

            def check_deadline():
                if monotonic() >= review.deadline:
                    raise ServiceValidationError(STALE)

            check_deadline()
            try:
                catalog = await change_vehicle(
                    c.client, op, car, review.nickname, expected=review.catalog, before_send=check_deadline
                )
            except CelloError:
                c._catalog_at = float("-inf")
                c.journal.record("vehicle_unverified")
                raise
            c.client.catalog = catalog
            c.vehicles = sorted(r["vehicle"] for r in catalog["vehicles"])
            pending = op == "add" and car not in c.vehicles
            if c.vehicle not in c.vehicle_choices:
                c.vehicle = c.vehicle_choices[0] if len(c.vehicle_choices) == 1 else None
            c.journal.record("vehicle_pending" if pending else f"vehicle_{op}")
            c.async_update_listeners()
            if op == "delete":
                await self._save(
                    {user: v for user, v in self.defaults.items() if v != car},
                    {v: pair for v, pair in self.bindings.items() if v != car},
                )
            return {
                "verified": not pending,
                "pending": pending,
                "vehicle": car,
                "message": "ממתין לאישור ב־Cello." if pending else "השינוי אומת ברשימת הרכבים של Cello.",
            }

    async def settings(self, vehicle: str, owner: str, data: dict) -> None:
        if not {"default_vehicle", "phone_id"}.intersection(data):
            raise ServiceValidationError("יש לבחור ברירת מחדל או אייפון.")
        defaults, bindings = self.defaults.copy(), self.bindings.copy()
        if "default_vehicle" in data:
            if data["default_vehicle"]:
                defaults[owner] = vehicle
            elif defaults.get(owner) == vehicle:
                defaults.pop(owner)
            else:
                raise ServiceValidationError(STALE)
        if "phone_id" in data:
            phone = data["phone_id"]
            pair = None
            if phone:
                row = next((p for p in await self._phones() if p["phone_id"] == phone), None)
                if not row:
                    raise ServiceValidationError("לא נמצא אייפון זמין של מנהל פעיל.")
                pair = {"owner": row["user_id"], "phone": phone}
            if pair != bindings.get(vehicle):
                current = bindings.get(vehicle)
                if current and current["owner"] != owner:
                    previous = await self.c.hass.auth.async_get_user(current["owner"])
                    if previous and previous.is_active and previous.is_admin:
                        raise ServiceValidationError(OWNER)
                with self._reserve(vehicle):
                    if (
                        not self.c.last_update_success
                        or any(p.vehicle == vehicle for p in self.c.data or [])
                        or self.c.has_offer(vehicle)
                    ):
                        raise ServiceValidationError("יש להמתין עד שאין חניה או הצעה פעילה לרכב.")
                    if any(
                        not pair or any(d[k] != v for k, v in pair.items())
                        for d in self._dependencies(vehicle)
                    ):
                        raise ServiceValidationError("שיוך אחר נמצא בשימוש בהארכה, בתזמון או בזיהוי חניה.")
                    if pair:
                        bindings[vehicle] = pair
                    else:
                        bindings.pop(vehicle)
                    await self._save(defaults, bindings)
                    return
        await self._save(defaults, bindings)

    async def action(self, call: ServiceCall) -> dict:
        owner, data = call.context.user_id, call.data
        if call.service == "fleet":
            return await self.read(owner)
        if self._failed:
            raise ServiceValidationError(BAD_STORE)
        if call.service != "vehicle_preview" and data.get("confirm") is not True:
            raise ServiceValidationError("נדרש אישור מפורש.")
        car = data.get("vehicle")
        if call.service == "renewal_action":
            if car not in self.c.vehicle_choices:
                raise ServiceValidationError(STALE)
            if data["action"] == "tomorrow":
                await self.check_owner(car, owner)
            auto = self.c.auto.for_vehicle(car)
            time_key = "extends_at" if data["action"] == "skip" else "tomorrow_at"
            if not data["expected_at"] or auto.state.get(time_key) != data["expected_at"]:
                raise ServiceValidationError("מועד הפעולה השתנה. יש לבדוק מחדש.")
            await auto.respond(data["action"], owner)
        elif call.service == "set_renewal":
            if car not in self.c.vehicles and (
                data["enabled"] or not any(s["vehicle"] == car for s in self.c.auto.states)
            ):
                raise ServiceValidationError(STALE)
            auto = self.c.auto.for_vehicle(car)
            if data["enabled"]:
                await self.check_owner(car, owner)
                await auto.enable(owner)
            else:
                await auto.disable(owner)
            if auto.enabled != data["enabled"]:
                raise ServiceValidationError(STALE)
        else:
            async with self.c._lock:
                if call.service == "vehicle_preview":
                    return await self.preview(owner, data)
                if call.service == "vehicle_commit":
                    return await self.commit(owner, data["preview_id"])
                if car not in self.c.vehicles:
                    raise ServiceValidationError(STALE)
                await self.settings(car, owner, data)
                self.c.async_update_listeners()
        return {"verified": True, "vehicle": car, "message": "ההגדרות נשמרו."}
