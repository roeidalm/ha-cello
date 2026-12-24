"""The selectors only change local choices. Selecting a destination never starts parking."""

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import ServiceValidationError

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(CelloSelect(entry, key) for key in ("vehicle", "city", "zone"))


class CelloSelect(CelloEntity, SelectEntity):
    @property
    def icon(self):
        return {"city": "mdi:city", "zone": "mdi:map-marker-radius", "vehicle": "mdi:car"}[self.key]

    @property
    def _choices(self):
        c = self.coordinator
        if self.key == "vehicle":
            return {v: v for v in c.vehicle_choices}
        if self.key == "city":
            return {i: f"{name} [{i}]" for i, (name, _) in c.locations.items()}
        return {i: f"{name} [{i}]" for i, name in c.zones.items()}

    @property
    def options(self):
        return sorted(self._choices.values())

    @property
    def current_option(self):
        c = self.coordinator
        selected = {"city": c.city_id, "zone": c.zone_id, "vehicle": c.vehicle}[self.key]
        return self._choices.get(selected)

    async def async_select_option(self, option: str) -> None:
        for key, label in self._choices.items():
            if label == option:
                await self.coordinator.choose(self.key, key)
                return
        raise ServiceValidationError("Invalid Cello selection")
