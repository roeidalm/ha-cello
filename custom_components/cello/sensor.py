"""Current session and tariff schedule for the selected destination."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfTime

from .entity import CelloEntity

TOTALS = {
    "current_cost": "active_estimate",
    "current_duration": "active_seconds",
    "today_cost": "today_estimate",
    "today_duration": "today_seconds",
    "settled_today": "settled_amount",
}

SENSORS = {
    "last_verification": (SensorDeviceClass.ENUM, None, "mdi:check-decagram-outline"),
    "active_vehicle": (None, None, "mdi:car"),
    "active_location": (None, None, "mdi:map-marker"),
    "parking_starts": (SensorDeviceClass.TIMESTAMP, None, "mdi:clock-start"),
    "parking_ends": (SensorDeviceClass.TIMESTAMP, None, "mdi:clock-end"),
    "minutes_remaining": (SensorDeviceClass.DURATION, UnitOfTime.MINUTES, "mdi:timer-outline"),
    "parking_amount": (SensorDeviceClass.MONETARY, "ILS", "mdi:cash"),
    "current_cost": (SensorDeviceClass.MONETARY, "ILS", "mdi:cash-clock"),
    "current_duration": (SensorDeviceClass.DURATION, UnitOfTime.SECONDS, "mdi:timer-outline"),
    "today_cost": (SensorDeviceClass.MONETARY, "ILS", "mdi:cash-multiple"),
    "today_duration": (SensorDeviceClass.DURATION, UnitOfTime.SECONDS, "mdi:clock-outline"),
    "settled_today": (SensorDeviceClass.MONETARY, "ILS", "mdi:receipt-text-outline"),
    "auto_status": (None, None, "mdi:autorenew"),
    "detection_status": (None, None, "mdi:cellphone-marker"),
    "tariff": (None, None, "mdi:cash-clock"),
    "active_sessions": (None, None, "mdi:parking"),
}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(CelloSensor(entry, key) for key in SENSORS)


class CelloSensor(CelloEntity, SensorEntity):
    def __init__(self, entry, key):
        super().__init__(entry, key)
        self._attr_device_class, self._attr_native_unit_of_measurement, self._attr_icon = SENSORS[key]
        if key == "last_verification":
            self._attr_options = ["checking", "confirmation_required", "verified", "unverified"]

    @property
    def available(self) -> bool:
        c = self.coordinator
        if self.key in ("last_verification", "auto_status", "detection_status"):
            return True
        return super().available and not (
            self.key == "tariff" and c.zone_id is not None and c.schedules is None
        )

    @property
    def native_value(self):
        c = self.coordinator
        if self.key == "last_verification":
            return c.visible_result.get("status")
        if self.key == "detection_status":
            return c.simulation.status
        if self.key == "auto_status":
            return c.auto.status
        if self.key in TOTALS:
            return getattr(c.stats.summary(c.data or [], c.vehicle), TOTALS[self.key])
        if self.key == "active_sessions":
            return len(c.data or [])
        if self.key == "tariff":
            matching = self._rate
            if matching and matching.get("HourPrice") is not None:
                return f"{matching['HourPrice']} ₪/h · {matching.get('CategoryTypeName') or ''}".strip()
            if not c.schedules:
                return None
            prices = sorted({s["HourPrice"] for s in c.schedules if type(s.get("HourPrice")) in (int, float)})
            if len(prices) == 1:
                return f"{prices[0]} ₪/h"
            if prices:
                return f"{prices[0]}–{prices[-1]} ₪/h"
            return f"{len(c.schedules)} תעריפים"
        if not (p := c.selected):
            return None
        return {
            "active_vehicle": p.vehicle,
            "active_location": c.location_name(p),
            "parking_starts": p.start,
            "parking_ends": p.end,
            "minutes_remaining": p.minutes,
            "parking_amount": p.amount,
        }[self.key]

    @property
    def _rate(self) -> dict | None:
        c = self.coordinator
        p = c.selected
        if p and p.tariff_id is not None and (p.city_id, p.zone_id) == (c.city_id, c.zone_id):
            return next((s for s in c.schedules or [] if s.get("ID") == p.tariff_id), None)
        return None

    @property
    def extra_state_attributes(self):
        c = self.coordinator
        if self.key == "last_verification":
            return dict(c.visible_result)
        if self.key == "detection_status":
            return dict(c.simulation.attributes)
        if self.key == "auto_status":
            return {**c.auto.attributes, "profiles": c.auto.profiles, "auth_issue": c.journal.auth_issue}
        if self.key == "settled_today":
            result = c.stats.summary(c.data or [], c.vehicle)
            return {"seconds": result.settled_seconds, "count": result.settled_count}
        if self.key == "active_sessions":
            return {"sessions": [c.session_details(p) for p in c.data or []]}
        if self.key == "tariff":
            return {
                "city_id": c.city_id,
                "zone_id": c.zone_id,
                "schedules": c.schedules or [],
                "active_rate": self._rate,
            }
        if self.key == "active_location" and (p := c.selected):
            return {"city_id": p.city_id, "zone_id": p.zone_id, "tariff_id": p.tariff_id}
        return None
