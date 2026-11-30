"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD, get_sanitize_int_param


class AccelBoostMapGated(AccelBoost):
  def __init__(self, dt=DT_MDL, params=None):
    super().__init__(dt=dt)
    self.params = params or Params()
    self.frame = -1
    self.map_mode = bool(self.params.get_bool("AccelBoostMapMode"))
    self.map_min_speed = get_sanitize_int_param("AccelBoostMapMinSpeed", 20, 120, self.params)
    self.is_metric = bool(self.params.get_bool("IsMetric"))

  def update_params(self) -> None:
    self.frame += 1
    if self.frame % int(PARAMS_UPDATE_PERIOD / DT_MDL) != 0:
      return
    self.map_mode = bool(self.params.get_bool("AccelBoostMapMode"))
    self.map_min_speed = get_sanitize_int_param("AccelBoostMapMinSpeed", 20, 120, self.params)
    self.is_metric = bool(self.params.get_bool("IsMetric"))

  def _map_allows_boost(self, sm) -> bool:
    map_data = None
    if hasattr(sm, "data") and "liveMapDataSP" in sm.data:
      map_data = sm["liveMapDataSP"]
    elif hasattr(sm, "__getitem__"):
      try:
        map_data = sm["liveMapDataSP"]
      except (KeyError, IndexError, TypeError):
        map_data = None

    speed_limit_valid = (map_data is not None and
                         getattr(map_data, "speedLimitValid", False) and
                         getattr(map_data, "speedLimit", 0.0) > 0.0)
    if not speed_limit_valid:
      return False

    speed_conv = CV.MS_TO_KPH if self.is_metric else CV.MS_TO_MPH
    speed_limit_user = round(map_data.speedLimit * speed_conv)
    return speed_limit_user >= self.map_min_speed

  def update(self, sm, output_a_target_e2e, curve_offset):
    self.update_params()
    if self.map_mode and not self._map_allows_boost(sm):
      self.bias_filter.x = 0.0
      return output_a_target_e2e
    return super().update(sm, output_a_target_e2e, curve_offset)
