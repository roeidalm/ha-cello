"""Load the packaged platforms and drive the actual HA service registry offline."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol
import yaml
from homeassistant import loader
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.components.websocket_api import ActiveConnection
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.cello.api import ISRAEL, CelloClient, ConfirmationNeeded, Parking

ROOT = Path(__file__).resolve().parents[1]
VEHICLE = "00123456"
NOW = datetime(2026, 1, 15, 12, tzinfo=ISRAEL)
PARKED = Parking(
    999, VEHICLE, 4, 2, "חוף", NOW - timedelta(hours=1), NOW + timedelta(minutes=12), NOW, 8.4, 5
)
DATA = {"customer_id": "1122", "app_key": "local-key", "token": "local-token", "session_id": "local-id"}


async def test_setup_and_services(tmp_path, monkeypatch):
    monkeypatch.setattr("custom_components.cello.coordinator._now", lambda: NOW)
    (tmp_path / "custom_components").symlink_to(ROOT / "custom_components", target_is_directory=True)
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    client = Mock(spec=CelloClient)
    client.login.return_value = [DATA]
    client.active.return_value = [PARKED]
    client.vehicles.return_value = [VEHICLE, "12340000"]
    client.locations.return_value = {4: ("עיר", {2: "חוף", 6: "מרכז"}), 5: ("כפר", {0: "רחבי העיר"})}
    client.extension_info.return_value = {"type": 0, "max_minutes": 180, "end_of_day": "18:00:00"}
    client.tariffs.return_value = [
        {
            "ID": 5,
            "CityID": 4,
            "ZoneID": 2,
            "TypeID": 1,
            "CategoryTypeID": 3,
            "DaysOfWeek": 31,
            "HourPrice": 7.0,
            "ParkingMaxTime": 180,
            "CategoryTypeName": "אורח",
            "BeginAt": "08:00",
            "EndAt": "18:00",
        }
    ]
    client._request.return_value = {
        "List": [
            {
                "ID": 987,
                "Type": 1,
                "CarNumber": VEHICLE,
                "Price": 3.5,
                "DateIn": "15-01-2026 09:00:00",
                "DateOut": "15-01-2026 09:30:00",
            }
        ]
    }
    events = []

    def state(entity_id):
        return hass.states.get(entity_id).state

    async def action(name, context=None, **data):
        return await hass.services.async_call(
            "cello", name, data, blocking=True, return_response=True, context=context
        )

    async def choose(kind, option):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": "select.cello_" + kind, "option": option}, blocking=True
        )

    try:
        await async_from_config_dict(
            {"homeassistant": {"latitude": 32, "longitude": 35, "time_zone": "Asia/Jerusalem"}}, hass
        )
        hass.bus.async_listen("cello_expiring_soon", events.append)
        with (
            patch("custom_components.cello.config_flow.CelloClient", return_value=client),
            patch("custom_components.cello.CelloClient", return_value=client),
        ):
            flow = await hass.config_entries.flow.async_init("cello", context={"source": "user"})
            assert flow["step_id"] == "user"
            flow = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {"phone": "0500000000", "registration": "local-client"}
            )
            assert flow["step_id"] == "code"
            flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {"code": "012345"})
            assert flow["type"] == "create_entry"
            entry = flow["result"]
            await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert dict(entry.data) == DATA
        assert len(events) == 1
        assert events[0].data["session_id"] == PARKED.id
        assert state("sensor.cello_minutes_remaining") == "12"
        assert float(state("sensor.cello_current_cost")) == 7
        assert float(state("sensor.cello_today_cost")) == 10.5
        assert float(state("sensor.cello_settled_today")) == 3.5
        assert int(state("sensor.cello_current_duration")) == 3600
        assert int(state("sensor.cello_today_duration")) == 5400
        assert state("switch.cello_auto_extend") == "off"
        assert state("switch.cello_parking_detection") == "off"
        assert state("sensor.cello_detection_status") == "off"
        with pytest.raises(ServiceValidationError):
            await action("check_location")
        with pytest.raises(ServiceValidationError):
            await action("test_detection", kind="arrival")
        client.geo_locations.assert_not_awaited()
        assert state("sensor.cello_auto_status") == "off"
        assert state("button.cello_schedule_tomorrow") == "unavailable"
        assert state("button.cello_cancel_tomorrow") == "unavailable"
        assert state("sensor.cello_active_vehicle") == VEHICLE
        assert state("binary_sensor.cello_parking_active") == "on"
        parking = hass.states.get("binary_sensor.cello_parking_active")
        assert parking.attributes["paid_until"] == NOW.replace(hour=18).isoformat()
        assert state("binary_sensor.cello_expiring_soon") == "on"
        assert state("sensor.cello_parking_ends") == "2026-01-15T10:12:00+00:00"
        assert "7.0" in state("sensor.cello_tariff")
        assert state("select.cello_city") == "עיר [4]"
        assert state("select.cello_zone") == "חוף [2]"
        assert (await action("get_parking"))["sessions"] == [PARKED.summary()]
        assert len((await action("get_locations"))["cities"]) == 2
        assert len((await action("get_locations", city_id=4))["zones"]) == 2
        assert len((await action("get_tariffs"))["schedules"]) == 1
        with pytest.raises(ServiceValidationError):
            await action("get_tariffs", city_id=4)
        with pytest.raises(ServiceValidationError):
            await action("get_parking", config_entry_id="wrong")
        with patch("custom_components.cello.fetch_catalog", AsyncMock(return_value={"עיר": {"אזור": []}})):
            assert (await action("public_tariffs"))["cities"] == ["עיר"]
        await choose("city", "כפר [5]")
        assert state("select.cello_zone") == "רחבי העיר [0]"
        assert "חוף" in state("sensor.cello_active_location")
        await choose("city", "עיר [4]")
        assert state("select.cello_zone") == "unknown"
        await choose("zone", "מרכז [6]")
        await choose("vehicle", "12340000")
        assert state("binary_sensor.cello_parking_active") == "off"
        assert state("sensor.cello_active_sessions") == "1"
        await choose("vehicle", VEHICLE)
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.cello_refresh"}, blocking=True
        )
        client.change.assert_not_awaited()
        with pytest.raises(vol.Invalid):
            await action("request_stop", confirm=False)
        with pytest.raises(ServiceValidationError):
            await action("start_parking", confirm=True)
        client.change.assert_not_awaited()
        assert not hass.services.has_service("cello", "stop_parking")
        user = await hass.auth.async_create_user("Synthetic test", group_ids=[GROUP_ID_ADMIN])
        owner = Context(user_id=user.id)

        async def toggle(service):
            await hass.services.async_call(
                "switch",
                service,
                {"entity_id": "switch.cello_auto_extend"},
                blocking=True,
                context=Context(user_id=user.id),
            )

        auto = entry.runtime_data.auto.for_vehicle(VEHICLE)
        with (
            patch.object(auto, "_phones", return_value={"demo": "mobile_app_test"}),
            patch("custom_components.cello.automatic._now", return_value=NOW),
            patch.object(auto, "_notify", new=AsyncMock(return_value=True)),
        ):
            await toggle("turn_on")
            assert state("switch.cello_auto_extend") == "on"
            async with auto._lock:
                await auto.tick()
            assert state("sensor.cello_auto_status") == "asking"
            assert state("button.cello_skip_extension") != "unavailable"
            await hass.services.async_call(
                "button",
                "press",
                {"entity_id": "button.cello_skip_extension"},
                blocking=True,
                context=Context(user_id=user.id),
            )
            assert state("sensor.cello_auto_status") == "skipped"
            assert state("switch.cello_auto_extend") == "on"
            await toggle("turn_off")
            client.change.assert_not_awaited()

        await hass.async_start()
        client.active.return_value = []
        assert (await action("get_parking"))["sessions"] == []
        assert state("binary_sensor.cello_parking_active") == "off"
        await _check_fleet(hass, client, owner, action)
        for source in ("ios", "bluetooth", "android_auto"):
            await _check_return(hass, entry, client, owner, action, source)
        await _check_dashboard(hass, client, owner, action)
        await _check_simulation(hass, entry, client, owner, action)
        await _check_planner(hass, entry, client, owner, action)
        client.change.assert_not_awaited()
        client.active.return_value = [PARKED]
        assert (await action("get_parking"))["sessions"] == [PARKED.summary()]

        async def press(which, context):
            await hass.services.async_call(
                "button",
                "press",
                {"entity_id": f"button.cello_{which}_stop"},
                blocking=True,
                context=context,
            )

        with pytest.raises(ServiceValidationError):
            await action("request_stop", confirm=True)
        with pytest.raises(ServiceValidationError):
            await action("request_stop", confirm=True, context=Context(user_id=user.id, parent_id=owner.id))
        pending = await action("request_stop", confirm=True, session_id=PARKED.id, context=owner)
        assert pending["pending"] and pending["session_id"] == PARKED.id
        assert state("binary_sensor.cello_stop_pending") == "on"
        assert hass.states.get("binary_sensor.cello_stop_pending").attributes["vehicle"] == VEHICLE
        with pytest.raises(ServiceValidationError):
            await press("confirm", Context(user_id=user.id, parent_id=owner.id))
        with pytest.raises(ServiceValidationError):
            await entry.runtime_data.confirm_stop("different-user")
        await press("cancel", Context(user_id=user.id))
        assert state("binary_sensor.cello_stop_pending") == "off"
        client.change.assert_not_awaited()
        await action("request_stop", confirm=True, context=owner)
        with patch("custom_components.cello.coordinator.monotonic", return_value=float("inf")):
            with pytest.raises(ServiceValidationError):
                await entry.runtime_data.confirm_stop(user.id)
        assert state("binary_sensor.cello_stop_pending") == "off"
        await action("request_stop", confirm=True, context=owner)
        await choose("vehicle", "12340000")
        assert state("binary_sensor.cello_stop_pending") == "off"
        await choose("vehicle", VEHICLE)
        await action("request_stop", confirm=True, session_id=PARKED.id, context=owner)
        client.change.assert_not_awaited()
        client.active.side_effect = [[PARKED], []]
        client.app_active.return_value = []
        await press("confirm", Context(user_id=user.id))
        client.change.assert_awaited_once_with("stop_parking", VEHICLE, 4, 2, PARKED, None)
        client.app_active.assert_awaited_once()
        assert state("sensor.cello_last_verification") == "verified"
        assert hass.states.get("sensor.cello_last_verification").attributes["action"] == "stop_parking"
        assert state("binary_sensor.cello_stop_pending") == "off"
        with pytest.raises(ServiceValidationError):
            await entry.runtime_data.confirm_stop(user.id)
        assert state("binary_sensor.cello_parking_active") == "off"
        assert state("sensor.cello_minutes_remaining") == "unknown"
        await choose("zone", "חוף [2]")
        started = replace(PARKED, start=NOW - timedelta(seconds=30))
        client.active.side_effect = [[], [], [], [started]]
        client.app_active.side_effect = [[], [started]]
        client.change.side_effect = [ConfirmationNeeded("Synthetic offer", "private-code"), None]
        with pytest.raises(ServiceValidationError, match="Synthetic offer"):
            await action("start_parking", confirm=True, context=Context(user_id=user.id))
        assert state("sensor.cello_last_verification") == "confirmation_required"
        assert state("button.cello_review_offer") != "unavailable"
        assert state("button.cello_confirm_offer") == "unavailable"
        reference = entry.runtime_data._pending.reference

        async def offer_button(name):
            await hass.services.async_call(
                "button",
                "press",
                {"entity_id": f"button.cello_{name}_offer"},
                blocking=True,
                context=Context(user_id=user.id),
            )

        with pytest.raises(ServiceValidationError, match=reference) as prompt:
            await offer_button("review")
        assert "private-code" not in str(prompt.value)
        for entity in hass.states.async_all():
            assert "private-code" not in str(entity)
            assert "Synthetic offer" not in str(entity)
        field = "text.cello_offer_reference"
        await hass.services.async_call(
            "text",
            "set_value",
            {"entity_id": field, "value": reference},
            blocking=True,
            context=Context(user_id=user.id),
        )
        assert state(field) == ""
        assert client.change.await_count == 2
        assert state("button.cello_confirm_offer") != "unavailable"
        await offer_button("confirm")
        assert state("sensor.cello_last_verification") == "verified"
        assert state("binary_sensor.cello_parking_active") == "on"
        assert state(field) == "unavailable"
        client.change.assert_awaited_with("start_parking", VEHICLE, 4, 2, None, "private-code")
        assert client.app_active.await_count == 3
        await _check_manual_renewal(hass, entry, client, owner, action)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.state is ConfigEntryState.NOT_LOADED
        with pytest.raises(ServiceValidationError):
            await action("get_parking")
    finally:
        await hass.async_stop(force=True)


async def _check_return(hass, entry, client, owner, action, source):
    """Real HA registries, user, sensor transitions, notification events and private store."""
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import EventOrigin
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    runtime = entry.runtime_data
    entries = hass.config_entries.async_entries
    lookup = hass.config_entries.async_get_entry
    now = datetime.now(ISRAEL)
    active = replace(PARKED, start=now - timedelta(minutes=5), end=now + timedelta(hours=1), server_time=now)
    service = "mobile_app_test_" + source
    device_id = "demo_" + source
    phone = ConfigEntry(
        domain="mobile_app",
        title=source,
        state=ConfigEntryState.LOADED,
        version=1,
        minor_version=1,
        discovery_keys={},
        options={},
        source="user",
        unique_id=device_id,
        subentries_data=(),
        data={
            "user_id": owner.user_id,
            "device_id": device_id,
            "device_name": "test_" + source,
            "os_name": "iOS" if source == "ios" else "Android",
            "model": "iPhone" if source == "ios" else "Mobile",
            "webhook_id": "test_" + source,
        },
    )
    messages = []

    async def notify(call):
        messages.append(call.data)

    async def reply(choice, *, wrong=False):
        token = next(
            a["action"] for a in messages[-1]["data"]["actions"] if a["action"].endswith("_" + choice)
        )
        data = {"action": token}
        if source != "ios" or wrong:
            data["device_id"] = "other" if wrong else device_id
        hass.bus.async_fire("mobile_app_notification_action", data, EventOrigin.remote, context=owner)
        await hass.async_block_till_done()

    def with_phone(domain=None, *args, **kwargs):
        return [phone] if domain == "mobile_app" else entries(domain, *args, **kwargs)

    async def stop(*args):
        client.active.return_value = []
        client.app_active.return_value = []

    hass.services.async_register("notify", service, notify)
    person = er.async_get(hass).async_get_or_create(
        "person", "person", "linked", suggested_object_id="driver"
    )
    hass.states.async_set(person.entity_id, "unknown", {"user_id": owner.user_id, "friendly_name": "Driver"})
    with (
        patch.object(hass.config_entries, "async_entries", new=with_phone),
        patch.object(
            hass.config_entries,
            "async_get_entry",
            new=lambda key: phone if key == phone.entry_id else lookup(key),
        ),
        patch.object(client, "active", new=AsyncMock(return_value=[])),
        patch.object(client, "app_active", new=AsyncMock(return_value=[])),
        patch.object(client, "change", new=AsyncMock(side_effect=stop)) as change,
        patch.dict(runtime._completed, clear=True),
    ):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=phone.entry_id, identifiers={("mobile_app", device_id)}, name=source
        )
        bt = "AA:BB:CC:11:22:33 (Family car)"
        if source != "ios":
            sensor = er.async_get(hass).async_get_or_create(
                "sensor" if source == "bluetooth" else "binary_sensor",
                "mobile_app",
                phone.data["webhook_id"]
                + ("_bluetooth_connection" if source == "bluetooth" else "_android_auto"),
                suggested_object_id="renamed_" + source,
                device_id=device.id,
                config_entry=phone,
            )
            hass.states.async_set(
                sensor.entity_id,
                "0" if source == "bluetooth" else "off",
                {"paired_devices": [bt], "connected_paired_devices": []},
            )
        info = await action("fleet", context=owner)
        [mobile] = info["phones"]
        assert mobile["platform"] == ("ios" if source == "ios" else "android")
        assert any(p["person_id"] == person.entity_id for p in info["people"])
        assert "AA:BB" not in str(info)
        options = dict(
            vehicle=VEHICLE,
            context=owner,
            confirm=True,
            return_source=source,
            person_id=person.entity_id,
            phone_id=phone.entry_id,
            bluetooth_id=mobile["bluetooth_devices"][0]["id"] if source == "bluetooth" else "",
        )
        assert (await action("vehicle_settings", **options))["verified"]
        await hass.async_block_till_done()
        assert runtime.fleet.bindings[VEHICLE]["source"] == source
        if source == "ios":
            assert await action("car_connected", vehicle=VEHICLE, context=owner) == {"received": True}
            assert not messages
            with pytest.raises(vol.Invalid):
                await action("car_connected", vehicle=VEHICLE, confirm=True, context=owner)
        client.active.return_value = client.app_active.return_value = [active]
        await action("get_parking")
        if source == "ios":
            await hass.services.async_call(
                "cello", "car_connected", {"vehicle": VEHICLE}, blocking=True, context=owner
            )
        else:
            hass.states.async_set(
                sensor.entity_id,
                "1" if source == "bluetooth" else "on",
                {"paired_devices": [bt], "connected_paired_devices": [bt]},
            )
        await hass.async_block_till_done()
        assert len(messages) == 1 and len(messages[0]["data"]["actions"]) == 3
        await reply("stop", wrong=True)
        assert len(messages) == 1
        await reply("stop")
        change.assert_not_awaited()
        assert len(messages) == 2 and len(messages[1]["data"]["actions"]) == 2
        await reply("confirm")
        change.assert_awaited_once_with("stop_parking", VEHICLE, 4, 2, active, None)
        assert len(messages) == 3 and "החניה הסתיימה" in messages[-1]["title"]
        assert not runtime.data and runtime.last_result["status"] == "verified"
        assert (
            await action(
                "vehicle_settings",
                context=owner,
                vehicle=VEHICLE,
                confirm=True,
                person_id="",
                phone_id="",
                return_source="off",
                bluetooth_id="",
            )
        )["verified"]
        await hass.async_block_till_done()
        assert not runtime.car_return._watch and not runtime.car_return._pending
    hass.services.async_remove("notify", service)
    hass.states.async_remove(person.entity_id)
    if source != "ios":
        hass.states.async_remove(sensor.entity_id)


async def _check_manual_renewal(hass, entry, client, owner, action):
    """Exercise both registered services, including direct-user approval and the final event."""
    runtime = entry.runtime_data
    request = dict(config_entry_id=entry.entry_id, vehicle=VEHICLE, session_id=PARKED.id, confirm=True)
    indirect = Context(user_id=owner.user_id, parent_id=owner.id)
    other = await hass.auth.async_create_user("Second operator", group_ids=[GROUP_ID_ADMIN])
    replacement = replace(PARKED, id=1001, start=NOW, end=NOW + timedelta(hours=3))
    views = ([runtime.selected], [], [replacement])
    entries = hass.config_entries.async_entries
    phones = [
        Mock(
            entry_id=name,
            disabled_by=None,
            state=ConfigEntryState.LOADED,
            data={"user_id": user_id, "device_name": name, "os_name": "iOS", "model": "iPhone"},
        )
        for name, user_id in (("other_phone", other.id), ("owner_phone", owner.user_id))
    ]
    messages = []

    def with_phones(domain=None, *args, **kwargs):
        return phones if domain == "mobile_app" else entries(domain, *args, **kwargs)

    async def receive(call):
        messages.append((call.service, call.data))

    async def check_guards(service, fields):
        for field in fields.keys() - {"config_entry_id"}:
            with pytest.raises(vol.Invalid):
                await action(service, context=owner, **{k: v for k, v in fields.items() if k != field})
        with pytest.raises(vol.Invalid):
            await action(service, context=owner, **{**fields, "confirm": False})
        for denied in (None, indirect):
            with pytest.raises(ServiceValidationError):
                await action(service, context=denied, **fields)

    results = []
    remove_listener = hass.bus.async_listen("cello_parking_result", results.append)
    for phone in phones:
        hass.services.async_register("notify", f"mobile_app_{phone.entry_id}", receive)
    try:
        with (
            patch.object(hass.config_entries, "async_entries", new=with_phones),
            patch.dict(runtime._completed, clear=True),  # Previous synthetic start is outside cooldown.
            patch("custom_components.cello.manual_renewal._now", return_value=NOW),
            patch.object(runtime.auto, "_calendar", new=AsyncMock(return_value=())),
            patch.object(client, "active", new=AsyncMock(side_effect=views)),
            patch.object(client, "app_active", new=AsyncMock(side_effect=views)),
            patch.object(client, "change", new=AsyncMock(return_value=None)) as write,
        ):
            await check_guards("request_renewal", request)
            preview = await action("request_renewal", context=owner, **request)
            assert preview["pending"] and preview["session_id"] == PARKED.id
            approval = {**request, "renewal_id": preview["renewal_id"]}
            await check_guards("confirm_renewal", approval)
            with pytest.raises(vol.Invalid):
                await action("confirm_renewal", context=owner, renewal_id="short", **request)
            with pytest.raises(ServiceValidationError):
                await action("confirm_renewal", context=Context(user_id=other.id), **approval)
            write.assert_not_awaited()
            assert not messages and not results
            assert hass.states.is_state("binary_sensor.cello_stop_pending", "off")
            response = await action("confirm_renewal", context=owner, **approval)
            assert response["verified"] and response["app_verified"]
            assert response["parking"] == replacement.summary()
            with pytest.raises(ServiceValidationError):
                await action("confirm_renewal", context=owner, **approval)
            assert [call.args[0] for call in write.await_args_list] == ["stop_parking", "start_parking"]
            await hass.async_block_till_done()
            [result] = results
            assert result.data["action"] == "extend_parking" and result.data["status"] == "verified"
            assert result.data["notification_source"] == "renewal"
            [(service, message)] = messages
            assert service == "mobile_app_owner_phone"
            assert message["title"] == "Cello" and message["message"] == "החניה הוארכה"
            assert "actions" not in message.get("data", {})
            assert approval["renewal_id"] not in str((result.data, message))
            sensor = hass.states.get("sensor.cello_last_verification")
            assert sensor.state == "verified" and sensor.attributes["action"] == "extend_parking"
    finally:
        remove_listener()
        for phone in phones:
            hass.services.async_remove("notify", f"mobile_app_{phone.entry_id}")


async def _check_fleet(hass, client, owner, action):
    """End-to-end registry, HA storage, live session attributes and a synthetic nickname change."""
    other = "12340000"
    expected = {VEHICLE, other}
    client.active.return_value = [
        PARKED,
        replace(PARKED, vehicle=other, id=1000, start=NOW - timedelta(minutes=30)),
    ]
    await action("get_parking")
    state = hass.states.get("sensor.cello_active_sessions")
    assert state.state == "2"
    assert {row["vehicle"] for row in state.attributes["sessions"]} == expected
    assert all(row["hourly_rate"] == 7 and row["paid_until"] for row in state.attributes["sessions"])
    profiles = hass.states.get("sensor.cello_auto_status").attributes["profiles"]
    assert set(profiles) == expected and not any(row["enabled"] for row in profiles.values())
    assert owner.user_id not in str(profiles)
    first = await action("fleet", context=owner)
    assert not first["auth_issue"] and not first["default_vehicle"]
    assert [car["totals"]["active_seconds"] for car in first["cars"]] == [3600, 1800]
    assert not any(row["removable"] for row in first["cars"])
    assert (
        await action("vehicle_settings", context=owner, vehicle=other, default_vehicle=True, confirm=True)
    )["verified"]
    assert (await action("fleet", context=owner))["default_vehicle"] == other
    assert hass.states.get("select.cello_vehicle").state == VEHICLE
    assert (
        await action("vehicle_settings", context=owner, vehicle=other, default_vehicle=False, confirm=True)
    )["verified"]
    client.active.return_value = []
    await action("get_parking")
    before = {
        "Cars": [{"Number": VEHICLE, "RowNumber": 0}, {"Number": other, "RowNumber": 1}],
        "PendingCars": [],
    }
    after = {"Cars": [before["Cars"][0], dict(before["Cars"][1], Nickname="demo")], "PendingCars": []}
    with patch.object(client, "_request", new=AsyncMock(side_effect=[before, before, {}, after])) as api:
        response = await action(
            "vehicle_preview", context=owner, operation="rename", vehicle=other, nickname="demo"
        )
        key = response["preview_id"]
        assert api.await_count == 1 and api.await_args.kwargs == {"fresh": True}
        with pytest.raises(vol.Invalid):
            await action("vehicle_commit", context=owner, preview_id=key, confirm=False)
        saved = await action("vehicle_commit", context=owner, preview_id=key, confirm=True)
        assert saved["verified"] and saved["vehicle"] == other
        assert api.await_count == 4 and api.await_args_list[2].kwargs["method"] == "PUT"
        with pytest.raises(ServiceValidationError):
            await action("vehicle_commit", context=owner, preview_id=key, confirm=True)
        assert (await action("fleet", context=owner))["cars"][1]["nickname"] == "demo"
    client.change.assert_not_awaited()


async def _check_dashboard(hass, client, owner, action):
    """The new dashboard actions require a direct, signed-in administrator."""
    place = {"vehicle": VEHICLE, "city_id": 4, "zone_id": 2}
    caps = {"vehicle": VEHICLE, "daily": 35, "monthly": 100, "confirm": True}
    member = await hass.auth.async_create_user("Viewer")
    non_admin = Context(user_id=member.id)
    indirect = Context(user_id=owner.user_id, parent_id="indirect")
    month = datetime.now(ISRAEL).strftime("%Y-%m")
    for name, data in (
        ("fleet", {}),
        ("vehicle_preview", {"operation": "delete", "vehicle": VEHICLE}),
        ("vehicle_commit", {"preview_id": "sample", "confirm": True}),
        ("vehicle_settings", {"vehicle": VEHICLE, "default_vehicle": True, "confirm": True}),
        ("set_renewal", {"vehicle": VEHICLE, "enabled": True, "confirm": True}),
        ("renewal_action", {"vehicle": VEHICLE, "action": "skip", "expected_at": "sample", "confirm": True}),
        ("get_journal", {}),
        ("history_report", {"vehicle": VEHICLE}),
        ("preferences", {"vehicle": VEHICLE}),
        ("save_favorite", place),
        ("remove_favorite", place),
        ("set_limits", caps),
        ("account_report", {"vehicle": VEHICLE, "month": month}),
        ("checkout_options", {"vehicle": VEHICLE, "section": "payment"}),
        ("request_checkout", {"vehicle": VEHICLE, "option_id": "a" * 32}),
        ("cancel_checkout", {"vehicle": VEHICLE, "checkout_id": "a" * 32}),
        (
            "confirm_checkout",
            {"vehicle": VEHICLE, "checkout_id": "a" * 32, "accept_terms": True, "confirm": True},
        ),
        ("search_lots", {"query": "sample"}),
        ("download_document", {"kind": "report", "month": month}),
    ):
        for denied in (None, non_admin, indirect):
            with pytest.raises(ServiceValidationError):
                await action(name, context=denied, **data)
    with pytest.raises(ServiceValidationError):
        await action("preferences", context=owner, vehicle="unregistered")
    with pytest.raises(vol.Invalid):
        await action("set_limits", context=owner, **{**caps, "confirm": False})
    await _check_checkout(hass, action, client, owner, member)
    saved = await action("save_favorite", context=owner, **place)
    assert saved["favorites"][0]["zone"] == "חוף"
    assert (await action("set_limits", context=owner, **caps))["monthly"] == 100
    prefs = await action("preferences", context=owner, vehicle=VEHICLE)
    assert prefs["daily"] == 35 and prefs["favorites"] == saved["favorites"]
    assert not (await action("remove_favorite", context=owner, **place))["favorites"]
    await action("set_limits", context=owner, vehicle=VEHICLE, daily=0, monthly=0, confirm=True)
    log = await action("get_journal", context=owner)
    assert log["status"] == "online" and any("מגבלות" in row["label"] for row in log["entries"])
    assert VEHICLE not in str(log)
    report = await action("history_report", context=owner, vehicle=VEHICLE)
    assert "month" in report and "days" in report
    with patch.object(client, "_request", new=AsyncMock(return_value={"List": [], "ParkingLots": []})):
        data = await action("account_report", context=owner, vehicle=VEHICLE, month=month)
        assert data["lots"] == [] and data["tolls"] == [] and data["invoices"] == []
        assert (await action("search_lots", context=owner, query="sample"))["total"] == 0
    with patch("custom_components.cello.dashboard_services.download_document", new=AsyncMock()) as mock:
        mock.return_value = {"pdf": "synthetic"}
        assert (
            await action("download_document", context=owner, month=month, kind="report")
        ) == mock.return_value
        mock.assert_awaited_once_with(client, month, "report", None)
    client.change.assert_not_awaited()


async def _check_simulation(hass, entry, client, owner, action):
    """Exercise a real switch, sensors, owner-bound feedback and HA event callbacks."""
    switch = "switch.cello_parking_detection"
    status = "sensor.cello_detection_status"
    service = "mobile_app_simulated"
    messages = []

    async def receive(call):
        messages.append(call.data)

    async def toggle(operation):
        await hass.services.async_call(
            "switch", operation, {"entity_id": switch}, blocking=True, context=Context(user_id=owner.user_id)
        )

    hass.services.async_register("notify", service, receive)
    phone = Mock(entry_id="synthetic-iphone", data={"device_id": "demo"})
    ids = {
        "gps": "device_tracker.sim_demo",
        "activity": "sensor.sim_activity",
        "location_permission": "sensor.sim_location_permission",
    }
    hass.states.async_set(ids["location_permission"], "Denied")
    with (
        patch("custom_components.cello.simulation._phone", return_value=(phone, service)),
        patch("custom_components.cello.simulation._sources", return_value=ids),
    ):
        sim = entry.runtime_data.simulation
        await toggle("turn_on")
        assert hass.states.get(switch).state == "on"
        await sim.tick()
        assert hass.states.get(status).state == "permission"
        no_gps = await action("check_location", context=owner)
        assert no_gps["status"] == "unavailable" and no_gps["registered"] is None
        client.geo_locations.assert_not_awaited()
        hass.states.async_set(ids["location_permission"], "Always")
        hass.states.async_set(
            ids["gps"],
            "not_home",
            {
                "latitude": 10.12345,
                "longitude": 20.67891,
                "gps_accuracy": 9,
                "source_type": "gps",
                "speed": 0,
            },
        )
        hass.states.async_set(ids["activity"], "Walking", {"confidence": "High"})
        client.geo_locations.return_value = {
            "Status": 200,
            "Cities": [{"ID": 4, "Zones": [{"ID": 2}, {"ID": 6}]}],
        }
        await sim.tick()
        state = hass.states.get(status)
        assert state.state == "monitoring"
        assert state.attributes["accuracy_m"] == 9 and "latitude" not in state.attributes
        details = await action("check_location", context=owner)
        assert details["status"] == "ambiguous" and len(details["candidates"]) == 2
        assert "latitude" not in str(details)
        assert "suggestion" not in details
        choice = dict(location_token=details["location_token"], city_id=4, zone_id=6)
        assert await action("remember_zone", context=owner, **choice) == {"saved": True}
        again = await action("check_location", context=owner, vehicle=sim.profile["vehicle"], passive=True)
        assert again["suggestion"] == details["candidates"][1] and again["match"] is None
        assert again["status"] == "ambiguous" and not messages
        with pytest.raises(ServiceValidationError):
            await action("remember_zone", context=owner, **choice)
        for kind in ("arrival", "departure"):
            outcome = await action("test_detection", context=owner, kind=kind)
            assert outcome == {"sent": True} and hass.states.get(status).state == "demo_" + kind
            yes = messages[-1]["data"]["actions"][0]["action"]
            hass.bus.async_fire(
                "mobile_app_notification_action", {"action": yes}, context=Context(user_id=owner.user_id)
            )
            await hass.async_block_till_done()
            assert hass.states.get(status).state == "accepted_" + kind
        assert len(messages) == 2 and "10.12345" not in str(messages)
        assert hass.states.get("binary_sensor.cello_stop_pending").state == "off"
        assert hass.states.get("switch.cello_auto_extend").state == "off"
        await toggle("turn_off")
        assert hass.states.get(status).state == "off"
        assert not sim._subscriptions
        assert (await action("list_plans", context=owner))["plans"] == []
        client.change.assert_not_awaited()
    hass.services.async_remove("notify", service)


async def _check_planner(hass, entry, client, owner, action):
    """Exercise the registered actions, real HA Store and reload without a parking session."""
    other = Context(user_id=(await hass.auth.async_create_user("Second synthetic user")).id)
    child = Context(user_id=owner.user_id, parent_id=owner.id)
    today = datetime.now(ISRAEL).date()
    sunday = today + timedelta(days=7 - today.isoweekday() % 7)
    start = datetime.combine(sunday, time(9, 30), ISRAEL)
    fields = {
        "vehicle": VEHICLE,
        "city_id": 4,
        "zone_id": 2,
        "date": sunday.isoformat(),
        "time": "09:30",
        "weekdays": [],
        "reminder_minutes": 15,
        "auto_extend": False,
    }
    with (
        patch("custom_components.cello.CelloClient", return_value=client),
        patch(
            "custom_components.cello.automatic.AutoParking._phones", return_value={"demo": "mobile_app_test"}
        ),
        patch("custom_components.cello.automatic.AutoParking._calendar", return_value=frozenset()),
    ):
        with pytest.raises(ServiceValidationError):
            await action("list_plans")
        with pytest.raises(ServiceValidationError):
            await action("preview_plan", context=child, **fields)
        with pytest.raises(ServiceValidationError):
            await action("preview_plan", context=other, **fields)
        query = {key: fields[key] for key in ("vehicle", "city_id", "zone_id", "date", "time")}
        with pytest.raises(ServiceValidationError):
            await action("parking_availability", context=child, **query)
        with pytest.raises(vol.Invalid):
            await action(
                "parking_availability", context=owner, **{k: v for k, v in query.items() if k != "time"}
            )
        open_hours = await action("parking_availability", context=owner, **query)
        assert open_hours["status"] == "open" and not open_hours["active"]
        evening = {**query, "date": (sunday - timedelta(days=1)).isoformat(), "time": "21:00"}
        closed = await action("parking_availability", context=owner, **evening)
        assert closed["status"] == "closed" and not closed["covered"]
        assert closed["next_at"] == start.replace(hour=8, minute=0).isoformat()
        single = await action("preview_plan", context=owner, **fields)
        assert single["next_at"] == start.isoformat()
        assert single["price"] == 7 and single["weekdays"] == []
        assert (await action("list_plans", context=owner))["plans"] == []
        consent = {"preview_id": single["preview_id"], "confirm": True}
        for unauthorized in (other, child):
            with pytest.raises(ServiceValidationError):
                await action("save_plan", context=unauthorized, **consent)
        with pytest.raises(vol.Invalid):
            await action("save_plan", context=owner, preview_id=single["preview_id"], confirm=False)
        [saved] = (await action("save_plan", context=owner, **consent))["plans"]
        assert saved["next_at"] == start.isoformat()
        assert (await action("list_plans", context=other))["plans"] == []
        with pytest.raises(ServiceValidationError):
            await action("save_plan", context=owner, **consent)
        original = {"plan_id": saved["plan_id"], "revision": saved["revision"]}
        weekly = {**fields, **original, "weekdays": [0, 2, 4], "time": "opening", "auto_extend": True}
        preview = await action("preview_plan", context=owner, **weekly)
        assert [r["weekday"] for r in preview["rates"]] == [0, 2, 4]
        assert preview["next_at"] == start.replace(hour=8, minute=0).isoformat()
        edited = await action("save_plan", context=owner, preview_id=preview["preview_id"], confirm=True)
        [current] = edited["plans"]
        assert current["plan_id"] == saved["plan_id"] and current["revision"] != saved["revision"]
        assert current["weekdays"] == [0, 2, 4] and current["auto_extend"] is True
        existing = await action("parking_availability", context=owner, **evening)
        assert existing["covered"] and existing["exact_match"] and existing["existing"] == current
        client.change.assert_not_awaited()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert await action("list_plans", context=owner) == edited
        assert entry.runtime_data.planner._timer is not None
        with pytest.raises(ServiceValidationError):
            await action("cancel_plan", context=owner, confirm=True, **original)
        cancel = {"plan_id": current["plan_id"], "revision": current["revision"], "confirm": True}
        with pytest.raises(ServiceValidationError):
            await action("cancel_plan", context=other, **cancel)
        assert (await action("cancel_plan", context=owner, **cancel))["plans"] == []
        assert entry.runtime_data.planner._timer is None
        assert (await action("list_plans", context=owner))["plans"] == []


async def _check_ticket_review(hass, action, owner, member, kind, code):
    """Dispatch through HA's actual command schema and admin guard, without a network socket."""
    admin = await hass.auth.async_get_user(owner.user_id)
    args = {"vehicle": VEHICLE, "context": owner}
    data = await action("checkout_options", **args, section="payment", query="חניון")
    [choice] = data["items"][0]["offers"]
    assert choice["ticket_type"] == kind
    fields = {"type": "cello/review_ticket", "vehicle": VEHICLE, "option_id": choice["option_id"]}

    async def dispatch(user, **params):
        reply = hass.loop.create_future()
        connection = ActiveConnection(Mock(), hass, reply.set_result, user, Mock(id="synthetic"))
        try:
            connection.async_handle({"id": 1, **fields, **params})
            async with asyncio.timeout(5):
                raw = await reply
            message = raw if isinstance(raw, dict) else json.loads(raw)
            assert message["id"] == 1 and message["type"] == "result"
            assert code not in repr(message)
            return message
        finally:
            connection.async_handle_close()

    for invalid in ({}, {"code": code, "confirm": True}):
        assert (await dispatch(admin, **invalid))["error"]["code"] == "invalid_format"
    assert (await dispatch(member, code=code))["error"]["code"] == "unauthorized"
    for change in (
        {"vehicle": "12340000"},
        {"config_entry_id": "unknown"},
        {"code": "bad code"},
        {"code": "12"},
        {"code": 1234},
        {"code": code * 120},
    ):
        assert (await dispatch(admin, **({"code": code} | change)))["error"]["code"] == "invalid_review"
    with pytest.raises(ServiceValidationError):
        await action("request_checkout", **args, option_id=choice["option_id"])
    result = await dispatch(admin, code=code)
    assert result["success"]
    review = result["result"]
    assert review["ticket_type"] == kind and review["vehicle"] == VEHICLE
    assert review["ticket_suffix"] == (code[-4:] if len(code) >= 8 else code[-2:])
    assert review["expires_in"] == 90 and "code" not in review
    assert await action("cancel_checkout", **args, checkout_id=review["checkout_id"]) == {"cancelled": True}
    assert (await dispatch(admin, code=code))["error"]["code"] == "invalid_review"
    with pytest.raises(ServiceValidationError):
        await action("cancel_checkout", **args, checkout_id=review["checkout_id"])


