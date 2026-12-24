"""Selected vehicle parking and notification window."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from .entity import CelloEntity
from .hours import window


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        CelloBinarySensor(entry, key) for key in ("parking_active", "expiring_soon", "stop_pending")
    )


class CelloBinarySensor(CelloEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool:
        if self.key == "stop_pending":
            return self.coordinator.stop_request is not None
        p = self.coordinator.selected
        if self.key == "expiring_soon":
            return bool(p and 0 < p.minutes <= self.coordinator.warning)
        return p is not None

    @property
    def extra_state_attributes(self) -> dict:
        c = self.coordinator
        if self.key == "stop_pending":
            if not (request := c.stop_request):
                return {}
            p = request.parking
            return {
                "vehicle": p.vehicle,
                "zone": c.location_name(p),
                "ends": p.end.isoformat(),
                "expires_at": request.expires_at.isoformat(),
                "session_id": p.id,
            }
        if self.key == "expiring_soon":
            return {"warning_minutes": c.warning}
        p = c.selected
        # Manual extension has the same cutoff even when automatic renewal is disabled.
        close = window(p, c.stats.rates(p)).closes if p else None
        return {
            "session_id": p.id if p else None,
            "vehicle": c.vehicle,
            "paid_until": close.isoformat() if close else None,
        }

    @property
    def icon(self):
        if self.key == "stop_pending":
            return "mdi:shield-alert-outline"
        return "mdi:parking" if self.key == "parking_active" else "mdi:timer-alert-outline"
