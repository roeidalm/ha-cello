"""Shared account identity."""

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import CelloCoordinator, CelloEntry


class CelloEntity(CoordinatorEntity[CelloCoordinator]):
    _attr_has_entity_name = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.key in ("detection_status", "parking_detection"):
            listeners = self.coordinator.simulation.listeners
            listeners.add(self.async_write_ha_state)
            self.async_on_remove(lambda: listeners.discard(self.async_write_ha_state))

    def __init__(self, entry: CelloEntry, key: str) -> None:
        super().__init__(entry.runtime_data)
        self.key = key
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.unique_id))},
            name="Cello",
            manufacturer="Cello",
            model="On-street parking",
        )