async def _check_checkout(hass, action, client, owner, member):
    """Exercise the real HA service registry with a synthetic lot and strictly fake transport."""
    submitted = []
    lot = {"ID": 5, "Name": "חניון", "Address": "כתובת", "ConfirmationType": 9, "Status": None}
    active = []

    async def fake(route, *, params=None, fresh=False, body=None):
        if body is not None:
            assert route == "ParkingLot/ApprovePayment"
            submitted.append(body)
            active.append(
                {
                    "ID": 17,
                    "CustomerID": 22,
                    "CarNumber": VEHICLE,
                    "ParkingLotID": 5,
                    "DateIn": "02-01-2024 15:20",
                    "Status": 1,
                }
            )
            return {"TransactionId": 17}
        assert fresh
        return {
            "App/GetStatus": {"ActiveParkingLotSessions": active},
            "AccountSettings/GetServices": {"Settings": {"ServiceStatus": True, "ParkingLotsService": True}},
            "ParkingLot/GetAutoApprovalParkingLots": {"Data": {}},
            "ParkingLot/Search": {"ParkingLots": [lot]},
            "Car": {"Cars": [{"Number": VEHICLE}], "PendingCars": []},
        }[route]

    owner_args = {"vehicle": VEHICLE, "context": owner}
    with (
        patch.object(client, "_request", new=AsyncMock(side_effect=fake)) as transport,
        patch.object(client, "customer_id", new="22", create=True),
    ):
        events = []
        unsubscribe = hass.bus.async_listen(EVENT_CALL_SERVICE, events.append)
        try:
            for method, kind, code in (
                (3, "qr", "https://scan.example.invalid/t/0099"),
                (7, "barcode", "00X67"),
            ):
                lot["ConfirmationType"] = method
                await _check_ticket_review(hass, action, owner, member, kind, code)
                await hass.async_block_till_done()
                assert events and code not in repr([event.data for event in events])
                assert code not in repr(transport.await_args_list) and not submitted
        finally:
            unsubscribe()
        lot["ConfirmationType"] = 9
        for dismiss in (True, False):
            data = await action("checkout_options", **owner_args, section="payment", query="חניון")
            [choice] = data["items"][0]["offers"]
            review = await action("request_checkout", **owner_args, option_id=choice["option_id"])
            confirm = {**owner_args, "checkout_id": review["checkout_id"], "confirm": True}
            with pytest.raises(vol.Invalid):
                await action("confirm_checkout", **confirm, accept_terms=False)
            assert not submitted
            if dismiss:
                await action("cancel_checkout", **owner_args, checkout_id=review["checkout_id"])
            else:
                assert (await action("confirm_checkout", **confirm, accept_terms=True))["verified"]
            with pytest.raises(ServiceValidationError):
                await action("confirm_checkout", **confirm, accept_terms=True)
        assert submitted == [{"ParkingLotID": 5, "CodeType": 9, "Code": VEHICLE, "Approved": True}]


def test_service_metadata_and_translation_parity():
    component = ROOT / "custom_components" / "cello"
    meta = yaml.safe_load((component / "services.yaml").read_text())
    for lang in ("he", "en"):
        strings = yaml.safe_load((component / "translations" / f"{lang}.json").read_text())
        assert set(meta) == set(strings["services"])
        for name in meta:
            assert set(meta[name]["fields"]) == set(strings["services"][name]["fields"])
