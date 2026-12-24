"""Personal dashboard actions. Only the final, explicit approval creates a plan."""

import voluptuous as vol
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

PLAN = {vol.Required("plan_id"): str, vol.Required("revision"): str}
CONSENT = {vol.Required("confirm"): vol.All(bool, vol.IsTrue())}
PLACE = {
    vol.Required("vehicle"): str,
    vol.Required("city_id"): vol.All(int, vol.Range(min=0)),
    vol.Required("zone_id"): vol.All(int, vol.Range(min=0)),
}
SCHEMAS = {
    "list_plans": {},
    "parking_availability": {
        **PLACE,
        vol.Inclusive("date", "moment"): str,
        vol.Inclusive("time", "moment"): str,
    },
    "preview_plan": {
        **PLACE,
        vol.Required("date"): str,
        vol.Required("time"): str,
        vol.Required("weekdays"): [vol.All(int, vol.Range(min=0, max=6))],
        vol.Required("reminder_minutes"): vol.In([0, 5, 10, 15, 30, 60]),
        vol.Required("auto_extend"): bool,
        vol.Optional("plan_id"): str,
        vol.Optional("revision"): str,
    },
    "save_plan": {vol.Required("preview_id"): str, **CONSENT},
    "cancel_plan": {**PLAN, **CONSENT},
}


async def handle_plan(runtime, call: ServiceCall) -> dict:
    owner = call.context.user_id
    if not owner or call.context.parent_id:
        raise ServiceValidationError("יש לפתוח את לוח החניה מהחשבון האישי ב־Home Assistant.")
    if call.service in ("preview_plan", "save_plan"):
        user = await runtime.hass.auth.async_get_user(owner)
        if not user or not user.is_active or not user.is_admin:
            raise ServiceValidationError("יצירה ועריכה של תזמון בתשלום דורשות הרשאת מנהל.")
    planner = runtime.planner
    if call.service == "list_plans":
        return await planner.list_plans(owner)
    args = {k: v for k, v in call.data.items() if k != "config_entry_id"}
    if call.service == "parking_availability":
        return await planner.availability(owner, args)
    if call.service == "preview_plan":
        return await planner.preview(owner, args)
    if call.service == "save_plan":
        return await planner.save(owner, args)
    if call.service == "cancel_plan":
        return await planner.cancel(owner, args)
    raise ServiceValidationError("Unknown parking schedule action")
