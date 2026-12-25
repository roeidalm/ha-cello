"""Independent renewal preference of the currently selected vehicle."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import ServiceValidationError

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([AutomaticRenewal(entry, "auto_extend"), ParkingDetection(entry, "parking_detection")])


class AutomaticRenewal(CelloEntity, SwitchEntity):
    _attr_icon = "mdi:autorenew"

    @property
    def available(self) -> bool:
        # The owner must still be able to turn it off during a network outage.
        return self.is_on or super().available

    @property
    def is_on(self) -> bool:
        return self.coordinator.auto.enabled

    def _user(self) -> str:
        context = self._context
        if not context or not context.user_id or context.parent_id:
            raise ServiceValidationError("Manage renewal reminders directly in your signed-in dashboard")
        return context.user_id

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.auto.enable(self._user())

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.auto.disable(self._user())


class ParkingDetection(CelloEntity, SwitchEntity):
    """Simulation only. Independent of the renewal switch and of paid plans."""

    _attr_icon = "mdi:cellphone-marker"

    @property
    def available(self):
        return self.is_on or super().available

    @property
    def is_on(self):
        return self.coordinator.simulation.enabled

    def _user(self):
        context = self._context
        if not context or not context.user_id or context.parent_id:
            raise ServiceValidationError("יש לשלוט בזיהוי החניה מהחשבון האישי בלבד.")
        return context.user_id

    async def async_turn_on(self, **kwargs):
        await self.coordinator.simulation.configure(self._user(), True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.simulation.configure(self._user(), False)
