"""Authenticated dashboard reports and per-account preferences."""

import voluptuous as vol
from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .account import account_report, download_document, search_lots
from .api import AuthError, CelloError
from .checkout import CHECKOUT_SERVICES
from .fleet import FLEET_SERVICES
from .history_report import report
from .planning_services import CONSENT, PLACE

VEHICLE = {vol.Required("vehicle"): str}
MONTH = {vol.Required("month"): str}
DASHBOARD_SERVICES = {
    **CHECKOUT_SERVICES,
    **FLEET_SERVICES,
    "get_journal": {},
    "history_report": {**VEHICLE, vol.Optional("start"): str, vol.Optional("end"): str},
    "preferences": VEHICLE,
    "save_favorite": PLACE,
    "remove_favorite": PLACE,
    "set_limits": {
        **VEHICLE,
        **CONSENT,
        vol.Required("daily"): vol.Any(int, float),
        vol.Required("monthly"): vol.Any(int, float),
    },
    "account_report": {**VEHICLE, **MONTH},
    "download_document": {
        **MONTH,
        vol.Required("kind"): vol.In(("report", "invoice")),
        vol.Optional("index"): int,
    },
    "search_lots": {vol.Required("query"): str},
}


async def handle_dashboard(runtime, call: ServiceCall) -> dict:
    owner = call.context.user_id
    user = await runtime.hass.auth.async_get_user(owner) if owner and not call.context.parent_id else None
    if not user or not user.is_active or not user.is_admin:
        raise ServiceValidationError("יש לפתוח את לוח החניה מחשבון מנהל אישי.")
    data = call.data
    try:
        if call.service in FLEET_SERVICES:
            return await runtime.fleet.action(call)
        if "vehicle" in data and data["vehicle"] not in runtime.vehicle_choices:
            raise ServiceValidationError("יש לבחור רכב רשום בחשבון.")
        if call.service in CHECKOUT_SERVICES:
            return await runtime.checkout.action(call)
        if call.service == "get_journal":
            return await runtime.journal.read(call)
        if call.service == "history_report":
            if not runtime.last_update_success:
                raise ServiceValidationError("לא ניתן לוודא אילו חניות עדיין פעילות.")
            return await report(
                runtime.client, data["vehicle"], runtime.data, data.get("start"), data.get("end")
            )
        if call.service == "account_report":
            return await account_report(runtime.client, data["vehicle"], data["month"])
        if call.service == "download_document":
            return await download_document(runtime.client, data["month"], data["kind"], data.get("index"))
        if call.service == "search_lots":
            return await search_lots(runtime.client, data["query"])
        if call.service in ("preferences", "save_favorite", "remove_favorite", "set_limits"):
            return await runtime.preferences.action(call)
    except AuthError as err:
        await runtime.journal.failed(auth=True)
        runtime.entry.async_start_reauth(runtime.hass)
        raise HomeAssistantError("יש להתחבר מחדש ל־Cello.") from err
    except CelloError as err:
        raise HomeAssistantError(str(err)) from err
    raise ServiceValidationError("פעולה לא מוכרת.")
