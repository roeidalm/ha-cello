"""Parking hints for simulation only. No services, timers, storage or network access."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

GPS_AGE = 90
ACTIVITY_AGE = 180
MAX_ACCURACY = 35
WALK_DWELL = 20
STILL_DWELL = 120
ANCHOR_DWELL = 30
REARM_SECONDS = 600
DEPARTURE_METERS = 150


@dataclass(frozen=True, slots=True, repr=False)
class Detection:
    """The first stop point on arrival, or the newest driving point on departure."""

    kind: Literal["arrival", "departure"]
    latitude: float
    longitude: float
    accuracy: float
    at: datetime
    distance_m: float


@dataclass(frozen=True, slots=True, repr=False)
class _Fix:
    latitude: float
    longitude: float
    accuracy: float
    speed: float | None
    motion: str
    at: datetime
    activity_ts: float

    @property
    def ts(self) -> float:
        return self.at.timestamp()

    @property
    def slow(self) -> bool:
        return self.speed is None or self.speed <= (2.5 if self.motion == "walk" else 1.5)

    def distance(self, other: _Fix) -> float:
        """Great-circle distance in metres."""
        a, b = math.radians(self.latitude), math.radians(other.latitude)
        delta = math.radians(other.longitude - self.longitude)
        h = math.sin((a - b) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(delta / 2) ** 2
        return 12_742_000 * math.asin(math.sqrt(min(1.0, h)))

    def driving(self, previous: _Fix | None) -> bool:
        if self.motion != "drive":
            return False
        if self.speed is not None:
            return self.speed >= 5
        if not previous or previous.motion != "drive" or not 0 < self.ts - previous.ts <= 120:
            return False
        net = previous.distance(self) - previous.accuracy - self.accuracy
        return net >= max(60, 4 * (self.ts - previous.ts))


def _number(value) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _motion(activity: str | None) -> str | None:
    value = str(activity).strip().casefold().replace("_", " ")
    if value in ("automotive", "driving", "in vehicle", "in car", "car"):
        return "drive"
    if value in ("stationary", "still"):
        return "still"
    if value == "walking":
        return "walk"
    return None


class Detector:
    """One phone and one vehicle. Only distinct, chronological fixes advance a hypothesis."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.issue: str | None = None
        self._last: _Fix | None = None
        self._drive: _Fix | None = None
        self._stop: _Fix | None = None
        self._pending: _Fix | None = None
        self._anchor: _Fix | None = None
        self._alerted = -math.inf
        self._parked = False
        self._session: str | int | None = None
        self._handled = False

    def acknowledge(self) -> bool:
        """Arm just the simulated departure for the last unacknowledged arrival."""
        if self._pending is None or self._parked:
            return False
        self._anchor = self._pending
        self._pending = self._drive = self._stop = None
        self.issue = "awaiting_movement"
        return True

    def _reject(self, issue: str) -> None:
        self.issue = issue

    def observe(
        self,
        *,
        now: datetime,
        gps_at: datetime | None,
        activity_at: datetime | None,
        latitude: float | None,
        longitude: float | None,
        accuracy: float | None,
        activity: str | None,
        parked: bool,
        speed: float | None = None,
        confidence: str | None = None,
        session_id: str | int | None = None,
    ) -> Detection | None:
        """Use aware observation timestamps, WGS84 degrees, accuracy in metres and speed in m/s."""
        if type(parked) is not bool:
            return self._reject("parking_unavailable")
        if parked != self._parked or (parked and self._session != session_id):
            # Evidence from another parking session must not trigger a departure here.
            self._parked, self._session = parked, session_id if parked else None
            self._drive = self._stop = self._pending = self._anchor = None
            self._handled = False
        if self._handled:
            return self._reject("handled")
        if not isinstance(now, datetime) or now.utcoffset() is None:
            return self._reject("invalid_clock")
        if self._pending and now.timestamp() - self._alerted >= REARM_SECONDS:
            self._pending = None
        if (
            not isinstance(gps_at, datetime)
            or gps_at.utcoffset() is None
            or not _number(latitude)
            or not -90 <= latitude <= 90
            or not _number(longitude)
            or not -180 <= longitude <= 180
            or (latitude == longitude == 0)
        ):
            return self._reject("gps_unavailable")
        if not -5 <= now.timestamp() - gps_at.timestamp() <= GPS_AGE:
            return self._reject("stale_gps")
        if not _number(accuracy) or not 0 < accuracy <= MAX_ACCURACY:
            return self._reject("poor_accuracy")
        motion = _motion(activity)
        if not motion or not isinstance(activity_at, datetime) or activity_at.utcoffset() is None:
            self._drive = self._stop = None
            return self._reject("activity_unavailable")
        if not -5 <= now.timestamp() - activity_at.timestamp() <= ACTIVITY_AGE:
            return self._reject("stale_activity")
        if confidence is not None and str(confidence).strip().casefold() not in ("high", "medium"):
            self._drive = self._stop = None
            return self._reject("low_confidence")
        if speed == -1:  # iOS uses a negative speed when no speed measurement is available.
            speed = None
        if speed is not None and (not _number(speed) or not 0 <= speed <= 70):
            return self._reject("invalid_speed")
        fix = _Fix(latitude, longitude, accuracy, speed, motion, gps_at, activity_at.timestamp())
        prev = self._last
        if prev and fix.ts <= prev.ts:
            return self._reject("duplicate")
        if fix.activity_ts > fix.ts + 5 or (prev and fix.activity_ts < prev.activity_ts):
            return self._reject("unsynced")
        if prev and prev.distance(fix) - (prev.accuracy + accuracy) > 70 * (fix.ts - prev.ts):
            return self._reject("gps_jump")
        self._last = fix
        self.issue = None
        if self._parked or self._anchor:
            return self._departure(fix, prev)
        return self._arrival(fix, prev)

    def _arrival(self, fix: _Fix, prev: _Fix | None) -> Detection | None:
        if fix.motion == "drive":
            self._stop = None
            if fix.driving(prev):
                self._drive = fix
                self._pending = None
            return self._reject("awaiting_stop" if self._drive else "awaiting_drive")
        if not self._drive or fix.ts - self._drive.ts > 300:
            self._drive = self._stop = None
            return self._reject("handled" if self._pending else "awaiting_drive")
        if not fix.slow or fix.activity_ts <= self._drive.activity_ts:
            self._stop = None
            return self._reject("awaiting_stop")
        if self._stop is None:
            self._stop = fix
            return self._reject("confirming_stop")
        point = self._stop
        distance = point.distance(fix)
        elapsed = fix.ts - point.ts
        walking = fix.motion == "walk"
        # Even without reported speed, a fast-moving pair is not a walking stop.
        limit = min(100, 2.5 * elapsed + point.accuracy + fix.accuracy) if walking else 50
        if distance > limit or elapsed > 180:
            self._drive = self._stop = None
            return self._reject("moved")
        if elapsed < (WALK_DWELL if walking else STILL_DWELL):
            return self._reject("confirming_stop")
        self._drive = self._stop = None
        if fix.ts - self._alerted < REARM_SECONDS:
            return self._reject("handled")
        self._alerted = fix.ts
        self._pending = point
        return Detection("arrival", point.latitude, point.longitude, point.accuracy, fix.at, distance)

    def _departure(self, fix: _Fix, prev: _Fix | None) -> Detection | None:
        if not self._anchor:
            # A session first observed in motion has no reliable origin. Learn a
            # stationary reference only while that same session remains active.
            if fix.motion != "still" or not fix.slow:
                self._stop = None
            elif not self._stop or self._stop.distance(fix) > 50 or fix.ts - self._stop.ts > 180:
                self._stop = fix
            elif fix.ts - self._stop.ts >= ANCHOR_DWELL:
                self._anchor, self._stop = self._stop, None
            return self._reject("awaiting_movement" if self._anchor else "awaiting_anchor")
        if fix.motion != "drive":
            self._drive = None
            return self._reject("awaiting_movement")
        distance = self._anchor.distance(fix)
        if not self._drive or fix.ts - self._drive.ts > 120:
            nearby = prev and fix.ts - prev.ts <= 90 and self._anchor.distance(prev) <= 90
            self._drive = fix if distance <= DEPARTURE_METERS or nearby else None
            return self._reject("confirming_drive" if self._drive else "away_from_anchor")
        gain = distance - self._anchor.distance(self._drive)
        if (
            not fix.driving(self._drive)
            or fix.ts - self._drive.ts < 10
            or distance - self._anchor.accuracy - fix.accuracy < DEPARTURE_METERS
            or gain < 60
        ):
            return self._reject("confirming_drive")
        self._handled = True
        self._drive = self._anchor = None
        return Detection("departure", fix.latitude, fix.longitude, fix.accuracy, fix.at, distance)
