"""Accept a local review reference without storing it in Home Assistant state."""

from homeassistant.components.text import TextEntity
from homeassistant.exceptions import ServiceValidationError

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([OfferReference(entry, "offer_reference")])


class OfferReference(CelloEntity, TextEntity):
    """Entering the reference only enables a separate confirmation step."""

    _attr_icon = "mdi:form-textbox"
    _attr_native_max = 6
    _attr_native_value = ""

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.offer_active

    async def async_set_value(self, value: str) -> None:
        context = self._context
        if not context or not context.user_id or context.parent_id:
            raise ServiceValidationError("Respond directly from your signed-in Home Assistant account")
        self.coordinator.enter_reference(context.user_id, value)
