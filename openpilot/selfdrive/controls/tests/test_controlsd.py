from types import SimpleNamespace
from unittest.mock import MagicMock

from openpilot.cereal import log
from opendbc.car.structs import car
import openpilot.cereal.messaging as messaging
from openpilot.common.parameterized import parameterized
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.controlsd import Controls


class FakeSubMaster(dict):
  def __init__(self, override: bool):
    super().__init__({s: getattr(messaging.new_message(s), s) for s in
                      ('carState', 'carOutput', 'longitudinalPlan', 'selfdriveState', 'driverMonitoringState')})
    self['onroadEvents'] = [log.OnroadEvent.new_message(overrideLongitudinal=override)]
    self.valid = {'driverAssistance': False}
    self.logMonoTime = {'longitudinalPlan': 0, 'modelV2': 0}


class TestControlsd(OpenpilotTestCase):
  @parameterized.expand([
    # long_active, gas override event, expected
    (True, True, True),
    (True, False, False),
    (False, True, False),
    (False, False, False),
  ])
  def test_cruise_override(self, long_active, override, expected):
    CP = car.CarParams.new_message(steerControlType='angle', openpilotLongitudinalControl=True, pcmCruise=True)
    pid = SimpleNamespace(p=0., i=0., f=0.)
    controls = SimpleNamespace(CP=CP, CP_SP=SimpleNamespace(pcmCruiseSpeed=True), sm=FakeSubMaster(override), pm=MagicMock(),
                               calibrated_pose=None, curvature=0., desired_curvature=0., lat_active=False, steer_limited_by_safety=False,
                               LoC=SimpleNamespace(long_control_state='off', pid=pid))

    CC = car.CarControl.new_message(enabled=long_active, longActive=long_active)
    Controls.publish(controls, CC, log.ControlsState.LateralAngleState.new_message())
    self.assertEqual(CC.cruiseControl.override, expected)
