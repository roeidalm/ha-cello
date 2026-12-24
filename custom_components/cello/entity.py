"""Shared account identity."""

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import CelloCoordinator, CelloEntry


class CelloEntity(CoordinatorEntity[CelloCoordinator]):
    _attr_has_entity_name = True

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
