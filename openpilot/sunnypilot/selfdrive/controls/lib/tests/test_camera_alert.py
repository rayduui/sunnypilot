"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import openpilot.cereal.messaging as messaging
from openpilot.cereal import custom
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.mapd.hk_cameras import CameraAlertMode
from openpilot.sunnypilot.mapd.hk_cameras.tracker import METERS_PER_DEGREE, Camera, CameraKind
from openpilot.sunnypilot.mapd.live_map_data.osm_map_data import OsmMapData
from openpilot.sunnypilot.selfdrive.controls.lib.camera_alert import CameraAlert
from openpilot.sunnypilot.selfdrive.selfdrived.events import ET, EVENTS_SP, EventsSP

EventNameSP = custom.OnroadEventSP.EventName
LATITUDE, LONGITUDE, SPEED = 22.3, 114.17, 20.


class TestCameraAlert(OpenpilotTestCase):
  """From GPS position to alert, through the same messages as on the road."""

  def setup_method(self):
    self.map_data = OsmMapData()
    self.pm = messaging.PubMaster(['gpsLocationSP'])
    self.sm = messaging.SubMaster(['liveMapDataSP'])
    self.alert = CameraAlert()

  def drive_past(self, kind: CameraKind, mode: CameraAlertMode) -> tuple[list[int], list[float]]:
    Params().put("HkCameraAlert", int(mode), block=True)
    self.map_data.camera_tracker.set_cameras([Camera(kind, 1, LATITUDE, LONGITUDE, 0., True, 70)])
    events, distances = [], []
    for north in range(-500, 100, int(SPEED)):
      msg = messaging.new_message('gpsLocationSP', valid=True)
      location = msg.gpsLocationSP
      location.hasFix = location.gpsOK = True
      location.latitude, location.longitude, location.speed = LATITUDE + north / METERS_PER_DEGREE, LONGITUDE, SPEED
      self.pm.send('gpsLocationSP', msg)
      self.map_data.tick()
      self.sm.update(100)

      events_sp = EventsSP()
      for _ in range(3):  # the planner runs more often than the map data is published
        self.alert.update(self.sm, events_sp)
      events += events_sp.names
      camera = self.sm['liveMapDataSP'].trafficCamera
      if camera.valid:
        distances.append(camera.distance)
        assert abs(camera.speedLimit * 3.6 - 70) < 0.1
    return events, distances

  def test_one_alert_per_camera(self):
    for kind, event in ((CameraKind.speed, EventNameSP.speedCameraAhead), (CameraKind.red_light, EventNameSP.redLightCameraAhead)):
      events, distances = self.drive_past(kind, CameraAlertMode.speed_and_red_light)
      assert events == [event]
      assert distances == sorted(distances, reverse=True) and distances[-1] < 2 * SPEED

  def test_mode(self):
    assert self.drive_past(CameraKind.speed, CameraAlertMode.off) == ([], [])
    assert self.drive_past(CameraKind.red_light, CameraAlertMode.speed) == ([], [])

  def test_notification_only(self):
    for event in (EventNameSP.speedCameraAhead, EventNameSP.redLightCameraAhead):
      assert list(EVENTS_SP[event]) == [ET.PERMANENT]
