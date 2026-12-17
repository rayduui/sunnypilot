"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
from dataclasses import dataclass
from enum import IntEnum

METERS_PER_DEGREE = 111320.

# Speed cameras are announced this long before reaching them, red light cameras later as they sit in dense streets
LEAD_TIME = 15.  # s
LEAD_TIME_RED_LIGHT = 8.  # s
MIN_RANGE, MAX_RANGE = 200., 500.  # m
MIN_RANGE_RED_LIGHT, MAX_RANGE_RED_LIGHT = 80., 200.  # m
MIN_SPEED = 3.  # m/s, below this GPS headings are poor and nothing new is announced

# How far off the camera can be from straight ahead: a fixed width close by, a cone further out for bends
SIDE_DISTANCE = 35.  # m
SIDE_ANGLE = 20.  # deg
# Traffic direction the camera watches against our heading. Directions that are only a compass word are coarse
HEADING_TOLERANCE = 40.  # deg
HEADING_TOLERANCE_COARSE = 70.  # deg
# Looser limits for a camera that is already shown, so that it doesn't flicker
HOLD_RANGE = 600.  # m
HOLD_EXTRA_ANGLE = 20.  # deg
HOLD_SIDE_DISTANCE = 60.  # m

# A camera, or its twin on the other side of the road, is announced once per pass
REPEAT_TIME = 120.  # s
TWIN_DISTANCE = 80.  # m


class CameraKind(IntEnum):
  speed = 0
  red_light = 1


@dataclass(frozen=True)
class Camera:
  kind: CameraKind
  id: int
  latitude: float
  longitude: float
  bearing: float | None  # direction of the traffic it watches, None if unknown
  bearing_exact: bool  # measured from the road, rather than a compass word such as "eastbound"
  limit_kph: int  # 0 if unknown


@dataclass(frozen=True)
class CameraAhead:
  camera: Camera
  distance: float


def angle_between(a: float, b: float) -> float:
  return abs((a - b + 180.) % 360. - 180.)


def offset(latitude: float, longitude: float, camera: Camera) -> tuple[float, float]:
  """Meters east and north from a position to a camera."""
  return ((camera.longitude - longitude) * METERS_PER_DEGREE * math.cos(math.radians(latitude)),
          (camera.latitude - latitude) * METERS_PER_DEGREE)


class CameraTracker:
  """Finds the next camera on the way from position and heading.

  There is no map matching, so a camera on a parallel or stacked road with traffic in the same direction
  can be picked up too. That is acceptable for a notification and the reason it must not control the car.
  """

  def __init__(self, cameras: list[Camera] | None = None):
    self.cameras = cameras or []
    self.current: Camera | None = None
    self.announce_count = 0
    self._announced: list[tuple[float, Camera]] = []

  def set_cameras(self, cameras: list[Camera]) -> None:
    self.cameras = cameras
    self.current = None

  def reset(self) -> None:
    self.current = None

  @staticmethod
  def _announce_range(kind: CameraKind, speed: float) -> float:
    if kind == CameraKind.red_light:
      return min(max(speed * LEAD_TIME_RED_LIGHT, MIN_RANGE_RED_LIGHT), MAX_RANGE_RED_LIGHT)
    return min(max(speed * LEAD_TIME, MIN_RANGE), MAX_RANGE)

  @staticmethod
  def _distance_ahead(camera: Camera, latitude: float, longitude: float, heading: float, max_range: float, hold: bool) -> float | None:
    east, north = offset(latitude, longitude, camera)
    if abs(east) > max_range or abs(north) > max_range:
      return None

    extra = HOLD_EXTRA_ANGLE if hold else 0.
    if camera.bearing is not None:
      tolerance = HEADING_TOLERANCE if camera.bearing_exact else HEADING_TOLERANCE_COARSE
      if angle_between(heading, camera.bearing) > tolerance + extra:
        return None

    h = math.radians(heading)
    ahead = east * math.sin(h) + north * math.cos(h)
    side = abs(east * math.cos(h) - north * math.sin(h))
    if ahead <= 0. or side > max(HOLD_SIDE_DISTANCE if hold else SIDE_DISTANCE, ahead * math.tan(math.radians(SIDE_ANGLE + extra))):
      return None

    distance = math.hypot(east, north)
    return distance if distance <= max_range else None

  def _announced_recently(self, camera: Camera, now: float) -> bool:
    self._announced = [(t, c) for t, c in self._announced if now - t < REPEAT_TIME]
    return any(c.kind == camera.kind and math.hypot(*offset(c.latitude, c.longitude, camera)) < TWIN_DISTANCE for _, c in self._announced)

  def update(self, now: float, latitude: float, longitude: float, heading: float, speed: float, red_light: bool) -> CameraAhead | None:
    held = None
    if self.current is not None and (red_light or self.current.kind == CameraKind.speed):
      held = self._distance_ahead(self.current, latitude, longitude, heading, HOLD_RANGE, hold=True)

    nearest: CameraAhead | None = None
    if speed >= MIN_SPEED:
      for camera in self.cameras:
        if camera.kind == CameraKind.red_light and not red_light:
          continue
        distance = self._distance_ahead(camera, latitude, longitude, heading, self._announce_range(camera.kind, speed), hold=False)
        if distance is not None and (nearest is None or distance < nearest.distance):
          nearest = CameraAhead(camera, distance)

    if self.current is not None and held is not None and (nearest is None or held <= nearest.distance):
      return CameraAhead(self.current, held)

    self.current = nearest.camera if nearest is not None else None
    if self.current is not None:
      if not self._announced_recently(self.current, now):
        self.announce_count += 1
      self._announced.append((now, self.current))
    return nearest
