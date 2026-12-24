"""Synthetic device reports only. No Home Assistant state, clock, notification or API access."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.cello.detection import Detector

BASE = datetime(2030, 3, 27, 11, tzinfo=UTC)


def time_at(seconds):
    return BASE + timedelta(seconds=seconds)


def sample(detector, seconds, activity, metres=0, speed=None, *, gps=None, motion=None, **changes):
    fields = dict(
        now=time_at(seconds),
        gps_at=time_at(seconds if gps is None else gps),
        activity_at=time_at(seconds if motion is None else motion),
        latitude=10 + metres / 111_195,
        longitude=20,
        accuracy=8,
        activity=activity,
        confidence="High",
        speed=speed,
        parked=False,
    )
    return detector.observe(**{**fields, **changes})


def arrive(detector, start=0):
    assert sample(detector, start, "Automotive", -100, 10) is None
    assert sample(detector, start + 12, "Walking", 0, 1) is None
    return sample(detector, start + 35, "Walking", 20, 1, motion=start + 12)


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"activity": None}, "activity_unavailable"),
        ({"activity": "Permission Denied"}, "activity_unavailable"),
        ({"activity": "unknown"}, "activity_unavailable"),
        ({"activity": "Cycling"}, "activity_unavailable"),
        ({"activity": "Running"}, "activity_unavailable"),
        ({"activity_at": None}, "activity_unavailable"),
        ({"activity_at": time_at(-181)}, "stale_activity"),
        ({"activity_at": time_at(6)}, "stale_activity"),
        ({"gps_at": None}, "gps_unavailable"),
        ({"gps_at": time_at(-91)}, "stale_gps"),
        ({"gps_at": time_at(6)}, "stale_gps"),
        ({"gps_at": time_at(-11)}, "unsynced"),
        ({"confidence": "Low"}, "low_confidence"),
        ({"confidence": "unknown"}, "low_confidence"),
        ({"accuracy": None}, "poor_accuracy"),
        ({"accuracy": 0}, "poor_accuracy"),
        ({"accuracy": 36}, "poor_accuracy"),
        ({"accuracy": float("nan")}, "poor_accuracy"),
        ({"latitude": 91}, "gps_unavailable"),
        ({"longitude": None}, "gps_unavailable"),
        ({"latitude": 0, "longitude": 0}, "gps_unavailable"),
        ({"longitude": float("inf")}, "gps_unavailable"),
        ({"speed": float("nan")}, "invalid_speed"),
        ({"speed": 140}, "invalid_speed"),
        ({"now": BASE.replace(tzinfo=None)}, "invalid_clock"),
        ({"parked": None}, "parking_unavailable"),
    ],
)
def test_unreliable_driving_report_cannot_arm_arrival(fields, reason):
    d = Detector()
    assert sample(d, 0, **{"activity": "Automotive", "speed": 12, **fields}) is None
    assert d.issue == reason
    assert sample(d, 10, "Walking") is None
    assert sample(d, 35, "Walking", 20) is None
    assert not d.acknowledge()


def test_confirmed_arrival_preserves_stop_point_and_only_sends_once():
    d = Detector()
    event = arrive(d)
    assert d.issue is None and event.kind == "arrival"
    assert (event.latitude, event.longitude, event.accuracy) == (10, 20, 8)
    assert event.at == time_at(35)
    assert event.distance_m == pytest.approx(20, abs=0.1)
    assert "latitude" not in repr(event)
    assert sample(d, 60, "Walking", 40) is None
    assert sample(d, 100, "Stationary", 50) is None
    assert arrive(d, 130) is None
    assert d.issue == "handled"
    assert arrive(d, 700).kind == "arrival"


def test_timer_repetition_and_out_of_order_updates_cannot_count_as_fresh_fixes():
    d = Detector()
    assert sample(d, 0, "Driving", speed=10) is None
    assert sample(d, 15, "Stationary") is None
    for tick in (45, 75, 105, 135):
        assert sample(d, tick, "Stationary", gps=15, motion=15) is None
        assert d.issue in ("duplicate", "stale_gps")
    assert sample(d, 136, "Stationary", motion=12) is None
    assert d.issue == "unsynced"
    assert sample(d, 137, "Stationary", motion=15).kind == "arrival"


@pytest.mark.parametrize("speed", [None, -1])
def test_actual_driving_can_be_inferred_from_two_moving_fixes_without_speed(speed):
    d = Detector()
    assert sample(d, 0, "in_vehicle", -200, speed, confidence=None) is None
    assert sample(d, 20, "Automotive", -20, speed, motion=0, confidence="medium") is None
    assert sample(d, 30, "Walking", 0, speed) is None
    assert sample(d, 50, "Walking", 10, speed, motion=30).kind == "arrival"


def test_low_speed_car_and_traffic_pause_do_not_trigger():
    d = Detector()
    for i in range(8):
        assert sample(d, i * 30, "Automotive", i * 3, speed=None) is None
    assert sample(d, 250, "Stationary", 30) is None
    assert sample(d, 375, "Stationary", 33) is None
    assert sample(d, 390, "Automotive", 60, 8) is None
    assert sample(d, 420, "Stationary", 100, 0) is None
    assert sample(d, 539, "Stationary", 110, 0) is None
    assert sample(d, 540, "Automotive", 120, 12) is None
    assert sample(d, 570, "Automotive", 450, 12) is None
    assert not d.acknowledge()


def test_jump_stale_drive_and_runaway_walking_do_not_place_a_stop():
    d = Detector()
    assert sample(d, 0, "Automotive", speed=11) is None
    assert sample(d, 1, "Walking", 200) is None
    assert d.issue == "gps_jump"
    assert sample(d, 400, "Walking", 240) is None
    assert sample(d, 425, "Walking", 260) is None
    assert sample(d, 450, "Automotive", 300, 11) is None
    assert sample(d, 500, "Walking", 320) is None
    assert sample(d, 535, "Walking", 460) is None
    assert d.issue == "moved"
    assert sample(d, 560, "Walking", 475) is None


def test_no_departure_for_unacknowledged_simulation():
    d = Detector()
    assert arrive(d).kind == "arrival"
    assert sample(d, 90, "Automotive", 40, 12) is None
    assert sample(d, 110, "Automotive", 270, 10) is None
    assert not d.acknowledge()


def test_simulated_acknowledgment_departure_is_one_shot_until_reset():
    d = Detector()
    assert not d.acknowledge()
    assert arrive(d).kind == "arrival"
    assert d.acknowledge()
    assert not d.acknowledge()
    assert sample(d, 100, "Walking", 100) is None
    assert sample(d, 150, "Walking", 210) is None
    assert sample(d, 340, "Automotive", 18) is None
    assert sample(d, 350, "Automotive", 60) is None
    assert sample(d, 360, "Automotive", 160) is None
    event = sample(d, 370, "Automotive", 260)
    assert event.kind == "departure" and event.distance_m == pytest.approx(260, abs=0.1)
    assert sample(d, 400, "Automotive", 540, 12) is None and d.issue == "handled"
    d.reset()
    assert not d.acknowledge()
    assert arrive(d, 500).kind == "arrival"


def test_expired_arrival_cannot_be_acknowledged():
    d = Detector()
    assert arrive(d).kind == "arrival"
    assert sample(d, 650, "Stationary") is None
    assert not d.acknowledge()


def test_active_session_needs_stationary_anchor_then_fresh_displacement_away():
    d = Detector()
    current = {"parked": True, "session_id": 1}
    assert sample(d, 0, "Automotive", 0, 10, **current) is None
    assert sample(d, 20, "Automotive", 240, 12, **current) is None
    assert d.issue == "awaiting_anchor"
    assert sample(d, 90, "Stationary", 270, 0, **current) is None
    assert sample(d, 120, "Stationary", 275, 0, **current) is None
    assert d.issue == "awaiting_movement"
    assert sample(d, 180, "Automotive", 310, 10, **current) is None
    assert sample(d, 195, "Automotive", 470, 10, accuracy=120, **current) is None
    assert sample(d, 210, "Automotive", 580, 10, motion=180, **current).kind == "departure"
    assert sample(d, 240, "Automotive", 900, 10, **current) is None and d.issue == "handled"


@pytest.mark.parametrize("current", [{"parked": True, "session_id": 2}, {"parked": False}])
def test_changed_or_ended_session_drops_departure_evidence(current):
    d = Detector()
    previous = {"parked": True, "session_id": 1}
    assert sample(d, 0, "Stationary", 0, 0, **previous) is None
    assert sample(d, 30, "Stationary", 0, 0, **previous) is None
    assert sample(d, 60, "Automotive", 30, 12, **previous) is None
    assert sample(d, 80, "Automotive", 270, 12, **current) is None
    assert sample(d, 100, "Automotive", 500, 12, **current) is None


def test_walking_away_and_driving_from_elsewhere_do_not_count_as_return():
    d = Detector()
    assert arrive(d).kind == "arrival"
    assert d.acknowledge()
    assert sample(d, 240, "Walking", 250) is None
    assert sample(d, 280, "Automotive", 280, 11) is None
    assert sample(d, 300, "Automotive", 510, 11) is None
    assert d.issue == "away_from_anchor"


def test_activity_permission_loss_clears_partial_motion_evidence():
    d = Detector()
    assert sample(d, 0, "Automotive", speed=10) is None
    assert sample(d, 30, "Stationary") is None
    assert sample(d, 50, "Unknown") is None
    assert sample(d, 160, "Stationary") is None
    assert not d.acknowledge()


def test_inconsistent_walking_speed_without_measurement_drops_candidate():
    d = Detector()
    assert sample(d, 0, "Automotive", speed=10) is None
    assert sample(d, 30, "Walking") is None
    assert sample(d, 50, "Walking", 90) is None
    assert d.issue == "moved"
    assert not d.acknowledge()


def test_explicit_reset_forgets_the_anchor_and_does_not_guess_on_restart():
    d = Detector()
    assert arrive(d).kind == "arrival"
    assert d.acknowledge()
    d.reset()
    for t, m in ((90, 20), (110, 220), (130, 430)):
        assert sample(d, t, "Automotive", m, 11, parked=True, session_id="unfamiliar") is None
        assert d.issue == "awaiting_anchor"


def test_explicit_stop_at_traffic_light_with_only_same_gps_fix_cannot_confirm():
    d = Detector()
    assert sample(d, 0, "Automotive", 0, 10) is None
    assert sample(d, 10, "Stationary", 20, 0) is None
    for t in (40, 70, 100, 130):
        assert sample(d, t, "Stationary", 20, 0, gps=10) is None
    assert not d.acknowledge()
