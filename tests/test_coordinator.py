"""Exercise parking writes and expiry handling with synthetic data and no network."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.cello import automatic, coordinator
from custom_components.cello.api import (
    ISRAEL,
    AuthError,
    CelloClient,
    CelloError,
    ConfirmationNeeded,
    Parking,
)

NOW = datetime(2026, 1, 8, 11, 30, tzinfo=ISRAEL)
CAR = "00000001"
OTHER = "00000002"
SESSION = Parking(987, CAR, 5, 12, "חוף", NOW - timedelta(hours=2), NOW + timedelta(hours=1), NOW, 14.0, 2)
STARTED = replace(SESSION, start=NOW)
EXTENDED = replace(SESSION, end=SESSION.end + timedelta(hours=1))
CONFIRM = {"confirm": True}
ACCEPT = {**CONFIRM, "accept_confirmation": True}
APPROVAL = coordinator.StopRequest(SESSION, "testuser", float("inf"), NOW)


@pytest.fixture
def parking(monkeypatch):
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator, "persistent_notification", Mock())
    monkeypatch.setattr(automatic, "persistent_notification", Mock())
    monkeypatch.setattr(coordinator, "async_call_later", Mock())
    client = Mock(spec=CelloClient)
    client.active.return_value = [SESSION]
    client.app_active.return_value = [SESSION]
    client.vehicles.return_value = [CAR, OTHER]
    client.locations.return_value = {5: ("עיר", {12: "חוף", 13: "מרכז"}), 8: ("עיר אחרת", {20: "פארק"})}
    client.tariffs.return_value = []
    entry = Mock(entry_id="test-account", options={"warning_minutes": 10})
    obj = coordinator.CelloCoordinator(Mock(), entry, client)
    obj.hass.config_entries.async_entries.return_value = []
    obj.hass.services.async_call = AsyncMock()
    obj.vehicles, obj.locations = client.vehicles.return_value, client.locations.return_value
    obj.vehicle, obj.city_id, obj.zone_id = CAR, 5, 12
    obj.data = [SESSION]
    return obj


@pytest.mark.parametrize("confirm", [False, None, 1, "true"])
async def test_only_explicit_confirmation_authorizes_writes(parking, confirm):
    with pytest.raises(ServiceValidationError):
        await parking.change("stop_parking", {"confirm": confirm}, approval=APPROVAL)
    parking.client.active.assert_not_awaited()
    parking.client.app_active.assert_not_awaited()
    parking.client.change.assert_not_awaited()


async def test_confirm_flag_alone_never_authorizes_stop(parking):
    with pytest.raises(ServiceValidationError):
        await parking.change("stop_parking", CONFIRM)
    parking.client.active.assert_not_awaited()
    parking.client.app_active.assert_not_awaited()
    parking.client.change.assert_not_awaited()


@pytest.mark.parametrize(
    ("shown", "remote", "action", "args"),
    [
        ([], [SESSION], "start_parking", {}),
        ([SESSION], [], "start_parking", {}),
        ([], [], "start_parking", {"vehicle": "not-registered"}),
        ([], [], "start_parking", {"zone_id": 13}),
        ([], [], "start_parking", {"city_id": 8, "zone_id": 12}),
        ([], [SESSION], "stop_parking", {}),
        ([SESSION], [], "stop_parking", {}),
        ([SESSION], [SESSION], "stop_parking", {"session_id": 988}),
        ([SESSION], [replace(SESSION, id=988)], "stop_parking", {}),
        ([SESSION], [EXTENDED], "extend_parking", {}),
        ([SESSION], [replace(SESSION, zone_id=13)], "extend_parking", {}),
        ([SESSION], [replace(SESSION, server_time=SESSION.end)], "extend_parking", {}),
        ([SESSION], [SESSION, replace(SESSION, id=988)], "extend_parking", {}),
    ],
)
async def test_never_write_on_stale_ambiguous_or_invalid_target(parking, shown, remote, action, args):
    parking.data = shown
    parking.client.active.return_value = remote
    approval = APPROVAL if action == "stop_parking" else None
    with pytest.raises(ServiceValidationError):
        await parking.change(action, {**CONFIRM, **args}, approval=approval)
    parking.client.change.assert_not_awaited()


async def test_extend_uses_actual_location_and_blocks_double_tap(parking):
    await parking.choose("city", 8)
    assert parking.zone_id == 20
    parking.client.active.side_effect = [[SESSION], [EXTENDED], [EXTENDED], [EXTENDED]]
    parking.client.app_active.return_value = [EXTENDED]
    result = await parking.change("extend_parking", CONFIRM)
    assert result["verified"] and result["app_verified"] and result["parking"] == EXTENDED.summary()
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", CONFIRM)
    parking.client.change.assert_awaited_once_with("extend_parking", CAR, 5, 12, SESSION, None)
    parking.client.app_active.assert_awaited_once()


@pytest.mark.parametrize(
    "replacement",
    [replace(EXTENDED, id=988), replace(EXTENDED, start=SESSION.start + timedelta(minutes=1))],
    ids=["different-session", "different-start"],
)
async def test_two_reads_of_a_replacement_do_not_verify_an_extension(parking, replacement):
    parking.client.active.side_effect = [[SESSION], [replacement]]
    parking.client.app_active.return_value = [replacement]
    with pytest.raises(HomeAssistantError):
        await parking.change("extend_parking", CONFIRM)
    assert parking.last_result["status"] == "unverified"
    assert parking.client.active.await_count == 2
    parking.client.app_active.assert_awaited_once()
    parking.client.change.assert_awaited_once()


async def test_in_flight_write_rejected_and_stop_verified(parking):
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        started.set()
        await release.wait()

    parking.client.active.side_effect = [[SESSION], []]
    parking.client.app_active.return_value = []
    parking.client.change.side_effect = delayed
    async with asyncio.timeout(2):
        first = asyncio.create_task(parking.change("stop_parking", CONFIRM, approval=APPROVAL))
        try:
            await started.wait()
            with pytest.raises(ServiceValidationError):
                await parking.change("stop_parking", CONFIRM, approval=APPROVAL)
        finally:
            release.set()
            result = await first
    assert result["verified"] and result["app_verified"]
    assert result["parking"] is None and parking.selected is None
    parking.client.app_active.assert_awaited_once()
    parking.client.change.assert_awaited_once_with("stop_parking", CAR, 5, 12, SESSION, None)


async def test_tap_during_poll_cannot_stop_a_replacement_session(parking):
    """An earlier tap refers to the session visible before the poll completes."""
    polling, release = asyncio.Event(), asyncio.Event()
    replacement = replace(SESSION, id=988)

    async def read_replacement():
        polling.set()
        await release.wait()
        return [replacement]

    async def poll():
        parking.async_set_updated_data(await parking._async_update_data())

    parking.client.active.side_effect = read_replacement
    async with asyncio.timeout(2):
        pending_poll = asyncio.create_task(poll())
        await polling.wait()
        assert parking.selected == SESSION
        tap = asyncio.create_task(parking.change("stop_parking", CONFIRM, approval=APPROVAL))
        await asyncio.sleep(0)
        release.set()
        await pending_poll
        with pytest.raises(ServiceValidationError):
            await tap
    assert parking.selected == replacement
    parking.client.change.assert_not_awaited()


async def test_server_confirmation_is_one_use_and_bound_to_action_vehicle_and_place(parking, monkeypatch):
    now = 1000
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    parking.data = []
    parking.client.active.return_value = []
    parking.client.app_active.return_value = []
    parking.client.change.side_effect = [ConfirmationNeeded("Review offer", "test-code"), None]
    with pytest.raises(ServiceValidationError, match="Review offer") as exc:
        await parking.change("start_parking", CONFIRM, user_id="owner")
    assert "test-code" not in str(exc.value)
    assert parking.last_result["status"] == "confirmation_required"
    assert parking.client.active.await_count == 2
    parking.client.app_active.assert_awaited_once()
    parking.enter_reference("owner", parking._pending.reference)
    for args in ({"vehicle": OTHER}, {"city_id": 5, "zone_id": 13}):
        with pytest.raises(ServiceValidationError):
            await parking.change("start_parking", {**ACCEPT, **args}, user_id="owner")
    parking.client.change.assert_awaited_once_with("start_parking", CAR, 5, 12, None, None)
    parking.client.active.side_effect = [[], [STARTED]]
    parking.client.app_active.return_value = [STARTED]
    result = await parking.change("start_parking", ACCEPT, user_id="owner")
    assert result["verified"] and result["app_verified"] and result["parking"] == STARTED.summary()
    assert parking.client.app_active.await_count == 2
    parking.client.change.assert_awaited_with("start_parking", CAR, 5, 12, None, "test-code")
    # The same code cannot be reused after the duplicate guard expires but before its own deadline.
    now += 61
    parking.data = []
    parking.client.active.side_effect = None
    with pytest.raises(ServiceValidationError):
        await parking.change("start_parking", ACCEPT, user_id="owner")
    assert parking.client.change.await_count == 2


async def _extension_offer(parking):
    parking.client.change.side_effect = [ConfirmationNeeded("Review offer", "remote-code"), None]
    with pytest.raises(ServiceValidationError, match="Review offer") as exc:
        await parking.change("extend_parking", CONFIRM, user_id="owner")
    assert "remote-code" not in str(exc.value)
    assert "remote-code" not in repr(parking.last_result)
    assert "Review offer" not in repr(parking.last_result)
    assert len(parking._pending.reference) == 6
    assert parking._pending.reference in str(exc.value)
    assert parking.offer_active and not parking.offer_ready
    assert parking.client.active.await_count == 2
    parking.client.app_active.assert_awaited_once()
    return parking._pending.reference


async def test_automation_cannot_obtain_an_offer_or_replay_its_code(parking):
    parking.client.change.side_effect = ConfirmationNeeded("Review offer", "remote-code")
    with pytest.raises(HomeAssistantError) as exc:
        await parking.change("extend_parking", CONFIRM, user_id=None)
    assert parking._pending is None
    assert "remote-code" not in str(exc.value)
    assert "Review offer" not in str(exc.value)
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", ACCEPT, user_id=None)
    parking.client.change.assert_awaited_once()


@pytest.mark.parametrize("other_user", [None, "another-user"])
async def test_offer_is_bound_to_originating_user_even_after_correct_input(parking, other_user):
    reference = await _extension_offer(parking)
    with pytest.raises(ServiceValidationError) as denied:
        parking.review_offer(other_user)
    assert all(value not in str(denied.value) for value in ("Review offer", reference, "remote-code"))
    with pytest.raises(ServiceValidationError):
        parking.enter_reference(other_user, reference)
    with pytest.raises(ServiceValidationError):
        parking.cancel_offer(other_user)
    parking.enter_reference("owner", reference)
    with pytest.raises(ServiceValidationError):
        await parking.confirm_offer(other_user)
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", ACCEPT, user_id=other_user)
    parking.client.change.assert_awaited_once()


async def test_exact_reference_required_before_manual_offer_approval(parking):
    reference = await _extension_offer(parking)
    with pytest.raises(ServiceValidationError, match="Review offer") as review:
        parking.review_offer("owner")
    assert reference in str(review.value) and "remote-code" not in str(review.value)
    assert not parking.offer_ready
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", ACCEPT, user_id="owner")
    incorrect = ("0" if reference[0] != "0" else "1") + reference[1:]
    with pytest.raises(ServiceValidationError):
        parking.enter_reference("owner", incorrect)
    assert not parking.offer_ready
    with pytest.raises(ServiceValidationError):
        await parking.confirm_offer("owner")
    parking.client.change.assert_awaited_once()
    parking.enter_reference("owner", reference)
    assert parking.offer_ready
    parking.client.active.side_effect = [[SESSION], [EXTENDED]]
    parking.client.app_active.return_value = [EXTENDED]
    result = await parking.confirm_offer("owner")
    assert result["verified"] and result["app_verified"]
    assert "remote-code" not in repr(result)
    assert "remote-code" not in repr(parking.hass.bus.async_fire.call_args_list)
    assert parking._pending is None
    parking.client.change.assert_awaited_with("extend_parking", CAR, 5, 12, SESSION, "remote-code")
    assert parking.client.change.await_count == 2


async def test_offer_timer_discards_private_prompt_and_reference_without_action(parking):
    reference = await _extension_offer(parking)
    parking.enter_reference("owner", reference)
    _, seconds, expire = coordinator.async_call_later.call_args.args
    assert seconds == 90
    expire(NOW)
    assert parking._pending is None and not parking.offer_ready
    assert parking.last_result.get("status") != "confirmation_required"
    with pytest.raises(ServiceValidationError):
        parking.review_offer("owner")
    with pytest.raises(ServiceValidationError):
        await parking.confirm_offer("owner")
    parking.client.change.assert_awaited_once()


async def test_cancel_local_offer_clears_entered_reference_without_a_second_write(parking):
    reference = await _extension_offer(parking)
    parking.enter_reference("owner", reference)
    parking.cancel_offer("owner")
    assert parking._pending is None
    coordinator.async_call_later.return_value.assert_called_once_with()
    with pytest.raises(ServiceValidationError):
        await parking.confirm_offer("owner")
    parking.client.change.assert_awaited_once()


async def test_decline_mismatched_or_expired_confirmation(parking, monkeypatch):
    now = 1000
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    reference = await _extension_offer(parking)
    parking.enter_reference("owner", reference)
    with pytest.raises(ServiceValidationError):
        await parking.change("stop_parking", ACCEPT, approval=APPROVAL, user_id="owner")
    now += 91
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", ACCEPT, user_id="owner")
    parking.client.change.assert_awaited_once()


@pytest.mark.parametrize("change", ["vehicle", "zone", "session"])
async def test_selection_or_session_change_invalidates_offer(parking, change):
    reference = await _extension_offer(parking)
    parking.enter_reference("owner", reference)
    if change == "session":
        parking.client.active.return_value = [replace(SESSION, id=988)]
        parking.data = await parking._async_update_data()
    else:
        await parking.choose(change, OTHER if change == "vehicle" else 13)
    assert parking._pending is None
    with pytest.raises(ServiceValidationError):
        await parking.confirm_offer("owner")
    parking.client.change.assert_awaited_once()


@pytest.mark.parametrize(
    ("after", "app_after"),
    [(EXTENDED, SESSION), (SESSION, EXTENDED), (EXTENDED, EXTENDED)],
    ids=["session-view-changed", "app-view-changed", "both-views-changed"],
)
async def test_confirmation_not_offered_if_parking_changed_during_request(parking, after, app_after):
    parking.client.change.side_effect = ConfirmationNeeded("Review offer", 42)
    parking.client.active.side_effect = [[SESSION], [after]]
    parking.client.app_active.return_value = [app_after]
    with pytest.raises(HomeAssistantError) as exc:
        await parking.change("extend_parking", CONFIRM, user_id="owner")
    assert not isinstance(exc.value, ServiceValidationError)
    assert parking.last_result["status"] == "unverified"
    assert parking._pending is None
    assert parking.client.active.await_count == 2
    parking.client.app_active.assert_awaited_once()
    parking.client.change.assert_awaited_once()


@pytest.mark.parametrize("after", [[SESSION], [], [replace(EXTENDED, zone_id=13)], CelloError("offline")])
async def test_unverified_write_cannot_retry_immediately(parking, after):
    parking.client.active.side_effect = [[SESSION], after]
    parking.client.app_active.side_effect = [after]
    with pytest.raises(HomeAssistantError):
        await parking.change("extend_parking", CONFIRM)
    if isinstance(after, CelloError):
        assert not parking.last_update_success
    with pytest.raises(ServiceValidationError):
        await parking.change("extend_parking", CONFIRM)
    parking.client.change.assert_awaited_once()
    assert parking.client.active.await_count == 2
    parking.client.app_active.assert_awaited_once()


@pytest.mark.parametrize(
    ("action", "after", "app_after"),
    [
        ("stop_parking", [], [SESSION]),
        ("extend_parking", [EXTENDED], [SESSION]),
    ],
)
async def test_independent_app_read_disagrees_with_reported_success(parking, action, after, app_after):
    """A seemingly successful primary read cannot mask stale app state."""
    parking.client.active.side_effect = [[SESSION], after]
    parking.client.app_active.return_value = app_after
    approval = APPROVAL if action == "stop_parking" else None
    with pytest.raises(HomeAssistantError):
        await parking.change(action, CONFIRM, approval=approval)
    assert not parking.last_update_success
    with pytest.raises(ServiceValidationError):
        await parking.change(action, CONFIRM, approval=approval)
    parking.client.change.assert_awaited_once()
    parking.client.app_active.assert_awaited_once()
    assert parking.client.active.await_count == 2


async def test_interrupted_post_verified_from_server_without_retry(parking):
    parking.client.change.side_effect = CelloError("request timed out")
    parking.client.active.side_effect = [[SESSION], [EXTENDED]]
    parking.client.app_active.return_value = [EXTENDED]
    result = await parking.change("extend_parking", CONFIRM)
    assert result["verified"] and result["app_verified"] and parking.selected == EXTENDED
    parking.client.app_active.assert_awaited_once()
    parking.client.change.assert_awaited_once()


async def test_expired_authorization_triggers_reauth_without_writes(parking):
    parking.client.active.side_effect = AuthError()
    with pytest.raises(HomeAssistantError):
        await parking.change("stop_parking", CONFIRM, approval=APPROVAL)
    parking.entry.async_start_reauth.assert_called_once_with(parking.hass)
    parking.client.change.assert_not_awaited()
    with pytest.raises(ConfigEntryAuthFailed):
        await parking._async_update_data()
    parking.client.active.side_effect = CelloError("offline")
    with pytest.raises(UpdateFailed):
        await parking._async_update_data()


async def test_warnings_cover_other_vehicles_even_without_tariffs_and_reset_on_extension(parking):
    other = replace(SESSION, id=988, vehicle=OTHER, end=NOW + timedelta(minutes=10))
    parking.client.active.return_value = [SESSION, other]
    parking.client.tariffs.side_effect = CelloError("no rates")
    parking.data = await parking._async_update_data()
    assert parking.selected == SESSION and parking.schedules is None
    parking.update_warnings([SESSION, other])
    notifications = coordinator.persistent_notification
    notifications.async_create.assert_called_once()
    assert OTHER in notifications.async_create.call_args.args[1]
    parking.hass.bus.async_fire.assert_called_once_with(
        "cello_expiring_soon", {"config_entry_id": "test-account", **other.summary()}
    )
    parking.update_warnings([SESSION, replace(other, end=NOW + timedelta(minutes=40))])
    notifications.async_dismiss.assert_called_once_with(parking.hass, "cello_test-account_988")
    parking.update_warnings(
        [replace(other, end=NOW + timedelta(minutes=40), server_time=NOW + timedelta(minutes=31))]
    )
    assert notifications.async_create.call_count == 2
    parking.dismiss()
    parking.dismiss()
    assert notifications.async_dismiss.call_count == 2


async def test_external_parking_follows_city_until_manual_choice(parking):
    parking.data = []
    parking.city_id = None
    parking.zone_id = None
    parking.data = await parking._async_update_data()
    assert (parking.city_id, parking.zone_id) == (5, 12)
    parking.client.tariffs.assert_awaited_with(5, 12)
    await parking.choose("city", 8)
    parking.data = await parking._async_update_data()
    assert parking.selected == SESSION
    assert (parking.city_id, parking.zone_id) == (8, 20)
    parking.client.tariffs.assert_any_await(8, 20)
    assert (parking.city_id, parking.zone_id) == (8, 20)


async def test_manual_extension_at_end_of_paid_hours_does_not_send_post(parking):
    parking.stats.rates = Mock(
        return_value=[
            {
                "CityID": 5,
                "ZoneID": 12,
                "ID": 2,
                "TypeID": 1,
                "DaysOfWeek": 31,
                "CategoryTypeID": 1,
                "HourPrice": 5,
                "BeginAt": "08:00",
                "EndAt": "12:30",
            }
        ]
    )
    with pytest.raises(ServiceValidationError, match="12:30"):
        await parking.change("extend_parking", CONFIRM)
    parking.client.change.assert_not_awaited()


@pytest.mark.parametrize("action", ["start_parking", "extend_parking"])
async def test_automatic_writes_require_agreement_before_post(parking, action):
    if action == "start_parking":
        parking.data = []
        parking.client.active.return_value = []
    else:
        parking.client.app_active.return_value = []
    with pytest.raises(ServiceValidationError, match="preflight"):
        await parking.change(action, CONFIRM, guard=lambda current: True)
    parking.client.app_active.assert_awaited_once()
    parking.client.change.assert_not_awaited()


async def test_automatic_extension_uses_both_views_before_and_after_write(parking):
    parking.client.app_active.side_effect = [[SESSION], [EXTENDED]]
    parking.client.active.side_effect = [[SESSION], [EXTENDED]]
    result = await parking.change("extend_parking", CONFIRM, guard=lambda current: current == SESSION)
    assert result["verified"] and result["app_verified"]
    assert parking.client.active.await_count == parking.client.app_active.await_count == 2
    parking.client.change.assert_awaited_once()


RATE = {
    "CityID": 5,
    "ZoneID": 12,
    "ID": 2,
    "TypeID": 1,
    "DaysOfWeek": 31,
    "CategoryTypeID": 1,
    "HourPrice": 5.5,
    "BeginAt": "08:00",
    "EndAt": "12:30",
}
TERMS = {**CONFIRM, "expected_close": SESSION.end.isoformat(), "expected_price": 5.5, "expected_tariff": 2}


@pytest.fixture
def quoted(parking, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(coordinator, "datetime", clock)
    parking.data = []
    parking.client.active.return_value = []
    parking.client.app_active.return_value = []
    parking.client.tariffs.return_value = [RATE]
    parking.auto._calendar = AsyncMock(return_value=frozenset())
    return parking


async def test_quoted_start_matches_fresh_terms_and_checks_both_views_once(quoted):
    quoted.client.active.side_effect = [[], [STARTED]]
    quoted.client.app_active.return_value = [STARTED]
    result = await quoted.change("start_parking", {**TERMS, "expected_close": "2026-01-08T10:30:00Z"})
    assert result["verified"] and result["app_verified"]
    assert [call.args for call in quoted.client.tariffs.await_args_list] == [(5, 12), (5, 12)]
    quoted.client.change.assert_awaited_once_with("start_parking", CAR, 5, 12, None, None)
    with pytest.raises(ServiceValidationError):
        await quoted.change("start_parking", TERMS)
    quoted.client.change.assert_awaited_once()


@pytest.mark.parametrize(
    "problem",
    [
        "app_id",
        "session_id",
        "both_ids",
        "no_tariff",
        "price",
        "disappeared",
        "ambiguous",
        "changed_close",
        "offline",
        "late_start",
        "overrun",
    ],
)
async def test_post_start_tariff_failure_keeps_the_permit_visible_without_retry(quoted, problem):
    row = STARTED
    if problem == "late_start":
        row = replace(row, start=NOW - timedelta(minutes=3))
    if problem == "overrun":
        row = replace(row, end=row.end + timedelta(minutes=1))
    live = replace(row, tariff_id=99) if problem in ("both_ids", "session_id") else row
    app = replace(row, tariff_id=99) if problem in ("both_ids", "app_id") else row
    if problem == "no_tariff":
        live = app = replace(row, tariff_id=None)
    after = {
        "price": [{**RATE, "HourPrice": 7}],
        "disappeared": [],
        "ambiguous": [RATE, {**RATE, "ID": 91}],
        "changed_close": [{**RATE, "EndAt": "14:00"}],
        "offline": CelloError("offline"),
    }
    quoted.client.active.side_effect = [[], [live]]
    quoted.client.app_active.return_value = [app]
    quoted.client.tariffs.side_effect = [[RATE], after.get(problem, [RATE])]
    with pytest.raises(HomeAssistantError):
        await quoted.change("start_parking", TERMS)
    assert quoted.last_result["status"] == "unverified"
    assert quoted.selected == live
    if problem != "late_start":
        assert quoted.last_result["detail"] == coordinator.TARIFF_WARNING
    with pytest.raises(ServiceValidationError):
        await quoted.change("start_parking", TERMS)
    quoted.client.change.assert_awaited_once()


@pytest.mark.parametrize("problem", ["stale_app", "app_expired", "future", "old_start"])
async def test_both_start_views_must_be_current(quoted, problem):
    row = STARTED
    if problem == "future":
        row = replace(row, start=NOW + timedelta(minutes=2))
    elif problem == "old_start":
        row = SESSION
    app = row
    if problem == "app_expired":
        app = replace(row, server_time=row.end)
    if problem == "stale_app":
        row = replace(row, start=NOW - timedelta(seconds=80))
        app = replace(row, server_time=NOW - timedelta(seconds=100))
    quoted.client.active.side_effect = [[], [row]]
    quoted.client.app_active.return_value = [app]
    with pytest.raises(HomeAssistantError):
        await quoted.change("start_parking", TERMS)
    assert quoted.last_result["status"] == "unverified"
    quoted.client.change.assert_awaited_once()


@pytest.mark.parametrize("caught_up", [True, False])
async def test_provider_clock_skew_only_repeats_the_reads(quoted, monkeypatch, caught_up):
    delay = AsyncMock()
    monkeypatch.setattr(coordinator.asyncio, "sleep", delay)
    future = replace(STARTED, start=NOW + timedelta(seconds=6))
    active = replace(future, server_time=future.start)
    quoted.client.active.side_effect = [[], [active], [active]]
    quoted.client.app_active.side_effect = [[future], [active if caught_up else future]]
    if caught_up:
        assert (await quoted.change("start_parking", TERMS))["verified"]
    else:
        with pytest.raises(HomeAssistantError):
            await quoted.change("start_parking", TERMS)
        assert quoted.last_result["status"] == "unverified"
    delay.assert_awaited_once_with(6)
    quoted.client.change.assert_awaited_once()


@pytest.mark.parametrize(
    "args",
    [
        {**CONFIRM, "expected_close": TERMS["expected_close"]},
        {**CONFIRM, "expected_tariff": 2},
        {**CONFIRM, "expected_price": 5.5},
        {**TERMS, "expected_close": "2026-01-08T12:30:00"},
        {**TERMS, "expected_close": "invalid"},
        {**TERMS, "expected_price": True},
        {**TERMS, "expected_tariff": 2.0},
    ],
)
async def test_partial_or_invalid_quote_never_downgrades_to_unguarded_start(quoted, args):
    with pytest.raises(ServiceValidationError, match="תעריף"):
        await quoted.change("start_parking", args)
    quoted.client.change.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [{"HourPrice": 6}, {"EndAt": "13:00"}, {"ID": 9}, {"BeginAt": "12:00"}, {"EndAt": "10:00"}],
)
async def test_stale_dashboard_cannot_start_with_cached_rates(quoted, changes):
    quoted.schedules = [RATE]
    quoted.client.tariffs.return_value = [{**RATE, **changes}]
    with pytest.raises(ServiceValidationError, match="תעריף"):
        await quoted.change("start_parking", TERMS)
    quoted.client.change.assert_not_awaited()


@pytest.mark.parametrize("failure", ["holiday", "offline", "closed_during_read"])
async def test_dashboard_guard_requires_verified_open_hours_at_send_time(quoted, failure):
    async def calendar(day):
        assert quoted._lock.locked()
        if failure == "closed_during_read":
            coordinator.datetime.now.return_value = SESSION.end
        return {day} if failure == "holiday" else set()

    quoted.auto._calendar.side_effect = calendar
    if failure == "offline":
        quoted.client.tariffs.side_effect = CelloError("offline")
    with pytest.raises(ServiceValidationError, match="תעריף"):
        await quoted.change("start_parking", TERMS)
    quoted.client.change.assert_not_awaited()


@pytest.mark.parametrize("change", ["match", "stale", "override", "cancel"])
async def test_additional_confirmation_retains_approved_terms(quoted, change):
    quoted.client.change.side_effect = [ConfirmationNeeded("Review offer", "remote-code"), None]
    with pytest.raises(ServiceValidationError, match="Review offer"):
        await quoted.change("start_parking", TERMS, user_id="owner")
    quoted.enter_reference("owner", quoted._pending.reference)
    if change == "match":
        quoted.client.active.side_effect = [[], [STARTED]]
        quoted.client.app_active.return_value = [STARTED]
        result = await quoted.confirm_offer("owner")
        assert result["app_verified"]
        assert quoted.client.tariffs.await_count == 3
        quoted.client.change.assert_awaited_with("start_parking", CAR, 5, 12, None, "remote-code")
        return
    if change == "cancel":

        def cancel(*args):
            quoted.cancel_offer("owner")
            return [RATE]

        quoted.client.tariffs.side_effect = cancel
    else:
        quoted.client.tariffs.return_value = [{**RATE, "HourPrice": 6}]
    with pytest.raises(ServiceValidationError):
        if change == "override":
            await quoted.change("start_parking", {**TERMS, **ACCEPT, "expected_price": 6}, user_id="owner")
        else:
            await quoted.confirm_offer("owner")
    quoted.client.change.assert_awaited_once()


async def test_delayed_extension_only_repeats_the_two_reads(parking, monkeypatch):
    delay = AsyncMock()
    monkeypatch.setattr(coordinator.asyncio, "sleep", delay)
    parking.client.change.return_value = 1
    parking.client.active.side_effect = [[SESSION], [EXTENDED], [EXTENDED]]
    parking.client.app_active.side_effect = [[SESSION], [SESSION], [EXTENDED]]
    result = await parking.change(
        "extend_parking",
        CONFIRM,
        user_id="owner",
        guard=lambda p: p == SESSION,
        notification_source="renewal",
    )
    assert result["verified"] and result["app_verified"]
    delay.assert_awaited_once()
    parking.client.change.assert_awaited_once()
    assert parking.client.active.await_count == parking.client.app_active.await_count == 3
    event, data = parking.hass.bus.async_fire.call_args.args
    assert event == "cello_parking_result" and data["notification_source"] == "renewal"
    assert not parking.observe_coverage(EXTENDED, same_session=True)


@pytest.mark.parametrize("reply,category", [(1, "pending"), (10, "progress"), (None, "unchanged")])
async def test_unchanged_end_has_a_safe_reason_and_manual_coverage_is_distinct(
    parking, monkeypatch, reply, category
):
    monkeypatch.setattr(coordinator.asyncio, "sleep", AsyncMock())
    parking.client.change.return_value = reply
    with pytest.raises(coordinator.ExtensionNotVerified) as raised:
        await parking.change(
            "extend_parking", CONFIRM, guard=lambda p: p == SESSION, notification_source="renewal"
        )
    assert raised.value.event == "extension_" + category
    assert parking.last_result["detail"] == raised.value.parking_reason
    assert parking.last_result["status"] == "unverified"
    assert parking.hass.bus.async_fire.call_count == 1
    newer = replace(EXTENDED, id=732, start=NOW)
    parking.data = [newer]
    assert parking.observe_coverage(newer, same_session=False)
    assert not parking.observe_coverage(newer, same_session=False)
    assert parking.last_result["status"] == "unverified"
    assert parking.last_result["covered_until"] == newer.end.isoformat()
    assert not parking.last_result["same_session"]
    assert parking.hass.bus.async_fire.call_count == 1
    parking.client.change.assert_awaited_once()


async def test_explicit_provider_error_is_not_retried_or_exposed(parking):
    parking.client.change.side_effect = coordinator.ExtensionIssue("provider", 500)
    with pytest.raises(coordinator.ExtensionNotVerified) as raised:
        await parking.change("extend_parking", CONFIRM, guard=lambda p: True, notification_source="renewal")
    assert "500" in raised.value.parking_reason
    assert parking.client.active.await_count == parking.client.app_active.await_count == 2
    parking.client.change.assert_awaited_once()


def _install_phone(parking, name="test", owner="testuser"):
    phone = Mock(
        entry_id=name,
        disabled_by=None,
        state=ConfigEntryState.LOADED,
        data={"user_id": owner, "device_name": name, "os_name": "iOS", "model": "iPhone"},
    )
    parking.hass.config_entries.async_entries.return_value.append(phone)
    parking.hass.services.has_service.return_value = True
    return phone


async def test_direct_extension_sends_one_component_notification(parking):
    _install_phone(parking, owner="owner")
    parking.client.active.side_effect = [[SESSION], [EXTENDED]]
    parking.client.app_active.return_value = [EXTENDED]
    await parking.change("extend_parking", CONFIRM, user_id="owner")
    event, data = parking.hass.bus.async_fire.call_args.args
    assert event == "cello_parking_result" and data["status"] == "verified"
    assert data["notification_source"] == "renewal"
    parking.hass.services.async_call.assert_awaited_once()
    domain, service, payload = parking.hass.services.async_call.await_args.args
    assert (domain, service) == ("notify", "mobile_app_test")
    assert payload["message"] == "החניה הוארכה"


RENEW = {**CONFIRM, "vehicle": CAR, "session_id": SESSION.id}
REPLACEMENT = replace(SESSION, id=988, start=NOW, end=NOW + timedelta(hours=3))


def _renewal_events(parking):
    return [
        payload
        for event, payload in (call.args for call in parking.hass.bus.async_fire.call_args_list)
        if event == "cello_parking_result"
    ]


@pytest.fixture
async def renewal_quote(parking, monkeypatch):
    monkeypatch.setattr("custom_components.cello.manual_renewal._now", lambda: NOW)
    parking.auto._calendar = AsyncMock(return_value=())
    parking.client.tariffs.return_value = [
        {**RATE, "EndAt": "19:00", "CategoryTypeName": "אורח", "ParkingMaxTime": 180}
    ]
    parking.client.extension_info.return_value = {"type": 0, "end_of_day": "19:00:00", "max_minutes": 180}
    preview = await parking.renewal.request(RENEW, "testuser")
    parking.client.change.assert_not_awaited()
    assert not _renewal_events(parking) and not parking.stop_request
    assert preview["pending"] is True and preview["renewal_id"]
    assert datetime.fromisoformat(preview["expires_at"]) == NOW + timedelta(seconds=60)
    assert datetime.fromisoformat(preview["closes_at"]) == NOW.replace(hour=19, minute=0)
    assert preview["vehicle"] == CAR and preview["session_id"] == SESSION.id
    assert datetime.fromisoformat(preview["ends"]) == SESSION.end
    assert preview["price"] == RATE["HourPrice"] and preview["max_minutes"] == 180
    return {**RENEW, "renewal_id": preview["renewal_id"]}


@pytest.mark.parametrize(
    ("user", "changed"),
    [
        (None, {}),
        ("different-user", {}),
        ("testuser", {"confirm": False}),
        ("testuser", {"renewal_id": "unknown"}),
        ("testuser", {"vehicle": OTHER}),
        ("testuser", {"session_id": SESSION.id + 1}),
    ],
)
async def test_renewal_requires_the_exact_approval(parking, renewal_quote, user, changed):
    with pytest.raises(HomeAssistantError):
        await parking.renewal.confirm({**renewal_quote, **changed}, user)
    parking.client.change.assert_not_awaited()
    assert not _renewal_events(parking)


@pytest.mark.parametrize(
    "reason",
    [
        "selection",
        "disagree",
        "stale",
        "stale_read",
        "removed",
        "price",
        "ineligible",
        "short",
        "limit",
        "cooldown",
        "expiry",
    ],
)
async def test_renewal_revalidates_before_stop(parking, renewal_quote, reason, monkeypatch):
    client = parking.client
    if reason == "selection":
        await parking.choose("vehicle", OTHER)
    elif reason == "disagree":
        client.app_active.return_value = []
    elif reason == "stale":
        client.active.return_value = client.app_active.return_value = [EXTENDED]
    elif reason == "stale_read":
        client.app_active.return_value = [replace(SESSION, server_time=NOW - timedelta(minutes=5))]
    elif reason == "removed":
        client.vehicles.return_value = [OTHER]
    elif reason == "price":
        client.tariffs.return_value[0]["HourPrice"] += 1
    elif reason == "ineligible":
        client.extension_info.return_value["type"] = -2
    elif reason == "short":
        client.extension_info.return_value["max_minutes"] = 10
    elif reason == "limit":
        parking.preferences.enforce = AsyncMock(side_effect=CelloError("limit"))
    elif reason == "cooldown":
        parking._completed[("start_parking", CAR)] = float("inf")
    elif reason == "expiry":

        async def expire_during_read():
            monkeypatch.setattr("custom_components.cello.manual_renewal.monotonic", lambda: float("inf"))
            return [SESSION]

        client.app_active.side_effect = expire_during_read
    with pytest.raises(HomeAssistantError):
        await parking.renewal.confirm(renewal_quote, "testuser")
    parking.client.change.assert_not_awaited()
    assert not _renewal_events(parking)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "history_failed",
        "stop_failed",
        "stop_disagrees",
        "start_failed",
        "start_disagrees",
        "start_offer",
        "wrong_car",
        "wrong_zone",
        "wrong_rate",
        "changed_price",
        "app_rate_only",
        "same_id",
        "unchanged_end",
        "duplicate",
    ],
)
async def test_one_result_per_renewal_and_no_replay(parking, renewal_quote, case):
    _install_phone(parking)
    _install_phone(parking, "other", "another-user")
    send = parking.hass.services.async_call
    client = parking.client
    changes = {
        "wrong_car": {"vehicle": OTHER},
        "wrong_zone": {"zone_id": 13},
        "wrong_rate": {"tariff_id": 3},
        "same_id": {"id": SESSION.id},
        "unchanged_end": {"end": SESSION.end},
    }

    async def write(action, vehicle, city, zone, before, code):
        assert (vehicle, city, zone, code) == (CAR, 5, 12, None)
        assert not _renewal_events(parking)
        send.assert_not_awaited()
        assert parking._lock.locked() and CAR in parking._changing
        if action == "stop_parking":
            assert before == SESSION
            if case == "success":
                async with asyncio.timeout(1):
                    with pytest.raises(HomeAssistantError):
                        await parking.renewal.confirm(renewal_quote, "testuser")
            if case == "stop_failed":
                raise CelloError("stop failed")
            client.active.return_value = []
            if case != "stop_disagrees":
                client.app_active.return_value = []
            client.active.reset_mock()
            client.app_active.reset_mock()
            return
        assert action == "start_parking" and before is None
        client.active.assert_awaited()
        client.app_active.assert_awaited()
        if case == "start_failed":
            raise CelloError("start failed")
        if case == "start_offer":
            raise ConfirmationNeeded("private message", "private code")
        rows = [replace(REPLACEMENT, **changes.get(case, {}))]
        if case == "duplicate":
            rows.append(replace(REPLACEMENT, id=989))
        client.active.return_value = rows
        if case == "changed_price":
            client.tariffs.return_value = [{**client.tariffs.return_value[0], "HourPrice": 8}]
        if case == "app_rate_only":
            client.app_active.return_value = [replace(REPLACEMENT, tariff_id=9)]
            return
        if case != "start_disagrees":
            client.app_active.return_value = rows

    client.change.side_effect = write
    verified = case in ("success", "history_failed")
    if case == "history_failed":
        parking.stats.update = AsyncMock(side_effect=TimeoutError())
    if verified:
        response = await parking.renewal.confirm(renewal_quote, "testuser")
        assert response["verified"] and response["app_verified"]
        assert response["parking"] == REPLACEMENT.summary()
        assert parking.selected == REPLACEMENT
    else:
        with pytest.raises(HomeAssistantError):
            await parking.renewal.confirm(renewal_quote, "testuser")
    with pytest.raises(HomeAssistantError):
        await parking.renewal.confirm(renewal_quote, "testuser")
    expected = ["stop_parking"] if case.startswith("stop_") else ["stop_parking", "start_parking"]
    assert [call.args[0] for call in client.change.await_args_list] == expected
    [result] = _renewal_events(parking)
    assert result["action"] == "extend_parking"
    assert result["status"] == ("verified" if verified else "unverified")
    if not verified:
        stage = "stop_unknown" if case.startswith("stop_") else "restart_unknown"
        if case in ("wrong_rate", "changed_price", "app_rate_only"):
            stage = "restart_tariff"
        assert result["detail"] == coordinator.EXTENSION_REASONS[stage]
        assert result["renewal_issue"] == f"extension_{stage}"
    assert result["notification_source"] == "renewal"
    send.assert_awaited_once()
    domain, service, payload = send.await_args.args
    assert (domain, service) == ("notify", "mobile_app_test")
    assert payload["data"]["url"] == automatic.DASHBOARD and "actions" not in payload["data"]
    assert renewal_quote["renewal_id"] not in repr((result, payload))
    assert not parking.offer_active and "private" not in repr((result, payload))
    if verified:
        assert (payload["title"], payload["message"]) == ("Cello", "החניה הוארכה")
    else:
        assert result["detail"] in payload["message"] and "החניה הוארכה" not in repr(payload)
    automatic.persistent_notification.async_create.assert_not_called()


@pytest.mark.parametrize(
    "case", ["missing", "ambiguous", "unavailable", "disabled", "failed", "unexpected", "pinned"]
)
async def test_notification_failure_never_retries_or_redirects_renewal(parking, renewal_quote, case):
    _install_phone(parking, "stranger", "other-user")
    if case != "missing":
        phone = _install_phone(parking)
        if case in ("ambiguous", "pinned"):
            _install_phone(parking, "second")
        if case == "disabled":
            phone.disabled_by = "user"
    auto = parking.auto.for_vehicle(CAR)
    if case in ("unavailable", "pinned"):
        auto.state = {
            "owner": "testuser",
            "vehicle": CAR,
            "status": "monitoring",
            "phone": "second" if case == "pinned" else "unavailable",
        }
    send = parking.hass.services.async_call
    if case == "failed":
        send.side_effect = TimeoutError()
    if case == "unexpected":
        send.side_effect = RuntimeError("private notification details")
    client = parking.client
    client.active.side_effect = client.app_active.side_effect = [[SESSION], [], [REPLACEMENT]]
    result = await parking.renewal.confirm(renewal_quote, "testuser")
    assert result["verified"] and result["app_verified"]
    assert [c.args[0] for c in client.change.await_args_list] == ["stop_parking", "start_parking"]
    [event] = _renewal_events(parking)
    assert event["notification_source"] == "renewal" and event["status"] == "verified"
    assert send.await_count == int(case in ("failed", "unexpected", "pinned"))
    saved = automatic.persistent_notification.async_create
    if case == "pinned":
        assert send.await_args.args[1] == "mobile_app_second"
        saved.assert_not_called()
    else:
        saved.assert_called_once_with(parking.hass, "החניה הוארכה", "Cello", auto._tag)
