"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.realtime import DT_MDL
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD
from openpilot.sunnypilot.selfdrive.controls.lib.accel_boost import AccelBoostMapGated


class FakeSM:
  def __init__(self, data):
    self.data = data

  def __getitem__(self, key):
    return self.data[key]


def make_sm(personality=log.LongitudinalPersonality.aggressive, v_ego=15.0,
            plan_speed=20.0, speed_limit_ms=None, speed_limit_valid=True):
  pos = SimpleNamespace(x=[0.0, plan_speed * 10.0], t=[0.0, 10.0])
  data = {
    'selfdriveState': SimpleNamespace(personality=personality),
    'carState': SimpleNamespace(vEgo=v_ego),
    'modelV2': SimpleNamespace(position=pos),
  }
  if speed_limit_ms is not None:
    data['liveMapDataSP'] = SimpleNamespace(speedLimitValid=speed_limit_valid, speedLimit=speed_limit_ms)
  return FakeSM(data)


def make_params(map_mode=False, min_speed=50, is_metric=False):
  params = MagicMock()
  params.get_bool.side_effect = lambda k: {
    'AccelBoostMapMode': map_mode,
    'IsMetric': is_metric,
  }.get(k, False)
  params.get.side_effect = lambda k, return_default=False: min_speed if k == 'AccelBoostMapMinSpeed' else None
  return params


class TestAccelBoostMapGated(unittest.TestCase):
  def test_map_mode_off_behaves_like_native(self):
    boost = AccelBoostMapGated(params=make_params(map_mode=False))
    sm = make_sm(speed_limit_ms=25.0 * CV.MPH_TO_MS)
    out = boost.update(sm, 1.0, 0.0)
    self.assertGreater(out, 1.0)

  def test_map_mode_gates_below_min_speed(self):
    boost = AccelBoostMapGated(params=make_params(map_mode=True, min_speed=50, is_metric=False))
    sm_slow = make_sm(speed_limit_ms=30.0 * CV.MPH_TO_MS)
    self.assertEqual(boost.update(sm_slow, 1.0, 0.0), 1.0)
    self.assertEqual(boost.bias_filter.x, 0.0)

    sm_fast = make_sm(speed_limit_ms=50.0 * CV.MPH_TO_MS)
    self.assertGreater(boost.update(sm_fast, 1.0, 0.0), 1.0)

  def test_map_mode_gates_missing_or_invalid_speed_limit(self):
    boost = AccelBoostMapGated(params=make_params(map_mode=True, min_speed=50, is_metric=False))
    self.assertEqual(boost.update(make_sm(speed_limit_ms=None), 1.0, 0.0), 1.0)
    self.assertEqual(boost.update(make_sm(speed_limit_ms=65.0 * CV.MPH_TO_MS, speed_limit_valid=False), 1.0, 0.0), 1.0)

  def test_map_mode_metric_units(self):
    boost = AccelBoostMapGated(params=make_params(map_mode=True, min_speed=80, is_metric=True))
    self.assertEqual(boost.update(make_sm(speed_limit_ms=70.0 * CV.KPH_TO_MS), 1.0, 0.0), 1.0)
    self.assertGreater(boost.update(make_sm(speed_limit_ms=80.0 * CV.KPH_TO_MS), 1.0, 0.0), 1.0)

  def test_map_mode_clears_bias_filter_on_transition(self):
    boost = AccelBoostMapGated(params=make_params(map_mode=True, min_speed=50, is_metric=False))
    sm_fast = make_sm(speed_limit_ms=65.0 * CV.MPH_TO_MS)
    for _ in range(20):
      boost.update(sm_fast, 0.5, 0.0)
    self.assertGreater(boost.bias_filter.x, 0.0)

    sm_slow = make_sm(speed_limit_ms=35.0 * CV.MPH_TO_MS)
    self.assertEqual(boost.update(sm_slow, 0.5, 0.0), 0.5)
    self.assertEqual(boost.bias_filter.x, 0.0)

  def test_live_param_toggle(self):
    state = {'map_mode': False}
    params = MagicMock()
    params.get_bool.side_effect = lambda k: state['map_mode'] if k == 'AccelBoostMapMode' else False
    params.get.side_effect = lambda k, return_default=False: 50
    boost = AccelBoostMapGated(params=params)
    sm = make_sm(speed_limit_ms=30.0 * CV.MPH_TO_MS)

    self.assertGreater(boost.update(sm, 1.0, 0.0), 1.0)

    state['map_mode'] = True
    boost.frame = int(PARAMS_UPDATE_PERIOD / DT_MDL) - 1
    self.assertEqual(boost.update(sm, 1.0, 0.0), 1.0)


if __name__ == '__main__':
  unittest.main()
