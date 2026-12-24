"""Manual refresh, also available after a transient connection failure."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([RefreshButton(entry, "refresh")])


class RefreshButton(CelloEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.UPDATE
    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        await self.coordinator.refresh()
