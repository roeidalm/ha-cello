"""Private, per-vehicle phone/person settings. No remote services or location required."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError

from custom_components.cello import car_links as links
from custom_components.cello.fleet import FLEET_SERVICES, Fleet, _decode
from custom_components.cello.history import Totals

CAR, OTHER = "00001111", "00002222"
PHONE, PERSON = "companion", "person.driver"
A, B = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
BT, AA = "sensor.renamed", "binary_sensor.renamed"
SETTINGS = vol.Schema(FLEET_SERVICES["vehicle_settings"])


def state(paired=None, online=None, value="1", **attrs):
    return State(
        BT,
        value,
        {
            "paired_devices": [A + " (Car)", B] if paired is None else paired,
            "connected_paired_devices": [] if online is None else online,
            **attrs,
        },
    )


@pytest.fixture
def home(monkeypatch):
    app = SimpleNamespace(
        entry_id=PHONE,
        disabled_by=None,
        state=ConfigEntryState.LOADED,
        data={
            "device_name": "mobile",
            "user_id": "driver",
            "os_name": "Android",
            "device_id": "handset",
            "webhook_id": "registration",
        },
    )
    user = SimpleNamespace(name="Test", is_active=True, is_admin=True)
    states = {
        BT: state(),
        AA: State(AA, "off"),
        PERSON: State(PERSON, "unknown", {"user_id": "driver", "friendly_name": "Person"}),
        "person.other": State("person.other", "home", {"user_id": "other"}),
        "person.unlinked": State("person.unlinked", "home"),
    }
    hass = Mock()
    hass.states.get.side_effect = states.get
    hass.states.async_all.side_effect = lambda d: [s for s in states.values() if s.domain == d]
    hass.services.has_service.side_effect = lambda domain, service: (
        (domain, service) == ("notify", "mobile_app_mobile")
    )
    hass.config_entries.async_entries.return_value = [app]
    hass.auth.async_get_user = AsyncMock(side_effect=lambda owner: user if owner == "driver" else None)
    devices = [SimpleNamespace(id="registry", disabled_by=None, identifiers={("mobile_app", "handset")})]
    sensors = [
        SimpleNamespace(
            platform="mobile_app",
            domain=entity_id.split(".")[0],
            config_entry_id=PHONE,
            device_id="registry",
            disabled_by=None,
            unique_id="registration_" + suffix,
            entity_id=entity_id,
        )
        for entity_id, suffix in ((BT, "bluetooth_connection"), (AA, "android_auto"))
    ]
    person = SimpleNamespace(platform="person", disabled_by=None)
    er = Mock()
    er.async_get.return_value = person
    monkeypatch.setattr(links.er, "async_get", Mock(return_value=er))
    monkeypatch.setattr(
        links.er, "async_entries_for_config_entry", lambda reg, p: sensors if p == PHONE else []
    )
    monkeypatch.setattr(links.dr, "async_get", Mock())
    monkeypatch.setattr(
        links.dr, "async_entries_for_config_entry", lambda reg, p: devices if p == PHONE else []
    )
    c = Mock(
        hass=hass, data=[], last_update_success=True, stop_request=None, _changing=set(), _lock=asyncio.Lock()
    )
    c.vehicles = c.vehicle_choices = [CAR, OTHER]
    c.has_offer.return_value = False
    c.client.catalog = {}
    c.auto.states = []
    c.auto.for_vehicle.return_value = Mock(_lock=asyncio.Lock(), attributes={}, status="idle", enabled=False)
    c.simulation = Mock(_lock=asyncio.Lock(), profile={})
    c.planner = Mock(_lock=asyncio.Lock(), _plans={})
    c.stats.summary.return_value = Totals(0, 0, 0, 0, 0, 0, 0)
    c.fleet = fleet = Fleet(c)
    storage = {}
    fleet._store = Mock(
        async_save=AsyncMock(side_effect=lambda data: storage.update(deepcopy(data))),
        async_load=AsyncMock(side_effect=lambda: deepcopy(storage)),
    )

    async def save(source="off", bluetooth="", owner="driver", car=CAR, **opts):
        data = SETTINGS(
            dict(
                vehicle=car,
                confirm=True,
                phone_id=PHONE,
                person_id=PERSON,
                return_source=source,
                bluetooth_id=bluetooth,
            )
            | opts
        )
        await fleet.action(
            SimpleNamespace(service="vehicle_settings", data=data, context=SimpleNamespace(user_id=owner))
        )
        return fleet.bindings.get(car)

    return SimpleNamespace(
        app=app,
        user=user,
        states=states,
        devices=devices,
        sensors=sensors,
        person=person,
        hass=hass,
        c=c,
        fleet=fleet,
        storage=storage,
        save=save,
    )


async def test_fleet_discovery_and_target_opaque_even_after_phone_or_device_name_changes(home):
    h = home
    read = await h.fleet.read("driver")
    assert read["people"] == [{"person_id": PERSON, "user_id": "driver", "name": "Person"}]
    [phone] = read["phones"]
    assert phone["platform"] == "android" and phone["bluetooth_available"] and phone["android_auto_available"]
    assert all(
        value not in repr(read)
        for value in (A, B, "handset", "registry", "registration", "mobile_app_mobile")
    )
    first, second = phone["bluetooth_devices"]
    assert first["name"].startswith("Car") and first["id"] != second["id"]
    pair = await h.save("bluetooth", first["id"])
    assert _decode(h.storage)[1][CAR] == pair and A not in repr(h.storage)
    read = await h.fleet.read("driver")
    one, two = read["cars"]
    assert one["phone_id"] == PHONE and one["person_id"] == PERSON and one["return_source"] == "bluetooth"
    assert one["bluetooth_id"] == first["id"] and two["return_source"] == "off" and two["person_id"] is None
    assert await links.resolve_link(h.hass, pair) == {
        "service": "mobile_app_mobile",
        "device_id": "handset",
        "registry_id": "registry",
        "platform": "android",
        "entity_id": BT,
    }
    assert links.connected(state(online=[B]), pair) is False
    assert links.connected(state(online=[B, A.lower() + " (Renamed)"]), pair) is True
    h.states[BT] = state([A + " (" + B + ")"])
    assert B not in repr(await h.fleet.read("driver"))
    h.app.entry_id = "new"
    assert not await links.resolve_link(h.hass, pair)
    assert links.connected(state(online=[A]), pair | {"phone": "new"}) is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        state(value="unknown"),
        state(value="unavailable"),
        state(restored=True),
        state([]),
        state([B]),
        state([""]),
        state([A], ["bad"]),
        state([A], [B]),
        state("malformed"),
        state(online="bad"),
        state([A, {}]),
        State(BT, "1", {}),
    ],
)
def test_incomplete_bluetooth_is_never_an_edge(home, bad):
    key = links.phone_options(home.hass, home.app)["bluetooth_devices"][0]["id"]
    assert links.connected(bad, {"source": "bluetooth", "phone": PHONE, "bluetooth": key}) is None


async def test_auto_works_without_gps_or_state_at_startup(home):
    pair = await home.save("android_auto")
    assert links.connected(home.states[AA], pair) is False
    assert links.connected(State(AA, "on"), pair) is True
    assert links.connected(State(AA, "on", {"restored": True}), pair) is None
    assert links.connected(State(AA, "unavailable"), pair) is None
    del home.states[AA]
    assert (await links.resolve_link(home.hass, pair))["entity_id"] == AA
    assert (await home.fleet.check_owner(CAR, "driver"))["phone_id"] == PHONE
    await home.save("off")
    assert "source" not in home.fleet.bindings[CAR]
    assert await home.save(person_id="", phone_id="") is None


async def test_ios_signal_vehicle_specific_and_legacy_unchanged(home):
    h = home
    h.app.data.update(os_name="iOS", model="iPhone")
    old = await h.save(person_id="")
    assert old == {"owner": "driver", "phone": PHONE}
    assert not await links.resolve_link(h.hass, old)
    pair = await h.save("ios")
    assert await h.save("ios", car=OTHER) == pair
    resolved = await links.resolve_link(h.hass, pair)
    assert resolved["platform"] == "ios" and resolved["entity_id"] is None
    assert not links.phone_options(h.hass, h.app)["bluetooth_devices"]
    with pytest.raises(ServiceValidationError):
        await h.fleet.settings(CAR, "driver", {"phone_id": ""})
    assert h.fleet.bindings[CAR] == pair
    with pytest.raises(ServiceValidationError):
        await h.save("android_auto")


@pytest.mark.parametrize(
    "reason",
    [
        "person_removed",
        "person_owner",
        "person_unavailable",
        "person_restored",
        "person_disabled",
        "spoofed_person",
        "admin",
        "inactive",
        "wrong_os",
        "missing_user",
        "lost_phone",
        "disabled",
        "unloaded",
        "renamed",
        "missing_device",
        "changed_device",
        "ambiguous_device",
        "unregistered",
        "disabled_device",
        "sensor_deleted",
        "sensor_disabled",
        "sensor_type",
        "sensor_platform",
        "sensor_device",
        "sensor_duplicate",
        "sensor_entry",
        "sensor_unique_id",
        "missing_webhook",
    ],
)
async def test_stale_or_ambiguous_links_cannot_be_used_or_saved(home, reason):
    h = home
    pair = await h.save("android_auto")
    if reason == "person_removed":
        del h.states[PERSON]
    elif reason == "person_owner":
        h.states[PERSON] = State(PERSON, "home", {"user_id": "other"})
    elif reason == "person_unavailable":
        h.states[PERSON] = State(PERSON, "unavailable", {"user_id": "driver"})
    elif reason == "person_restored":
        h.states[PERSON] = State(PERSON, "home", {"user_id": "driver", "restored": True})
    elif reason == "person_disabled":
        h.person.disabled_by = "user"
    elif reason == "spoofed_person":
        h.person.platform = "template"
    elif reason == "admin":
        h.user.is_admin = False
    elif reason == "inactive":
        h.user.is_active = False
    elif reason == "wrong_os":
        h.app.data.update(os_name="iOS", model="iPhone")
    elif reason == "missing_user":
        h.hass.auth.async_get_user.side_effect = lambda _owner: None
    elif reason == "lost_phone":
        h.app.data["user_id"] = "other"
    elif reason == "disabled":
        h.app.disabled_by = "user"
    elif reason == "unloaded":
        h.app.state = ConfigEntryState.NOT_LOADED
    elif reason == "renamed":
        h.app.data.update(device_name="missing")
    elif reason == "missing_device":
        del h.app.data["device_id"]
    elif reason == "changed_device":
        h.app.data["device_id"] = "replaced"
    elif reason == "ambiguous_device":
        h.devices.append(h.devices[0])
    elif reason == "unregistered":
        h.devices.clear()
    elif reason == "disabled_device":
        h.devices[0].disabled_by = "user"
    elif reason == "sensor_deleted":
        h.sensors.pop()
    elif reason == "sensor_disabled":
        h.sensors[-1].disabled_by = "user"
    elif reason == "sensor_type":
        h.sensors[-1].domain = "sensor"
    elif reason == "sensor_platform":
        h.sensors[-1].platform = "template"
    elif reason == "sensor_device":
        h.sensors[-1].device_id = "another"
    elif reason == "sensor_duplicate":
        h.sensors.append(h.sensors[-1])
    elif reason == "sensor_entry":
        h.sensors[-1].config_entry_id = "another"
    elif reason == "sensor_unique_id":
        h.sensors[-1].unique_id = "wrong_android_auto"
    elif reason == "missing_webhook":
        del h.app.data["webhook_id"]
    assert await links.resolve_link(h.hass, pair) is None
    with pytest.raises(ServiceValidationError):
        await h.save("android_auto")
    if reason.startswith("person") or reason == "spoofed_person":
        with pytest.raises(ServiceValidationError):
            h.fleet.authorize(CAR, "driver")


@pytest.mark.parametrize(
    "source,overrides",
    [
        ("ios", {}),
        ("android_auto", {"person_id": ""}),
        ("android_auto", {"person_id": "person.other"}),
        ("android_auto", {"phone_id": ""}),
        ("off", {"person_id": "person.unlinked"}),
        ("off", {"person_id": "sensor.forged"}),
        ("bluetooth", {}),
        ("bluetooth", {"bluetooth_id": "b" * 32}),
        ("bluetooth", {"bluetooth_id": A}),
        ("off", {"bluetooth_id": "a" * 32}),
        ("android_auto", {"bluetooth_id": "a" * 32}),
        ("webhook", {}),
    ],
)
async def test_mismatched_selections_are_atomic(home, source, overrides):
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await home.save(source, default_vehicle=True, **overrides)
    assert not home.storage and not home.fleet.defaults
    home.c.client.assert_not_called()


@pytest.mark.parametrize("source", ["bluetooth", "android_auto"])
async def test_no_reuse_with_multiple_cars_or_storage_corruption(home, source):
    h = home
    keys = [d["id"] for d in links.phone_options(h.hass, h.app)["bluetooth_devices"]]
    bluetooth = keys[0] if source == "bluetooth" else ""
    pair = await h.save(source, bluetooth)
    with pytest.raises(ServiceValidationError):
        await h.save(source, bluetooth, car=OTHER)
    with pytest.raises(ServiceValidationError):
        if source == "bluetooth":
            await h.save("android_auto", car=OTHER)
        else:
            await h.save("bluetooth", keys[0], car=OTHER)
    with pytest.raises(ValueError):
        _decode({"defaults": {}, "bindings": {CAR: pair, OTHER: pair}})
    assert not h.fleet.bindings.get(OTHER)
    if source == "bluetooth":
        assert (await h.save(source, keys[1], car=OTHER))["bluetooth"] == keys[1]


@pytest.mark.parametrize(
    "reason", ["active", "proposal", "pending_stop", "offline", "other_driver", "other_phone", "other_user"]
)
async def test_cannot_reassign_with_active_or_conflicting_cars(home, reason):
    h, c = home, home.c
    prior = await h.save()
    profile = {"phone": PHONE, "owner": "driver", "vehicle": CAR}
    c.auto.states = [profile]
    c.data = [Mock(vehicle=OTHER)]
    if reason == "active":
        c.data = [Mock(vehicle=CAR)]
    elif reason == "proposal":
        c.has_offer.return_value = True
    elif reason == "pending_stop":
        c.stop_request = Mock(parking=Mock(vehicle=CAR))
    elif reason == "offline":
        c.last_update_success = False
    elif reason == "other_driver":
        profile["owner"] = "other"
    elif reason == "other_phone":
        profile["phone"] = "another"
    with pytest.raises(ServiceValidationError):
        await h.save("android_auto", owner="other" if reason == "other_user" else "driver")
    assert h.fleet.bindings[CAR] == prior
    c.auto.states = [{"phone": PHONE, "owner": "driver", "vehicle": CAR}]
    c.data = [Mock(vehicle=OTHER)]
    c.has_offer.return_value = False
    c.stop_request = None
    c.last_update_success = True
    assert (await h.save("android_auto"))["source"] == "android_auto"
    assert not c.client.mock_calls
