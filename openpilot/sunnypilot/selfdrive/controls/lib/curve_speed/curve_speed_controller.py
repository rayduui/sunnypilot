"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
import numpy as np

from openpilot.common.constants import ACCELERATION_DUE_TO_GRAVITY
from openpilot.common.realtime import DT_MDL

MAX_LAT_ACCEL = 2.8  # m/s^2 target lateral acceleration ceiling
LOOKAHEAD_TIME = 6.0  # s lookahead window for the predicted trajectory
MIN_SPEED = 1.0  # m/s minimum speed for curvature computation
MIN_CURVATURE = 1e-5  # 1/m below this is treated as straight
TRACKING_TAU = 1.0  # s proportional tracking time constant at/near the curve
MAX_DECEL = -1.5  # m/s^2 maximum deceleration commanded for curves
MAX_OFFSET_JERK = 1.0  # m/s^3 slew limit on the acceleration offset


class CurveSpeedSP:
  """
  Curve speed controller that rides curves at MAX_LAT_ACCEL (2.8 m/s^2,
  roll-compensated) instead of applying a fixed forced deceleration whenever
  predicted lateral acceleration exceeds the threshold.

  For each lookahead point in the model's predicted trajectory, path curvature
  is kappa = yaw_rate / v and the speed that produces MAX_LAT_ACCEL is:
    v_limit = sqrt(max(0, MAX_LAT_ACCEL + sign(kappa) * g * roll) / |kappa|)

  The required longitudinal acceleration ceiling to arrive at each point at
  v_limit is (v_limit^2 - v_0^2) / (2 * max(x, v_0 * TRACKING_TAU)). Taking the
  minimum across the lookahead window gives a smooth kinematic deceleration when
  approaching a tighter curve and settles to 0 m/s^2 once riding the limit.
  """

  def __init__(self, dt: float = DT_MDL):
    self.dt = dt
    self.accel_offset = 0.0
    self.v_target = math.inf
    self.a_curve = math.inf

  def reset(self) -> None:
    self.accel_offset = 0.0
    self.v_target = math.inf
    self.a_curve = math.inf

  def _compute_curve_accel_limit(self, model, roll: float) -> tuple[float, float]:
    times = model.position.t
    velocities = model.velocity.x
    yaw_rates = model.orientationRate.z
    if len(times) == 0 or len(velocities) == 0 or len(yaw_rates) == 0:
      return math.inf, math.inf

    v_now = float(velocities[0])
    if v_now < MIN_SPEED:
      return math.inf, math.inf

    positions_x = model.position.x
    has_x = len(positions_x) == len(times)
    roll_lat_accel = ACCELERATION_DUE_TO_GRAVITY * roll
    min_dist = v_now * TRACKING_TAU

    a_curve = math.inf
    v_limit_min = math.inf

    for i, (t, v, yaw_rate) in enumerate(zip(times, velocities, yaw_rates, strict=False)):
      if t >= LOOKAHEAD_TIME:
        break
      if v < MIN_SPEED:
        continue

      kappa = yaw_rate / v
      abs_kappa = abs(kappa)
      if abs_kappa < MIN_CURVATURE:
        continue

      # Roll-compensated lateral acceleration budget in the direction of the turn
      lat_accel_budget = MAX_LAT_ACCEL + (roll_lat_accel if kappa > 0.0 else -roll_lat_accel)
      v_limit = math.sqrt(max(0.0, lat_accel_budget) / abs_kappa)
      if v_limit < v_limit_min:
        v_limit_min = v_limit

      dist = float(positions_x[i]) if has_x else v_now * float(t)
      d_eff = max(dist, min_dist)
      a_req = (v_limit * v_limit - v_now * v_now) / (2.0 * d_eff)
      if a_req < a_curve:
        a_curve = a_req

    return v_limit_min, a_curve

  def update(self, model, roll: float) -> float:
    v_target, a_curve = self._compute_curve_accel_limit(model, roll)
    self.v_target = v_target
    self.a_curve = a_curve

    desired_accel = float(model.action.desiredAcceleration) if model is not None else 0.0
    if math.isfinite(a_curve):
      a_ceiling = max(a_curve, MAX_DECEL)
      target_offset = min(0.0, a_ceiling - desired_accel)
    else:
      target_offset = 0.0

    max_step = MAX_OFFSET_JERK * self.dt
    self.accel_offset = float(np.clip(target_offset, self.accel_offset - max_step, self.accel_offset + max_step))
    self.accel_offset = min(0.0, self.accel_offset)
    return self.accel_offset
