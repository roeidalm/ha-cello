"""Exercise the dry-run iPhone workflow with an isolated clock, registry, and Cello client."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.cello import simulation
from custom_components.cello.api import CelloClient, CelloError, Parking

USER, PHONE, VEHICLE = "synthetic-owner", "mock-device", "00000001"
GPS = "device_tracker.simulated"
ACTIVITY = "sensor.simulated_activity"
PERMISSION = "sensor.simulated_location_permission"
LAT, LON = 10.1234567, 20.7654321
START = datetime(2030, 2, 7, 10, tzinfo=UTC)
PARKED = Parking(54, VEHICLE, 7, 5, "אזור", START, START + timedelta(hours=1), START, 6, 13)
RATE = dict(
    CityID=7,
    ZoneID=5,
    ID=13,
    TypeID=1,
    DaysOfWeek=31,
    CategoryTypeID=4,
    BeginAt="08:00",
    EndAt="18:00",
    HourPrice=6.0,
)


def device():
    return SimpleNamespace(
        entry_id=PHONE,
        disabled_by=None,
        state=ConfigEntryState.LOADED,
        data=dict(
            user_id=USER, device_name="Synthetic Phone", os_name="iOS", model="iPhone99", device_id="mock"
        ),
    )


def entity(name, uid):
    return SimpleNamespace(
        entity_id=name,
        unique_id=uid,
        domain=name.split(".")[0],
        platform="mobile_app",
        disabled_by=None,
        device_id="device",
    )


def catalog(*zones):
    return {"Status": 200, "Cities": [{"ID": 7, "Zones": [{"ID": z} for z in zones]}]}


def check_private(value):
    text = repr(value)
    for term in ("latitude", "longitude", "10.123", str(LON)):
        assert term not in text


class Harness:
    def __init__(self, patch):
        self.seconds = 0
        self.saved = {}
        self.states = {}
        self.phone = device()
        self.apps = [self.phone]
        self.entities = [
            entity(GPS, "mock"),
            entity(ACTIVITY, "mock_activity"),
            entity(PERMISSION, "mock_location_permission"),
        ]
        self.permission = "Always"
        self.owner = SimpleNamespace(is_active=True, is_admin=True)
        self.hass = Mock()
        self.hass.auth.async_get_user = AsyncMock(return_value=self.owner)
        self.hass.services.has_service.return_value = True
        self.send = self.hass.services.async_call = AsyncMock()
        self.hass.config_entries.async_entries.return_value = self.apps
        self.hass.states.get.side_effect = self.states.get
        self.client = Mock(spec=CelloClient)
        self.client.geo_locations.return_value = catalog(5)
        self.client.tariffs.return_value = [RATE]
        self.c = SimpleNamespace(
            hass=self.hass,
            entry=Mock(entry_id="mock-cello"),
            client=self.client,
            vehicle=VEHICLE,
            vehicles=[VEHICLE],
            data=[],
            last_update_success=True,
            locations={7: ("עיר לדוגמה", {5: "05 · מרכז", 6: "06 · צפון"})},
            auto=SimpleNamespace(_calendar=AsyncMock(return_value=frozenset())),
            async_refresh=AsyncMock(),
            async_update_listeners=Mock(),
            change=AsyncMock(),
        )
        self.client.active.side_effect = lambda: list(self.c.data)
        self.client.app_active.side_effect = lambda: list(self.c.data)
        self.store = Mock(
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
            async_save=AsyncMock(side_effect=self.save),
        )
        patch.setattr(simulation, "Store", Mock(return_value=self.store))
        patch.setattr(simulation, "_now", lambda: self.now)
        patch.setattr(simulation, "monotonic", lambda: 1000 + self.seconds)
        patch.setattr(simulation.er, "async_get", Mock())
        patch.setattr(simulation.er, "async_entries_for_config_entry", Mock(return_value=self.entities))
        for helper in (
            "async_at_started",
            "async_track_time_interval",
            "async_track_state_change_event",
            "async_track_state_report_event",
            "async_call_later",
        ):
            patch.setattr(simulation, helper, Mock())
        self.sim = None

    @property
    def now(self):
        return START + timedelta(seconds=self.seconds)

    def save(self, profile):
        check_private(profile)
        self.saved = deepcopy(profile)

    async def boot(self):
        if self.sim:
            self.sim.close()
        self.sim = simulation.ParkingSimulation(self.c)
        await self.sim.load()
        self.sim.setup()
        self.sim.start(self.hass)

    def report(self, seconds, activity="Stationary", metres=0, speed=0, **attrs):
        self.seconds = seconds
        gps = dict(
            latitude=LAT + metres / 111195, longitude=LON, gps_accuracy=8, speed=speed, source_type="gps"
        )
        self.states[GPS] = SimpleNamespace(
            state="not_home", attributes={**gps, **attrs}, last_reported=self.now
        )
        self.states[ACTIVITY] = SimpleNamespace(
            state=activity, attributes={"confidence": "High"}, last_reported=self.now
        )
        self.states[PERMISSION] = SimpleNamespace(
            state=self.permission, attributes={}, last_reported=self.now
        )

    async def tick(self, *args, **kwargs):
        if args or kwargs:
            self.report(*args, **kwargs)
        await self.sim._process(self.now)
        check_private(self.sim.attributes)

    async def arrive(self):
        await self.tick(1, "Automotive", -100, 10)
        await self.tick(14, "Walking", 0, 1)
        await self.tick(37, "Walking", 20, 1)

    def payload(self):
        call = self.send.await_args
        assert call.args[:2] == ("notify", "mobile_app_synthetic_phone")
        assert call.kwargs["blocking"]
        payload = call.args[2]
        assert "בדיקה" in payload["title"]
        assert "חניה" in payload["message"]
        assert VEHICLE not in repr(payload)
        return payload

    def buttons(self):
        buttons = self.payload()["data"]["actions"]
        assert all(x["authenticationRequired"] for x in buttons)
        return {x["action"].rsplit("_", 1)[-1]: x["action"] for x in buttons}

    async def press(self, action, owner=USER, parent=None):
        await self.sim.mobile(
            SimpleNamespace(data={"action": action}, context=SimpleNamespace(user_id=owner, parent_id=parent))
        )

    async def service(self, service="check_location", owner=USER, parent=None, **args):
        out = await self.sim.action(
            SimpleNamespace(
                service=service, data=args, context=SimpleNamespace(user_id=owner, parent_id=parent)
            )
        )
        check_private(out)
        return out


@pytest.fixture
async def lab(monkeypatch):
    h = Harness(monkeypatch)
    await h.boot()
    yield h
    h.sim.close()
    # Every test, including acceptance and all errors, is subject to the same no-write checks.
    h.client.change.assert_not_awaited()
    h.c.change.assert_not_awaited()
    h.c.async_refresh.assert_not_awaited()
    h.c.async_update_listeners.assert_not_called()
    assert all(c[0] in ("geo_locations", "tariffs", "active", "app_active") for c in h.client.method_calls)
    for sent in h.send.await_args_list:
        assert sent.args[:2] == ("notify", "mobile_app_synthetic_phone")
        check_private(sent.args[2])
    check_private(h.saved)


@pytest.fixture
async def enabled(lab):
    await lab.sim.configure(USER, True)
    return lab


@pytest.mark.parametrize(
    "problem",
    [
        "not_admin",
        "inactive",
        "other_device",
        "missing",
        "not_iphone",
        "collision",
        "duplicate",
        "no_service",
        "bad_car",
    ],
)
async def test_requires_unique_owned_available_phone_and_admin(lab, problem):
    if problem == "not_admin":
        lab.owner.is_admin = False
    elif problem == "inactive":
        lab.owner.is_active = False
    elif problem == "other_device":
        lab.phone.data["user_id"] = "other"
    elif problem == "missing":
        lab.phone.state = ConfigEntryState.NOT_LOADED
    elif problem == "not_iphone":
        lab.phone.data["model"] = "iPad"
    elif problem in ("collision", "duplicate"):
        extra = device()
        extra.entry_id = "extra"
        if problem == "collision":
            extra.data["user_id"] = "other"
        else:
            extra.data["device_name"] = "second"
        lab.apps.append(extra)
    elif problem == "no_service":
        lab.hass.services.has_service.return_value = False
    else:
        lab.c.vehicles = []
    with pytest.raises(ServiceValidationError):
        await lab.sim.configure(USER, True)
    assert not lab.saved and not lab.sim.enabled
    lab.send.assert_not_awaited()


async def test_opt_in_reboot_binds_phone_vehicle_and_discard_old_evidence(lab):
    h = lab
    assert not h.sim.enabled and h.sim.status == "off"
    with pytest.raises(ServiceValidationError):
        await h.service()
    await h.sim.configure(USER, True)
    assert h.saved == {"owner": USER, "phone": PHONE, "vehicle": VEHICLE}
    await h.tick(10, "Automotive", 0, 9)
    h.seconds = 15
    await h.boot()
    await h.tick()
    assert h.sim.status == "waiting_gps"
    await h.tick(30, "Walking", 5, 1)
    await h.tick(60, "Walking", 35, 1)
    h.send.assert_not_awaited()
    with pytest.raises(ServiceValidationError):
        await h.sim.configure("other", False)
    await h.sim.configure(USER, False)
    assert not h.saved and not h.sim.enabled and h.sim.status == "off"


@pytest.mark.parametrize("permission", ["Denied", "Restricted", "Never", "Not Determined"])
async def test_explicit_denial_prevents_lookup_and_motion(enabled, permission):
    h = enabled
    h.permission = permission
    await h.arrive()
    assert h.sim.status == "permission"
    assert (await h.service())["status"] == "unavailable"
    h.client.geo_locations.assert_not_awaited()
    h.send.assert_not_awaited()


@pytest.mark.parametrize(
    "problem", ["stale", "future", "restored", "wrong_source", "missing", "accuracy", "other_phone"]
)
async def test_untrusted_or_stale_position_never_leaves_home_assistant(enabled, problem):
    h = enabled
    h.report(300)
    state = h.states[GPS]
    if problem == "stale":
        state.last_reported -= timedelta(seconds=91)
    elif problem == "future":
        state.last_reported += timedelta(seconds=6)
    elif problem == "restored":
        state.attributes["restored"] = True
    elif problem == "wrong_source":
        state.attributes["source_type"] = "router"
    elif problem == "missing":
        del h.states[GPS]
    elif problem == "accuracy":
        state.attributes["gps_accuracy"] = 90
    else:
        h.entities[0].unique_id = "unrelated"
    await h.tick()
    assert h.sim.status == ("poor_accuracy" if problem == "accuracy" else "waiting_gps")
    assert (await h.service())["status"] == "unavailable"
    assert (await h.service())["status"] == "unavailable"
    h.client.geo_locations.assert_not_awaited()
    assert h.send.await_count <= 1
    if h.send.await_count:
        assert h.send.await_args.args[2] == {"message": "request_location_update"}


@pytest.mark.parametrize("problem", ["wrong_device", "unknown", "stale", "disabled", "low_confidence"])
async def test_invalid_motion_cannot_trigger_prompts(enabled, problem):
    h = enabled
    h.report(300, "Automotive", 0, 12)
    if problem == "wrong_device":
        h.entities[1].device_id = "other"
    elif problem == "unknown":
        h.states[ACTIVITY].state = "unknown"
    elif problem == "stale":
        h.states[ACTIVITY].last_reported -= timedelta(seconds=181)
    elif problem == "disabled":
        h.entities[1].disabled_by = "user"
    else:
        h.states[ACTIVITY].attributes["confidence"] = "Low"
    await h.tick()
    assert h.sim.status == "waiting_activity"
    await h.tick(315, "Walking", 10, 1)
    await h.tick(345, "Walking", 35, 1)
    h.send.assert_not_awaited()
    h.client.geo_locations.assert_not_awaited()


async def test_both_motion_prompts_use_feedback_only_and_are_one_use(enabled):
    h = enabled
    await h.arrive()
    h.client.geo_locations.assert_awaited_once_with(LAT, LON)
    assert h.sim.status == "arrival"
    assert "6.00" in h.payload()["message"]
    buttons = h.buttons()
    assert set(buttons) == {"yes", "no"}
    for owner, parent in [("other", None), (None, None), (USER, "script")]:
        await h.press(buttons["yes"], owner, parent)
    await h.press("CELLO_SIM_unknown_yes")
    assert h.sim.status == "arrival"
    await h.press(buttons["yes"])
    assert h.sim.status == "accepted_arrival"
    await h.press(buttons["no"])
    assert h.sim.status == "accepted_arrival"
    await h.tick(80, "Automotive", 20, 10)
    await h.tick(100, "Automotive", 240, 11)
    assert h.sim.status == "departure" and h.send.await_count == 2
    assert h.buttons() != buttons
    await h.press(buttons["no"])
    assert h.sim.status == "departure"
    await h.press(h.buttons()["yes"])
    assert h.sim.status == "accepted_departure" and not h.c.data


@pytest.mark.parametrize("decision", ["no", "expired", "timer", "session", "disable", "revoked"])
async def test_no_virtual_departure_after_rejection_or_stale_arrival(enabled, decision):
    h = enabled
    await h.arrive()
    buttons = h.buttons()
    if decision == "no":
        await h.press(buttons["no"])
        assert h.sim.status == "dismissed"
    elif decision in ("expired", "timer"):
        h.seconds += simulation.TTL
        if decision == "timer":
            await h.tick()
        await h.press(buttons["yes"])
        assert h.sim.status == "expired"
    elif decision == "session":
        h.c.data = [PARKED]
        await h.press(buttons["yes"])
        assert h.sim.status == "expired"
    elif decision == "disable":
        await h.sim.configure(USER, False)
    else:
        h.owner.is_active = False
    await h.press(buttons["yes"])
    await h.tick(400, "Automotive", 20, 10)
    await h.tick(420, "Automotive", 250, 10)
    h.send.assert_awaited_once()


async def test_active_driving_feedback_does_not_stop_real_session(enabled):
    h = enabled
    h.c.data = [PARKED]
    await h.tick(1, "Stationary")
    await h.tick(35, "Stationary")
    await h.tick(50, "Automotive", 30, 10)
    await h.tick(80, "Automotive", 350, 12)
    assert h.sim.status == "departure"
    await h.press(h.buttons()["yes"])
    assert h.c.data == [PARKED]
    await h.tick(100, "Automotive", 550, 10)
    h.send.assert_awaited_once()
    h.client.geo_locations.assert_not_awaited()


@pytest.mark.parametrize(
    "zones,status,match,candidate",
    [
        ((5,), "matched", True, True),
        ((6,), "matched", False, False),
        ((5, 6), "ambiguous", None, True),
        ((5, 99), "unknown", None, True),
        ((), "unknown", None, False),
    ],
)
async def test_ambiguous_geography_never_resolved_by_active_parking(enabled, zones, status, match, candidate):
    h = enabled
    h.c.data = [PARKED]
    h.report(5)
    h.client.geo_locations.return_value = catalog(*zones)
    out = await h.service()
    h.client.active.assert_awaited_once()
    h.client.app_active.assert_awaited_once()
    assert out["registered"] == {"city": "עיר לדוגמה", "zone": "05 · מרכז"}
    assert out["status"] == status and out["active_match"] is match and out["active_candidate"] is candidate
    if status != "matched":
        assert out["match"] is None
        h.client.tariffs.assert_not_awaited()
    h.send.assert_not_awaited()


@pytest.mark.parametrize("kind", ["arrival", "departure"])
async def test_demo_actions_do_not_arm_a_simulated_position(enabled, kind):
    h = enabled
    for owner, parent in [("other", None), (USER, "automation"), (None, None)]:
        with pytest.raises(ServiceValidationError):
            await h.service("test_detection", owner, parent, kind=kind)
    assert await h.service("test_detection", kind=kind) == {"sent": True}
    assert h.sim.status == "demo_" + kind
    await h.press(h.buttons()["yes"])
    assert h.sim.status == "accepted_" + kind
    await h.tick(30, "Automotive", 20, 11)
    await h.tick(55, "Automotive", 230, 12)
    h.send.assert_awaited_once()
    h.client.geo_locations.assert_not_awaited()


async def test_ambiguous_arrival_cannot_be_replaced_by_demo(enabled):
    h = enabled
    h.client.geo_locations.return_value = catalog(5, 6)
    await h.arrive()
    assert "כמה אזורים" in h.payload()["message"]
    with pytest.raises(ServiceValidationError):
        await h.service("test_detection", kind="departure")
    h.send.assert_awaited_once()
    h.client.tariffs.assert_not_awaited()


async def test_lost_provider_and_notification_failures_stay_in_simulation(enabled):
    h = enabled
    h.client.geo_locations.side_effect = CelloError("offline")
    await h.arrive()
    assert "לא הצלחנו" in h.payload()["message"]
    await h.press(h.buttons()["no"])
    h.send.side_effect = HomeAssistantError("phone unavailable")
    with pytest.raises(ServiceValidationError):
        await h.service("test_detection", kind="arrival")
    assert h.sim.status == "error" and h.sim._pending is None


async def test_paired_phone_disappearing_revokes_pending_feedback(enabled):
    h = enabled
    await h.arrive()
    old = h.buttons()["yes"]
    h.phone.disabled_by = "user"
    await h.tick(40)
    assert h.sim.status == "phone_missing" and not h.sim.attributes
    h.phone.disabled_by = None
    await h.press(old)
    await h.tick(45, "Automotive", 10, 10)
    await h.tick(65, "Automotive", 290, 10)
    h.send.assert_awaited_once()


async def test_repeated_callbacks_cannot_convert_a_stale_fix_into_an_arrival(enabled):
    h = enabled
    await h.tick(1, "Automotive", 0, 12)
    await h.tick(21, "Walking", 15, 1)
    assert h.sim._follow is not None
    h.seconds = 46
    await h.sim._ping(h.now)
    await h.tick()
    h.seconds = 75
    await h.tick()
    await h.sim._ping(h.now)
    h.send.assert_awaited_once()
    assert h.send.await_args.args[2]["message"] == "request_location_update"
    h.client.geo_locations.assert_not_awaited()
    assert not h.sim._pending


async def test_parked_vehicle_binding_independent_of_dashboard_selection(enabled):
    h = enabled
    h.c.vehicle = "00000002"
    h.c.vehicles.append(h.c.vehicle)
    h.c.data = [PARKED]
    await h.arrive()
    assert not h.sim._pending
    h.client.geo_locations.assert_not_awaited()
    h.send.assert_not_awaited()


async def test_disabled_vehicle_or_unavailable_data_blocks_detection(enabled):
    h = enabled
    h.c.last_update_success = False
    await h.arrive()
    assert h.sim.status == "error"
    h.c.last_update_success = True
    h.c.vehicles = []
    await h.arrive()
    assert h.sim.status == "error"
    h.client.geo_locations.assert_not_awaited()
    h.send.assert_not_awaited()


async def test_location_service_errors_never_echo_provider_data(enabled):
    h = enabled
    h.report(1)
    h.client.geo_locations.side_effect = CelloError(f"{LAT} {LON}")
    with pytest.raises(ServiceValidationError) as err:
        await h.service()
    check_private(str(err.value))
    h.send.assert_not_awaited()


@pytest.mark.parametrize("view", ["active", "app_active"])
@pytest.mark.parametrize(
    "value",
    [[], [replace(PARKED, id=55)], [replace(PARKED, zone_id=6)], [PARKED, PARKED], CelloError("offline")],
)
async def test_no_registered_match_if_one_view_is_stale_or_unavailable(enabled, view, value):
    h = enabled
    h.c.data = [PARKED]
    h.report(10)
    getattr(h.client, view).side_effect = value if isinstance(value, Exception) else lambda: value
    out = await h.service()
    assert out["status"] == "matched" and out["registered"] is None
    assert out["active_match"] is None and not out["active_candidate"]


async def test_no_permission_can_only_show_verified_permit_not_location(enabled):
    h = enabled
    h.permission = "Denied"
    h.report(10)
    h.c.data = [PARKED]
    out = await h.service()
    assert out["status"] == "unavailable" and not out["candidates"]
    assert out["registered"] == {"city": "עיר לדוגמה", "zone": "05 · מרכז"}
    h.client.geo_locations.assert_not_awaited()
    h.send.assert_not_awaited()


@pytest.mark.parametrize("check", ["reply", "tick", "lookup"])
async def test_permission_revocation_discards_pending_motion_feedback(enabled, check):
    h = enabled
    if check == "lookup":

        async def revoke(*args):
            h.states[PERMISSION].state = "Denied"
            return catalog(5)

        h.client.geo_locations.side_effect = revoke
    await h.arrive()
    if check == "lookup":
        h.send.assert_not_awaited()
    else:
        saved = h.buttons()["yes"]
        h.states[PERMISSION].state = "Never"
        if check == "tick":
            await h.tick()
        await h.press(saved)
    assert h.sim.status == "permission" and not h.sim._pending


async def test_device_id_is_checked_when_present(enabled):
    h = enabled
    await h.arrive()
    for uid in ("other", "mock"):
        await h.sim.mobile(
            SimpleNamespace(
                context=SimpleNamespace(user_id=USER, parent_id=None),
                data={"action": h.buttons()["yes"], "device_id": uid},
            )
        )
        assert h.sim.status == ("arrival" if uid == "other" else "accepted_arrival")


async def test_stationary_after_automotive_requests_new_anchor_fix(enabled):
    h = enabled
    h.c.data = [PARKED]
    await h.tick(1, "Automotive", 0, 8)
    await h.tick(30, "Stationary", 100)
    assert simulation.async_call_later.call_args.args[1:] == (36, h.sim._ping)


async def check_options(h, at=1, **fix):
    h.report(at, **fix)
    h.client.geo_locations.return_value = catalog(5, 6)
    return await h.service()


async def remember(h, result, zone=6, **kwargs):
    return await h.service(
        "remember_zone", location_token=result["location_token"], city_id=7, zone_id=zone, **kwargs
    )


async def test_explicit_choice_survives_restart_but_never_resolves_or_mutates_a_permit(enabled):
    h = enabled
    h.c.data = [PARKED]
    first = await check_options(h)
    assert "suggestion" not in first and "zone_memory" not in h.saved
    assert first["registered"]["zone"].startswith("05")
    assert await remember(h, first) == {"saved": True}
    assert first["location_token"] not in repr(h.saved)
    assert "צפון" not in repr(h.saved)
    h.seconds = 120
    await h.boot()
    second = await check_options(h, 121, metres=8)
    assert second["suggestion"] == first["candidates"][1]
    assert second["status"] == "ambiguous" and second["match"] is None
    assert second["active_match"] is None and second["active_candidate"] is True
    assert h.c.data == [PARKED]
    h.c.data = []
    h.client.active.reset_mock()
    h.client.app_active.reset_mock()
    third = await h.service(passive=True, vehicle=VEHICLE)
    assert third["suggestion"] == second["suggestion"]
    h.client.active.assert_not_awaited()
    h.client.app_active.assert_not_awaited()
    h.client.tariffs.assert_not_awaited()
    h.send.assert_not_awaited()
    await h.sim.configure(USER, False)
    assert not h.saved


async def test_zone_choice_replacement_and_conflicting_nearby_choices(enabled):
    h = enabled
    first = await check_options(h)
    await remember(h, first)
    await remember(h, first, 5)
    assert len(h.saved["zone_memory"]["places"]) == 1
    assert (await check_options(h, 4, metres=4))["suggestion"]["zone_id"] == 5
    other = await check_options(h, 6, metres=30)
    assert "suggestion" not in other
    await remember(h, other, 6)
    assert len(h.saved["zone_memory"]["places"]) == 2
    assert "suggestion" not in await check_options(h, 9, metres=15)
    assert (await check_options(h, 12, metres=30))["suggestion"]["zone_id"] == 6


@pytest.mark.parametrize("problem", ["distance", "weak", "denied", "partial", "disappeared", "renamed"])
async def test_zone_suggestions_require_nearby_fresh_fix_and_current_candidates(enabled, problem):
    h = enabled
    await remember(h, await check_options(h))
    h.report(8, metres=75 if problem == "distance" else 0, gps_accuracy=25 if problem == "weak" else 8)
    if problem == "partial":
        h.client.geo_locations.return_value = catalog(5, 6, 99)
    elif problem == "disappeared":
        h.client.geo_locations.return_value = catalog(5)
    elif problem == "renamed":
        h.c.locations[7][1][6] = "אזור חלופי"
    elif problem == "denied":
        h.states[PERMISSION].state = "Denied"
    result = await h.service()
    assert "suggestion" not in result
    if problem in ("weak", "partial", "denied"):
        assert "location_token" not in result


@pytest.mark.parametrize(
    "problem", ["owner", "automation", "token", "zone", "moved", "old", "expired", "permission", "new", "car"]
)
async def test_stale_or_unrelated_choices_cannot_write_preferences(enabled, problem):
    h = enabled
    first = await check_options(h)
    if problem == "token":
        first["location_token"] = "0" * 32
    elif problem == "moved":
        h.report(30, metres=40)
    elif problem == "old":
        h.seconds = 95
    elif problem == "expired":
        h.report(95)
    elif problem == "permission":
        h.states[PERMISSION].state = "Denied"
    elif problem == "new":
        await h.service()
    elif problem == "car":
        h.c.vehicles = []
    with pytest.raises(ServiceValidationError):
        await remember(
            h,
            first,
            999 if problem == "zone" else 6,
            owner="other" if problem == "owner" else USER,
            parent="automation" if problem == "automation" else None,
        )
    assert "zone_memory" not in h.saved


async def test_passive_check_does_not_wake_phone_or_use_other_vehicle(enabled):
    h = enabled
    h.report(1)
    assert (await h.service(passive=True, vehicle="another"))["status"] == "unavailable"
    h.seconds = 500
    assert (await h.service(passive=True, vehicle=VEHICLE))["status"] == "unavailable"
    h.client.geo_locations.assert_not_awaited()
    h.send.assert_not_awaited()


async def test_arrival_notification_suggests_saved_zone_without_learning_or_charging(enabled):
    h = enabled
    await remember(h, await check_options(h, 0))
    stored = deepcopy(h.saved)
    await h.arrive()
    text = h.payload()["message"]
    assert "בפעם הקודמת" in text and "06 · צפון" in text and "השלט" in text
    await h.press(h.buttons()["yes"])
    assert h.saved == stored


async def test_storage_failure_does_not_publish_a_choice(enabled):
    h = enabled
    first = await check_options(h)
    h.store.async_save.side_effect = HomeAssistantError("store failed")
    with pytest.raises(HomeAssistantError):
        await remember(h, first)
    assert "suggestion" not in await h.service()


async def test_moving_away_cancels_live_check_even_if_user_returns_soon(enabled):
    h = enabled
    first = await check_options(h)
    await h.tick(10, metres=80)
    h.report(20)
    with pytest.raises(ServiceValidationError):
        await remember(h, first)
    assert "zone_memory" not in h.saved


async def test_location_memory_is_bounded_and_evicts_oldest_choice(enabled):
    h = enabled
    for step in range(51):
        await remember(h, await check_options(h, step, metres=step * 50))
    assert len(h.saved["zone_memory"]["places"]) == 50
    assert "suggestion" not in await check_options(h, 60)
    assert (await check_options(h, 61, metres=50))["suggestion"]["zone_id"] == 6
