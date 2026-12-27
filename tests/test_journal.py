"""Never talk to a real phone, Cello, filesystem or HA user directory in these tests."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.cello import automatic, coordinator, journal
from custom_components.cello.api import AuthError, CelloClient, CelloError, ConfirmationNeeded, Parking
from custom_components.cello.journal import EVENTS, LIMIT, STALE, Journal

NOW = datetime(2031, 1, 7, 12, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
OWNER = "synthetic-owner"
PHONE = "test-mobile-id"
VEHICLE = "test-vehicle-only"
PARKED = Parking(123, VEHICLE, 3, 1, "test-sensitive-location", NOW, NOW + 80 * MINUTE, NOW, 12, 99)
BINDING = {"owner": OWNER, "phone": PHONE, "vehicle": VEHICLE}


def context(user_id=OWNER, parent_id=None):
    return SimpleNamespace(context=SimpleNamespace(user_id=user_id, parent_id=parent_id))


class Fixture:
    def __init__(self, patch):
        self.clock = NOW
        self.saved = {}
        self.tasks = []
        self.store = Mock(
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
            async_save=AsyncMock(side_effect=self.save),
        )
        self.open_store = Mock(return_value=self.store)
        patch.setattr(journal, "Store", self.open_store)
        patch.setattr(journal, "_now", lambda: self.clock)
        patch.setattr(coordinator, "async_call_later", Mock())
        patch.setattr(coordinator, "persistent_notification", Mock())
        patch.setattr(automatic, "_now", lambda: self.clock)
        patch.setattr(automatic, "persistent_notification", Mock())
        self.phone = SimpleNamespace(
            state=ConfigEntryState.LOADED,
            entry_id=PHONE,
            disabled_by=None,
            data={"user_id": OWNER, "device_name": "Test Phone", "os_name": "iOS", "model": "iPhone"},
        )
        self.hass = Mock()
        self.user = SimpleNamespace(is_active=True, is_admin=True)
        self.hass.auth.async_get_user = AsyncMock(side_effect=lambda who: self.user if who == OWNER else None)
        self.hass.config_entries.async_entries.return_value = [self.phone]
        self.hass.services.has_service.side_effect = lambda d, s: (
            (d, s) == ("notify", "mobile_app_test_phone")
        )
        self.send = self.hass.services.async_call = AsyncMock()
        self.entry = Mock(entry_id="test-entry", options={})
        self.entry.async_create_background_task.side_effect = self.create_task
        self.client = Mock(spec=CelloClient)
        self.client.active.return_value = [PARKED]
        self.client.vehicles.return_value = [VEHICLE]
        self.client.locations.return_value = {3: ("town", {1: "street"})}
        self.client.tariffs.return_value = []
        self.c = coordinator.CelloCoordinator(self.hass, self.entry, self.client)
        self.c.auto.state = dict(BINDING, status="monitoring")
        self.c.stats.update = AsyncMock()

    def create_task(self, hass, coro, name):
        self.tasks.append(asyncio.create_task(coro))

    async def drain(self):
        await asyncio.gather(*self.tasks)
        self.tasks = []

    def save(self, snapshot):
        self.saved = deepcopy(snapshot)

    async def boot(self):
        self.j = self.c.journal = Journal(self.c)
        await self.j.load()

    @property
    def codes(self):
        return [code for at, code in self.j._rows]

    async def poll(self):
        self.c.data = await self.c._async_update_data()

    async def read(self):
        return await self.j.read(context())


@pytest.fixture
async def sim(monkeypatch):
    sim = Fixture(monkeypatch)
    await sim.boot()
    yield sim
    await sim.drain()
    await sim.j.close()


async def test_admin_only_sanitized_bounded_ledger_restore_and_stable_shape(sim):
    sim.open_store.assert_called_once_with(sim.hass, 1, "cello.journal.test-entry", private=True)
    assert await sim.read() == {
        "status": "unknown",
        "last_ok": None,
        "since": None,
        "alerts": True,
        "entries": [],
    }
    for call in (context(None), context("other"), context(OWNER, "script")):
        with pytest.raises(ServiceValidationError):
            await sim.j.read(call)
    sim.user.is_admin = False
    with pytest.raises(ServiceValidationError):
        await sim.read()
    sim.user.is_admin = True
    await sim.poll()
    for _ in range(LIMIT + 5):
        sim.j.record("plan_changed")
    sim.j.record("input with arbitrary private text")
    sim.j.record("limits_changed")
    await sim.drain()
    assert len(sim.saved["events"]) == LIMIT
    assert len(sim.saved["routes"]) == 1
    assert sim.saved["events"][0][1] == "limits_changed"
    sim.saved["events"][:0] = [
        ["bogus", "offline"],
        [NOW.isoformat(), "input with arbitrary private text"],
        [NOW.isoformat(), []],
        [NOW.isoformat()],
    ]
    sim.saved["routes"]["external-id"] = NOW.isoformat()
    sim.saved["sent"] = []
    sim.saved["unexpected"] = "input with arbitrary private text"
    await sim.boot()
    result = await sim.read()
    assert result["entries"][0] == {
        "at": NOW.isoformat(),
        "label": EVENTS["limits_changed"][1],
        "status": "info",
    }
    assert result["status"] == "online" and result["last_ok"] == NOW.isoformat()
    await sim.j.close()
    for item in (VEHICLE, OWNER, PHONE, PARKED.zone, "input with", "external-id"):
        assert item not in repr((sim.saved, result))


@pytest.mark.parametrize(
    ("exception", "mapped"),
    [
        (CelloError, UpdateFailed),
        (AuthError, ConfigEntryAuthFailed),
        (TimeoutError, UpdateFailed),
        (OSError, UpdateFailed),
    ],
)
async def test_failed_polls_and_recovery_once_across_reload(sim, exception, mapped):
    await sim.poll()
    first = sim.clock = NOW + MINUTE
    sim.client.active.side_effect = exception("untrusted error detail")
    for _ in range(3):
        with pytest.raises(mapped):
            await sim.poll()
        sim.clock += MINUTE
    status = await sim.read()
    assert status["status"] == "offline"
    assert status["since"] == first.isoformat() and status["last_ok"] == NOW.isoformat()
    assert sim.codes == ["offline"]
    sim.send.assert_awaited_once()
    await sim.j.close()
    await sim.boot()
    with pytest.raises(mapped):
        await sim.poll()
    sim.send.assert_awaited_once()
    sim.client.active.side_effect = None
    sim.client.active.return_value = []
    await sim.poll()
    await sim.poll()
    assert sim.codes == ["online", "offline"]
    assert sim.send.await_count == 2
    assert not sim.saved["sent"] and not sim.saved["routes"]
    assert (await sim.read())["status"] == "online"
    for args in sim.send.await_args_list:
        assert args.args[:2] == ("notify", "mobile_app_test_phone") and args.kwargs["blocking"]
        assert set(args.args[2]["data"]) == {"url", "clickAction", "tag"}
        assert args.args[2]["data"]["clickAction"] == args.args[2]["data"]["url"] == automatic.DASHBOARD
    combined = repr((status, sim.send.await_args_list, sim.saved))
    for item in (VEHICLE, OWNER, PHONE, PARKED.zone, "untrusted error detail"):
        assert item not in combined
    sim.client.change.assert_not_awaited()


async def test_silent_stalled_poll_uses_timer_and_deduplicates_racing_failures(sim, monkeypatch):
    timer = Mock()
    monkeypatch.setattr(journal, "async_track_time_interval", timer)
    sim.j.setup()
    timer.assert_called_once_with(sim.hass, sim.j.watchdog, timedelta(seconds=30))
    sim.entry.async_on_unload.assert_called_with(timer.return_value)
    await sim.poll()
    sim.clock = NOW + STALE - timedelta(seconds=1)
    await sim.j.watchdog(None)
    sim.send.assert_not_awaited()
    sim.clock += timedelta(seconds=1)
    await asyncio.gather(sim.j.watchdog(None), sim.j.failed(), sim.j.watchdog(None))
    sim.send.assert_awaited_once()
    assert sim.codes == ["offline"]
    await sim.poll()
    assert sim.send.await_count == 2
    await sim.j.watchdog(None)
    assert (await sim.read())["status"] == "online"
    sim.clock += STALE
    await sim.j.watchdog(None)
    assert sim.send.await_count == 3


async def test_silent_outage_at_ha_start_uses_previous_active_session_only(sim):
    await sim.poll()
    await sim.j.close()
    sim.c.data = None
    await sim.boot()
    sim.clock += MINUTE
    sim.phone.state = ConfigEntryState.SETUP_IN_PROGRESS
    await sim.j.failed()
    sim.send.assert_not_awaited()
    sim.phone.state = ConfigEntryState.LOADED
    await sim.j.failed()
    sim.send.assert_awaited_once()
    await sim.poll()
    assert sim.send.await_count == 2


@pytest.mark.parametrize("mode", ["idle", "other_vehicle", "expired", "server_expired", "unpaired"])
async def test_never_push_for_inactive_or_unrelated_parking(sim, mode):
    if mode == "idle":
        sim.client.active.return_value = []
    if mode == "other_vehicle":
        sim.client.active.return_value = [replace(PARKED, vehicle="different")]
    if mode == "server_expired":
        sim.client.active.return_value = [replace(PARKED, server_time=PARKED.end)]
    if mode == "unpaired":
        sim.c.auto.state = {}
    await sim.poll()
    sim.clock = PARKED.end if mode == "expired" else NOW + MINUTE
    await sim.j.failed()
    await sim.j.failed()
    await sim.poll()
    sim.send.assert_not_awaited()


@pytest.mark.parametrize(
    "mode", ["removed", "disabled", "moved", "revoked", "inactive", "collision", "renamed"]
)
async def test_disabled_changed_or_ambiguous_binding_cannot_receive_alert_or_recovery(sim, mode):
    await sim.poll()
    if mode == "removed":
        sim.c.auto.state = {}
    elif mode == "disabled":
        sim.phone.disabled_by = "user"
    elif mode == "moved":
        sim.phone.data["user_id"] = "wrong-owner"
    elif mode == "revoked":
        sim.user.is_admin = False
    elif mode == "inactive":
        sim.user.is_active = False
    elif mode == "collision":
        other = deepcopy(sim.phone)
        other.entry_id = "different-app"
        other.data.update(user_id="wrong-owner", device_name="Test_Phone")
        sim.hass.config_entries.async_entries.return_value.append(other)
    elif mode == "renamed":
        sim.phone.data["device_name"] = "No service for this name"
    await sim.j.failed()
    await sim.poll()
    sim.send.assert_not_awaited()


async def test_matching_profiles_send_once_and_new_owner_never_gets_old_recovery(sim):
    sim.c.simulation.profile = BINDING.copy()
    await sim.poll()
    await sim.j.failed()
    sim.send.assert_awaited_once()
    sim.c.simulation.profile = {}
    sim.c.auto.state.update(phone="new-app")
    sim.phone.entry_id = "new-app"
    await sim.j.close()
    await sim.boot()
    await sim.j.failed()
    await sim.poll()
    sim.send.assert_awaited_once()


async def test_changed_person_blocks_android_alert_even_with_old_renewal_profile(sim, monkeypatch):
    sim.phone.data.update(os_name="Android", model="Synthetic", device_id="registered-device")
    sim.c.fleet.bindings[VEHICLE] = {"owner": OWNER, "phone": PHONE, "person": "person.driver"}
    matches = Mock(return_value=True)
    monkeypatch.setattr(journal, "person_matches", matches)
    await sim.poll()
    assert (await sim.read())["alerts"] is True
    matches.return_value = False
    await sim.j.failed()
    await sim.poll()
    sim.send.assert_not_awaited()
    assert (await sim.read())["alerts"] is False
    matches.return_value = True
    await sim.j.failed()
    sim.send.assert_awaited_once()


async def test_simulation_alone_is_an_owner_pair_for_its_car(sim):
    sim.c.simulation.profile = BINDING.copy()
    sim.c.auto.state = {}
    await sim.poll()
    await sim.j.failed()
    sim.send.assert_awaited_once()


async def test_failed_delivery_does_not_repeat_or_send_unsolicited_recovery(sim):
    sim.send.side_effect = HomeAssistantError("not for storage")
    await sim.poll()
    await sim.j.failed()
    await sim.j.failed()
    await sim.j.close()
    await sim.boot()
    await sim.j.failed()
    await sim.poll()
    sim.send.assert_awaited_once()
    assert sim.codes == ["online", "alert_failed", "offline"]
    assert "not for storage" not in repr(sim.saved)


async def test_unmodified_polls_and_storage_failures_are_isolated(sim, caplog):
    await sim.poll()
    sim.clock += MINUTE
    await sim.poll()
    sim.store.async_save.assert_awaited_once()
    assert (await sim.read())["last_ok"] == sim.clock.isoformat()
    sim.store.async_save.side_effect = OSError("not for logs")
    sim.j.record("cap_blocked")
    await sim.drain()
    await sim.poll()
    assert "not for logs" not in caplog.text
    sim.store.async_save.side_effect = sim.save
    await sim.poll()
    assert sim.saved["events"][0][1] == "cap_blocked"


async def test_manual_approval_and_double_verification_end_to_end(sim):
    await sim.poll()
    sim.c.request_stop({"confirm": True}, OWNER)
    sim.c.cancel_stop(OWNER)
    sim.c.request_stop({"confirm": True}, OWNER)
    sim.c._expire_stop(sim.clock)
    sim.c.request_stop({"confirm": True}, OWNER)
    sim.client.active.side_effect = [[PARKED], []]
    sim.client.app_active.return_value = []
    await sim.c.confirm_stop(OWNER)
    assert sim.codes == [
        "stop_parking_verified",
        "stop_parking_checking",
        "stop_approved",
        "stop_requested",
        "stop_expired",
        "stop_requested",
        "stop_cancelled",
        "stop_requested",
    ]
    await sim.j.failed()
    sim.send.assert_not_awaited()
    sim.client.change.assert_awaited_once()


async def test_offer_details_and_error_text_are_excluded(sim):
    await sim.poll()
    sim.client.app_active.return_value = [PARKED]
    sim.client.change.side_effect = ConfirmationNeeded("private terms", "private code")
    with pytest.raises(ServiceValidationError):
        await sim.c.change("extend_parking", {"confirm": True}, user_id=OWNER)
    sim.c.cancel_offer(OWNER)
    assert sim.codes == ["offer_cancelled", "extend_parking_confirmation_required", "extend_parking_checking"]
    sim.client.change.side_effect = CelloError("private failure")
    with pytest.raises(HomeAssistantError):
        await sim.c.change("extend_parking", {"confirm": True}, user_id=OWNER)
    assert sim.codes[0] == "extend_parking_unverified"
    await sim.drain()
    assert "private" not in repr((await sim.read(), sim.saved))


async def test_auto_controls_and_human_decision_have_safe_labels(sim):
    await sim.poll()
    auto = sim.c.auto
    auto._store = AsyncMock()
    auto._store.async_load.side_effect = lambda: deepcopy(auto._store.async_save.await_args.args[0])
    await auto.disable(OWNER)
    await auto.enable(OWNER)
    auto.state.update(
        status="asking",
        key=automatic._key(PARKED),
        restart_max=180,
        nonce="private-reference",
        extends_at=(NOW + MINUTE).isoformat(),
        ends=PARKED.end.isoformat(),
    )
    with pytest.raises(ServiceValidationError):
        await auto.respond("yes", OWNER)
    await auto.respond("restart", OWNER, "private-reference")
    await auto.respond("skip", OWNER)
    assert sim.codes == ["auto_skipped", "auto_approved", "auto_enabled", "auto_disabled"]
    await sim.drain()
    assert "private-reference" not in repr((sim.saved, await sim.read()))
    sim.client.change.assert_not_awaited()


async def test_plan_approved_updated_cancelled_no_user_data(sim):
    await sim.poll()
    scheduler = sim.c.planner
    scheduler._store = AsyncMock()
    scheduler._store.async_load.side_effect = lambda: deepcopy(scheduler._store.async_save.await_args.args[0])
    scheduler._arm = Mock()
    scheduler._check = Mock()
    scheduler._started = True
    plan = {**BINDING, "weekdays": [], "next_at": PARKED.end.isoformat(), "rates": []}

    async def submit():
        scheduler._previews[OWNER] = ("private-preview", float("inf"), plan.copy())
        result = await scheduler.save(OWNER, {"confirm": True, "preview_id": "private-preview"})
        return result["plans"][0]

    saved = await submit()
    plan.update(saved)
    saved = await submit()
    await scheduler.cancel(OWNER, {**saved, "confirm": True})
    assert sim.codes == ["plan_cancelled", "plan_changed", "plan_created"]
    await sim.drain()
    for private in [VEHICLE, OWNER, PHONE, saved["revision"], saved["plan_id"], "private-preview"]:
        assert private not in repr((sim.saved, await sim.read()))
    sim.client.change.assert_not_awaited()


@pytest.mark.parametrize("delay_minutes", [2, 6])
async def test_recovery_waits_briefly_for_mobile_app_at_boot_without_replay(sim, delay_minutes):
    await sim.poll()
    await sim.j.failed()
    sim.send.assert_awaited_once()
    await sim.j.close()
    await sim.boot()
    sim.phone.state = ConfigEntryState.SETUP_IN_PROGRESS
    await sim.poll()
    assert (await sim.read())["status"] == "online"
    sim.send.assert_awaited_once()
    await sim.j.close()
    await sim.boot()
    sim.phone.state = ConfigEntryState.LOADED
    sim.clock += MINUTE * delay_minutes
    await sim.poll()
    await sim.j.close()
    await sim.boot()
    await sim.poll()
    assert sim.send.await_count == (2 if delay_minutes < 5 else 1)
    assert not sim.saved["recover_until"] and not sim.saved["sent"]


async def test_no_watchdog_push_after_close(sim):
    await sim.poll()
    await sim.j.close()
    sim.clock += STALE
    await sim.j.watchdog(None)
    await sim.j.failed()
    sim.send.assert_not_awaited()


async def test_notification_integration_exception_cannot_turn_poll_into_failure(sim):
    await sim.poll()
    await sim.j.failed()
    sim.send.side_effect = RuntimeError("Third-party error, do not log")
    await sim.poll()
    assert sim.codes == ["alert_failed", "online", "offline"]
    assert (await sim.read())["status"] == "online"
    await sim.poll()
    assert sim.send.await_count == 2


async def test_owner_with_two_monitored_active_cars_receives_one_alert_and_recovery(sim):
    sim.c.simulation.profile = {**BINDING, "vehicle": "other-car"}
    sim.client.active.return_value = [
        PARKED,
        replace(PARKED, vehicle="other-car", end=PARKED.end + MINUTE),
    ]
    await sim.poll()
    assert len(sim.saved["routes"]) == 1
    assert "other-car" not in repr(sim.saved)
    await sim.j.failed()
    sim.send.assert_awaited_once()
    await sim.poll()
    assert sim.send.await_count == 2


async def test_pairing_just_after_poll_works_even_if_next_poll_fails(sim):
    sim.c.auto.state = {}
    await sim.poll()
    sim.c.auto.state = dict(BINDING, status="monitoring")
    await sim.j.failed()
    sim.send.assert_awaited_once()
