"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.cereal import messaging, custom
from openpilot.sunnypilot.selfdrive.selfdrived.events import EventsSP

EventNameSP = custom.OnroadEventSP.EventName
CameraKind = custom.LiveMapDataSP.TrafficCamera.Kind


class CameraAlert:
  """Adds one event per announced traffic camera. A notification only, it has no effect on the plan."""

  def __init__(self):
    self.announce_count = 0

  def update(self, sm: messaging.SubMaster, events_sp: EventsSP) -> None:
    camera = sm['liveMapDataSP'].trafficCamera
    if camera.announceCount == self.announce_count:
      return

    self.announce_count = camera.announceCount
    if camera.valid:
      events_sp.add(EventNameSP.redLightCameraAhead if camera.kind == CameraKind.redLight else EventNameSP.speedCameraAhead)
