"""Selected vehicle parking and notification window."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(CelloBinarySensor(entry, key) for key in ("parking_active", "expiring_soon"))


class CelloBinarySensor(CelloEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool:
        p = self.coordinator.selected
        if self.key == "expiring_soon":
            return bool(p and 0 < p.minutes <= self.coordinator.warning)
        return p is not None

    @property
    def extra_state_attributes(self) -> dict:
        c = self.coordinator
        if self.key == "expiring_soon":
            return {"warning_minutes": c.warning}
        return {"session_id": c.selected.id if c.selected else None, "vehicle": c.vehicle}

    @property
    def icon(self):
        return "mdi:parking" if self.key == "parking_active" else "mdi:timer-alert-outline"
