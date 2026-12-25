"""Refresh parking and review pending actions from a signed-in account."""

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.exceptions import ServiceValidationError

from .entity import CelloEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            RefreshButton(entry, "refresh"),
            StopButton(entry, "confirm_stop"),
            StopButton(entry, "cancel_stop"),
            OfferButton(entry, "review_offer"),
            OfferButton(entry, "confirm_offer"),
            OfferButton(entry, "cancel_offer"),
            AutoButton(entry, "skip_extension"),
            AutoButton(entry, "schedule_tomorrow"),
            AutoButton(entry, "cancel_tomorrow"),
        ]
    )


class RefreshButton(CelloEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.UPDATE
    _attr_icon = "mdi:refresh"

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        await self.coordinator.refresh()


class _DirectButton(CelloEntity, ButtonEntity):
    def _direct_user(self) -> str:
        context = self._context
        if not context or not context.user_id or context.parent_id:
            raise ServiceValidationError("Respond directly from your signed-in Home Assistant account")
        return context.user_id


class StopButton(_DirectButton):
    @property
    def available(self):
        return super().available and self.coordinator.stop_request is not None

    @property
    def icon(self):
        return "mdi:stop-circle-outline" if self.key == "confirm_stop" else "mdi:close"

    async def async_press(self):
        user_id = self._direct_user()
        if self.key == "confirm_stop":
            await self.coordinator.confirm_stop(user_id)
        else:
            self.coordinator.cancel_stop(user_id)


class AutoButton(_DirectButton):
    """Local decisions only. These controls never send a stop request."""

    @property
    def suggested_object_id(self) -> str:
        """Keep the original entity IDs when labels describe a later opening."""
        return self.key

    @property
    def available(self) -> bool:
        auto = self.coordinator.auto
        if self.key == "skip_extension":
            return auto.can_skip
        if self.key == "cancel_tomorrow":
            return auto.status in ("offer", "scheduled")
        return super().available and auto.status == "offer"

    @property
    def icon(self) -> str:
        return "mdi:calendar-plus" if self.key == "schedule_tomorrow" else "mdi:cancel"

    async def async_press(self) -> None:
        action = {"skip_extension": "skip", "schedule_tomorrow": "tomorrow", "cancel_tomorrow": "cancel"}
        await self.coordinator.auto.respond(action[self.key], self._direct_user())


class OfferButton(_DirectButton):
    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.offer_active
            and (self.key != "confirm_offer" or self.coordinator.offer_ready)
        )

    @property
    def icon(self) -> str:
        return {
            "review_offer": "mdi:message-text-outline",
            "confirm_offer": "mdi:check-circle-outline",
            "cancel_offer": "mdi:close-circle-outline",
        }[self.key]

    async def async_press(self) -> None:
        user_id = self._direct_user()
        if self.key == "review_offer":
            self.coordinator.review_offer(user_id)
        elif self.key == "confirm_offer":
            await self.coordinator.confirm_offer(user_id)
        elif self.key == "cancel_offer":
            self.coordinator.cancel_offer(user_id)
