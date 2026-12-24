"""Set up a Cello account with an SMS code and configure parking reminders."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlowResult
from homeassistant.const import CONF_CODE
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import AuthError, CelloClient, CelloError
from .const import DEFAULT_WARNING, DOMAIN

PHONE = "phone"
REGISTRATION = "registration"
CUSTOMER_ID = "customer_id"
WARNING_MINUTES = "warning_minutes"


class _Credentials(dict[str, str]):
    """Keep the HA entry schema unchanged while redacting the flow result's repr."""

    def __repr__(self) -> str:
        return "<Cello credentials>"


def _local_phone(value: str) -> str | None:
    """Accept local or international Israeli mobile numbers."""
    digits = re.sub(r"[()\s-]", "", value)
    match = re.fullmatch(r"(?:0|\+?9720?)(5[0-9]{8})", digits)
    return "0" + match[1] if match else None


class CelloConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Request an SMS once, then verify it before exposing an account selector."""

    VERSION = 1

    def __init__(self) -> None:
        self._client: CelloClient | None = None
        self._phone: str | None = None
        self._accounts: dict[str, dict[str, str]] = {}

    async def _login_client(self, registration: str) -> CelloClient | None:
        """Read the optional local registration on the executor, once per SMS request."""
        if not registration:
            path = Path(self.hass.config.path("cello_registration.txt"))
            try:
                registration = (await self.hass.async_add_executor_job(path.read_text, "utf-8")).strip()
            except (OSError, UnicodeError):
                registration = ""
        if registration:
            return CelloClient(async_get_clientsession(self.hass), registration=registration)
        if self.source == SOURCE_REAUTH and (app_key := self._get_reauth_entry().data.get("app_key")):
            return CelloClient(async_get_clientsession(self.hass), app_key=app_key)
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Request an SMS only after the user submits a valid number."""
        errors = {}
        if user_input is not None:
            if not (phone := _local_phone(user_input[PHONE])):
                errors[PHONE] = "invalid_phone"
            elif client := await self._login_client(user_input.get(REGISTRATION, "").strip()):
                try:
                    await client.request_sms(phone)
                except CelloError:
                    errors["base"] = "sms_failed"
                else:
                    self._client = client
                    self._phone = phone
                    return await self.async_step_code()
            else:
                errors[REGISTRATION] = "registration_required"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(PHONE): TextSelector(TextSelectorConfig(type=TextSelectorType.TEL)),
                    vol.Optional(REGISTRATION): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Request the number again so it never has to be stored in Home Assistant."""
        return await self.async_step_user()

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Verify the code without retaining it or including it in any error."""
        if self._client is None or self._phone is None:
            return await self.async_step_user()
        errors = {}
        if user_input is not None:
            code = user_input[CONF_CODE].strip()
            if not re.fullmatch(r"[0-9]{6}", code):
                errors[CONF_CODE] = "invalid_code"
            else:
                try:
                    accounts = await self._client.login(self._phone, code)
                except AuthError:
                    errors[CONF_CODE] = "invalid_auth"
                except CelloError:
                    errors["base"] = "cannot_connect"
                else:
                    self._phone = self._client = None
                    self._accounts = {item[CUSTOMER_ID]: _Credentials(item) for item in accounts}
                    if not self._accounts:
                        return self.async_abort(reason="no_accounts")
                    if self.source == SOURCE_REAUTH:
                        original = self._get_reauth_entry().unique_id
                        if original is None or original not in self._accounts:
                            self._accounts.clear()
                            return self.async_abort(reason="wrong_account")
                        return await self._finish(original)
                    if len(self._accounts) == 1:
                        return await self._finish(next(iter(self._accounts)))
                    return await self.async_step_account()
        return self.async_show_form(
            step_id="code",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="one-time-code")
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_account(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Allow selection only among the accounts returned by the verified login."""
        errors = {}
        if user_input is not None:
            if user_input[CUSTOMER_ID] in self._accounts:
                return await self._finish(user_input[CUSTOMER_ID])
            errors[CUSTOMER_ID] = "invalid_account"
        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CUSTOMER_ID): SelectSelector(
                        SelectSelectorConfig(options=list(self._accounts))
                    )
                }
            ),
            errors=errors,
        )

    async def _finish(self, customer_id: str) -> ConfigFlowResult:
        """Store only the chosen credentials, with a stable identity across logins."""
        title = "Cello" if len(self._accounts) == 1 else f"Cello ••••{customer_id[-4:]}"
        data = self._accounts[customer_id]
        self._accounts.clear()
        await self.async_set_unique_id(customer_id)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=title, data=data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> CelloOptionsFlow:
        """Configure the warning threshold separately from authentication."""
        return CelloOptionsFlow()


class CelloOptionsFlow(config_entries.OptionsFlow):
    """Adjust the advance warning in whole minutes."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Accept a whole number of minutes, including either endpoint."""
        errors = {}
        if user_input is not None:
            minutes = user_input[WARNING_MINUTES]
            if type(minutes) in (int, float) and 1 <= minutes <= 60 and int(minutes) == minutes:
                return self.async_create_entry(title="", data={WARNING_MINUTES: int(minutes)})
            errors[WARNING_MINUTES] = "invalid_minutes"
        default = self.config_entry.options.get(WARNING_MINUTES, DEFAULT_WARNING)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(WARNING_MINUTES, default=default): NumberSelector(
                        NumberSelectorConfig(min=1, max=60, step=1, mode=NumberSelectorMode.BOX)
                    )
                }
            ),
            errors=errors,
        )
