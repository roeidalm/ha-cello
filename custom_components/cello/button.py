"""Manual refresh, also available after a transient connection failure."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.exceptions import ServiceValidationError

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [RefreshButton(entry, "refresh"), StopButton(entry, "confirm_stop"), StopButton(entry, "cancel_stop")]
    )


class RefreshButton(CelloEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.UPDATE
    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        await self.coordinator.refresh()


class StopButton(CelloEntity, ButtonEntity):
    @property
    def available(self):
        return super().available and self.coordinator.stop_request is not None

    @property
    def icon(self):
        return "mdi:stop-circle-outline" if self.key == "confirm_stop" else "mdi:close"

    async def async_press(self):
        context = self._context
        if not context or not context.user_id or context.parent_id:
            raise ServiceValidationError("Respond directly from your signed-in Home Assistant account")
        if self.key == "confirm_stop":
            await self.coordinator.confirm_stop(context.user_id)
        else:
            self.coordinator.cancel_stop(context.user_id)
