"""Home Assistant integration for Cello on-street parking in Israel."""

from __future__ import annotations

from pathlib import Path

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .api import AuthError, CelloClient, CelloError
from .catalog import CatalogError, fetch_catalog
from .const import DOMAIN
from .coordinator import CelloCoordinator, CelloEntry
from .dashboard_services import DASHBOARD_SERVICES, handle_dashboard
from .planning_services import SCHEMAS, handle_plan

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.BUTTON,
    Platform.TEXT,
    Platform.SWITCH,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
ACCOUNT = {vol.Optional("config_entry_id"): str}
LOCATION = {vol.Optional("city_id"): cv.positive_int, vol.Optional("zone_id"): cv.positive_int}
MUTATION = {**ACCOUNT, vol.Optional("vehicle"): str, vol.Required("confirm"): vol.All(bool, vol.IsTrue())}
SIMULATION = {
    "check_location": {**ACCOUNT, vol.Optional("vehicle"): str, vol.Optional("passive"): bool},
    "remember_zone": {
        **ACCOUNT,
        vol.Required("location_token"): vol.All(str, vol.Length(min=32, max=32)),
        vol.Required("city_id"): cv.positive_int,
        vol.Required("zone_id"): cv.positive_int,
    },
    "test_detection": {**ACCOUNT, vol.Required("kind"): vol.In(["arrival", "departure"])},
}
SESSION = {vol.Optional("session_id"): cv.positive_int}
ACCEPT = {vol.Optional("accept_confirmation"): bool}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions once, even if several accounts are loaded."""

    # Only register the element. It has no styles or requests outside the parking view.
    if "frontend" in hass.config.components:
        from homeassistant.components.frontend import add_extra_js_url
        from homeassistant.components.http import StaticPathConfig

        files = ("cello-card.js", "ticket-reader.js", "zxing.js", "ticket-licenses.txt")
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(f"/cello-static/{name}", str(Path(__file__).with_name(name)), False)
                for name in files
            ]
        )
        add_extra_js_url(hass, "/cello-static/cello-card.js?v=0.9.0")

    def coordinator(data) -> CelloCoordinator:
        entries = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED
            and ("config_entry_id" not in data or e.entry_id == data["config_entry_id"])
        ]
        if len(entries) != 1:
            raise ServiceValidationError("Select one loaded Cello account using config_entry_id")
        return entries[0].runtime_data

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "cello/review_ticket",
            **ACCOUNT,
            vol.Required("vehicle"): str,
            vol.Required("option_id"): vol.All(str, vol.Length(min=32, max=32)),
            # Validate after popping the value. HA includes rejected field values in schema errors.
            vol.Required("code"): object,
        }
    )
    @websocket_api.require_admin
    @websocket_api.async_response
    async def review_ticket(hass, connection, msg):
        """Bind a code to a temporary review. No ticket reaches Cello on this path."""
        request_id = msg["id"]
        code = msg.pop("code")
        try:
            runtime = coordinator(msg)
            if not connection.user.is_active:
                raise ServiceValidationError("Inactive user")
            result = await runtime.checkout.review_ticket(
                connection.user.id, msg["vehicle"], msg["option_id"], code
            )
        except AuthError:
            await runtime.journal.failed(auth=True)
            runtime.entry.async_start_reauth(hass)
            connection.send_error(request_id, "auth_required", "יש להתחבר מחדש ל־Cello.")
        except (HomeAssistantError, CelloError, OSError):
            connection.send_error(
                request_id, "invalid_review", "הכרטיס או פרטי החניון לא אומתו. לא נשלחה בקשת תשלום."
            )
        else:
            connection.send_result(request_id, result)

    websocket_api.async_register_command(hass, review_ticket)

    async def handle(call: ServiceCall) -> dict:
        data = call.data
        if call.service == "public_tariffs":
            try:
                catalog = await fetch_catalog(async_get_clientsession(hass))
            except CatalogError as err:
                raise HomeAssistantError("Public Cello prices are unavailable") from err
            if "city" not in data:
                return {"cities": list(catalog)}
            if data["city"] not in catalog:
                raise ServiceValidationError("Unknown public tariff city")
            return {"zones": catalog[data["city"]]}
        runtime = coordinator(data)
        if call.service == "car_connected":
            await runtime.car_return.signal(call)
            # Shortcuts may request a service response. Acknowledge only the signal.
            return {"received": True}
        if call.service in DASHBOARD_SERVICES:
            return await handle_dashboard(runtime, call)
        if call.service in SIMULATION:
            return await runtime.simulation.action(call)
        if call.service in SCHEMAS:
            return await handle_plan(runtime, call)
        if call.service == "get_locations":
            if "city_id" not in data:
                return {"cities": [{"city_id": i, "name": c} for i, (c, _) in runtime.locations.items()]}
            if data["city_id"] not in runtime.locations:
                raise ServiceValidationError("Unknown city")
            return {
                "zones": [{"zone_id": i, "name": z} for i, z in runtime.locations[data["city_id"]][1].items()]
            }
        if call.service == "get_tariffs":
            city = data.get("city_id", runtime.city_id)
            zone = data.get("zone_id", runtime.zone_id)
            if (
                ("city_id" in data) != ("zone_id" in data)
                or city not in runtime.locations
                or zone not in runtime.locations[city][1]
            ):
                raise ServiceValidationError("Select a city and matching zone")
            try:
                return {"schedules": await runtime.client.tariffs(city, zone)}
            except AuthError as err:
                await runtime.journal.failed(auth=True)
                runtime.entry.async_start_reauth(hass)
                raise HomeAssistantError("Sign in to Cello again") from err
            except CelloError as err:
                raise HomeAssistantError(str(err)) from err
        if call.service == "get_parking":
            await runtime.async_refresh()
            if not runtime.last_update_success:
                raise HomeAssistantError("Could not refresh Cello")
            return {"sessions": [p.summary() for p in runtime.data], "vehicles": runtime.vehicles}
        if call.service in ("request_renewal", "confirm_renewal"):
            if call.context.parent_id or not call.context.user_id:
                raise ServiceValidationError("Open the Cello dashboard to approve a single renewal")
            operation = (
                runtime.renewal.request if call.service == "request_renewal" else runtime.renewal.confirm
            )
            return await operation(dict(data), call.context.user_id)
        if call.service == "request_stop":
            if call.context.parent_id:
                raise ServiceValidationError("Open the Cello dashboard to request a stop")
            return runtime.request_stop(dict(data), call.context.user_id)
        user_id = None if call.context.parent_id else call.context.user_id
        return await runtime.change(call.service, dict(data), user_id=user_id)

    renewal = {
        **ACCOUNT,
        vol.Required("vehicle"): str,
        vol.Required("session_id"): cv.positive_int,
        vol.Required("confirm"): vol.All(bool, vol.IsTrue()),
    }
    for name, schema in {
        "car_connected": {**ACCOUNT, vol.Required("vehicle"): str},
        "request_renewal": renewal,
        "confirm_renewal": {**renewal, vol.Required("renewal_id"): vol.All(str, vol.Length(min=32, max=32))},
        **SIMULATION,
        **{name: {**ACCOUNT, **schema} for name, schema in (SCHEMAS | DASHBOARD_SERVICES).items()},
        "start_parking": {
            **MUTATION,
            **LOCATION,
            **ACCEPT,
            vol.Inclusive("expected_close", "hours"): str,
            vol.Inclusive("expected_price", "hours"): vol.All(vol.Any(float, int), vol.Range(min=0)),
            vol.Inclusive("expected_tariff", "hours"): cv.positive_int,
        },
        "request_stop": {**MUTATION, **SESSION},
        "extend_parking": {**MUTATION, **SESSION, **ACCEPT},
        "get_parking": ACCOUNT,
        "get_locations": {**ACCOUNT, vol.Optional("city_id"): cv.positive_int},
        "get_tariffs": {**ACCOUNT, **LOCATION},
        "public_tariffs": {vol.Optional("city"): str},
    }.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handle,
            schema=vol.Schema(schema),
            supports_response=SupportsResponse.ONLY
            if name in DASHBOARD_SERVICES
            or name in SCHEMAS
            or name in SIMULATION
            or name == "request_renewal"
            or name.startswith(("get_", "public_"))
            else SupportsResponse.OPTIONAL,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: CelloEntry) -> bool:
    client = CelloClient(async_get_clientsession(hass), **entry.data)
    runtime = entry.runtime_data = CelloCoordinator(hass, entry, client)
    entry.async_on_unload(runtime.dismiss)
    await runtime.fleet.load()
    await runtime.auto.load()
    await runtime.planner.load()
    await runtime.simulation.load()
    await runtime.preferences.load()
    await runtime.journal.load()
    await runtime.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    runtime.auto.setup()
    runtime.planner.setup()
    runtime.simulation.setup()
    runtime.car_return.setup()
    runtime.journal.setup()
    runtime.async_update_listeners()
    entry.async_on_unload(entry.add_update_listener(options_changed))
    return True


async def options_changed(hass: HomeAssistant, entry: CelloEntry) -> None:
    runtime = entry.runtime_data
    if runtime.last_update_success:
        runtime.update_warnings(runtime.data)
        runtime.async_update_listeners()


async def async_unload_entry(hass: HomeAssistant, entry: CelloEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.journal.close()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: CelloEntry) -> None:
    """Remove the vehicle preference and any one-time permissions with the account."""
    await Store(hass, 1, f"cello.renewal.{entry.entry_id}", private=True).async_remove()
    await Store(hass, 1, f"cello.detection.{entry.entry_id}", private=True).async_remove()
    await Store(hass, 1, f"cello.planner.{entry.entry_id}", private=True).async_remove()
    await Store(hass, 1, f"cello.journal.{entry.entry_id}", private=True).async_remove()
    await Store(hass, 1, f"cello.preferences.{entry.entry_id}", private=True).async_remove()
    await Store(hass, 1, f"cello.fleet.{entry.entry_id}", private=True).async_remove()
