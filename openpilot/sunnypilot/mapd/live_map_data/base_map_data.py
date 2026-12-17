"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import time
from abc import abstractmethod, ABC

import openpilot.cereal.messaging as messaging
from openpilot.common.params import Params
from openpilot.common.constants import CV
from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.sunnypilot.mapd.hk_cameras import CameraAlertMode
from openpilot.sunnypilot.mapd.hk_cameras.road_data import load_cameras
from openpilot.sunnypilot.mapd.hk_cameras.tracker import CameraAhead, CameraKind, CameraTracker
from openpilot.sunnypilot.navd.helpers import coordinate_from_param

MAX_SPEED_LIMIT = V_CRUISE_UNSET * CV.KPH_TO_MS


class BaseMapData(ABC):
  def __init__(self):
    self.params = Params()

    self.sm = messaging.SubMaster(['gpsLocationSP'])
    self.pm = messaging.PubMaster(['liveMapDataSP'])

    self.localizer_valid = False
    self.last_bearing = None
    self.last_position = coordinate_from_param("LastGPSPositionFused", self.params)

    self.camera_tracker = CameraTracker()
    self.camera_ahead: CameraAhead | None = None
    self.reload_cameras()

  def reload_cameras(self) -> None:
    self.camera_tracker.set_cameras(load_cameras()[1])

  def update_camera(self) -> None:
    mode = self.params.get("HkCameraAlert", return_default=True)
    location = self.sm['gpsLocationSP']
    if mode == CameraAlertMode.off or not (self.sm.alive['gpsLocationSP'] and self.sm.valid['gpsLocationSP'] and location.hasFix):
      self.camera_tracker.reset()
      self.camera_ahead = None
      return

    self.camera_ahead = self.camera_tracker.update(time.monotonic(), location.latitude, location.longitude, location.bearingDeg,
                                                   location.speed, red_light=mode == CameraAlertMode.speed_and_red_light)

  @abstractmethod
  def update_location(self) -> None:
    pass

  @abstractmethod
  def get_current_speed_limit(self) -> float:
    pass

  @abstractmethod
  def get_next_speed_limit_and_distance(self) -> tuple[float, float]:
    pass

  @abstractmethod
  def get_current_road_name(self) -> str:
    pass

  def publish(self) -> None:
    speed_limit = self.get_current_speed_limit()
    next_speed_limit, next_speed_limit_distance = self.get_next_speed_limit_and_distance()

    mapd_sp_send = messaging.new_message('liveMapDataSP')
    mapd_sp_send.valid = self.sm['gpsLocationSP'].gpsOK
    live_map_data = mapd_sp_send.liveMapDataSP

    live_map_data.speedLimitValid = bool(MAX_SPEED_LIMIT > speed_limit > 0)
    live_map_data.speedLimit = speed_limit
    live_map_data.speedLimitAheadValid = bool(MAX_SPEED_LIMIT > next_speed_limit > 0)
    live_map_data.speedLimitAhead = next_speed_limit
    live_map_data.speedLimitAheadDistance = next_speed_limit_distance
    live_map_data.roadName = self.get_current_road_name()

    traffic_camera = live_map_data.trafficCamera
    traffic_camera.announceCount = self.camera_tracker.announce_count
    if self.camera_ahead is not None:
      traffic_camera.valid = True
      traffic_camera.kind = 'redLight' if self.camera_ahead.camera.kind == CameraKind.red_light else 'speed'
      traffic_camera.distance = self.camera_ahead.distance
      traffic_camera.speedLimit = self.camera_ahead.camera.limit_kph * CV.KPH_TO_MS

    self.pm.send('liveMapDataSP', mapd_sp_send)

  def tick(self) -> None:
    self.sm.update(0)
    self.update_location()
    self.update_camera()
    self.publish()
