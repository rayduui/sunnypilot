"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
from types import SimpleNamespace

from openpilot.common.constants import ACCELERATION_DUE_TO_GRAVITY
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase

from openpilot.sunnypilot.selfdrive.controls.lib.curve_speed.curve_speed_controller import (
  CurveSpeedSP,
  MAX_DECEL,
  MAX_LAT_ACCEL,
  MAX_OFFSET_JERK,
)


def _make_model(times, velocities, yaw_rates, desired_accel=0.0, positions_x=None):
  if positions_x is None:
    positions_x = [v * t for v, t in zip(velocities, times, strict=True)]
  return SimpleNamespace(
    position=SimpleNamespace(t=times, x=positions_x),
    velocity=SimpleNamespace(x=velocities),
    orientationRate=SimpleNamespace(z=yaw_rates),
    action=SimpleNamespace(desiredAcceleration=desired_accel),
  )


class TestCurveSpeedSP(OpenpilotTestCase):
  def test_straight_road_returns_zero(self):
    cs = CurveSpeedSP(DT_MDL)
    times = [0.0, 1.0, 2.0, 4.0]
    model = _make_model(times, [20.0] * 4, [0.0] * 4, desired_accel=0.5)
    self.assertEqual(cs.update(model, 0.0), 0.0)

  def test_empty_or_standstill_returns_zero(self):
    cs = CurveSpeedSP(DT_MDL)
    empty = _make_model([], [], [], desired_accel=0.0)
    self.assertEqual(cs.update(empty, 0.0), 0.0)
    standstill = _make_model([0.0, 1.0], [0.0, 0.0], [0.1, 0.1], desired_accel=0.5)
    self.assertEqual(cs.update(standstill, 0.0), 0.0)

  def test_rides_at_limit_without_forced_decel(self):
    # Constant curve where v = 20 m/s produces exactly MAX_LAT_ACCEL (2.8 m/s^2)
    cs = CurveSpeedSP(dt=1.0)
    v = 20.0
    kappa = MAX_LAT_ACCEL / (v * v)
    yaw_rate = v * kappa
    times = [0.0, 1.0, 2.0, 4.0]

    # When e2e wants to accelerate (+0.4), CurveSpeedSP caps net accel to 0.0 (offset = -0.4)
    model_accel = _make_model(times, [v] * 4, [yaw_rate] * 4, desired_accel=0.4)
    offset = cs.update(model_accel, 0.0)
    self.assertAlmostEqual(offset, -0.4, places=5)
    self.assertAlmostEqual(0.4 + offset, 0.0, places=5)

    # When e2e already holds speed (0.0), no forced decel is applied
    cs.reset()
    model_hold = _make_model(times, [v] * 4, [yaw_rate] * 4, desired_accel=0.0)
    self.assertAlmostEqual(cs.update(model_hold, 0.0), 0.0, places=5)

    # When e2e wants to decelerate (-0.3), CurveSpeedSP does not interfere (offset = 0.0)
    cs.reset()
    model_decel = _make_model(times, [v] * 4, [yaw_rate] * 4, desired_accel=-0.3)
    self.assertAlmostEqual(cs.update(model_decel, 0.0), 0.0, places=5)

  def test_approaching_tighter_curve_computes_kinematic_decel(self):
    # Straight now, then tight curve at x = 100 m (t = 4 s) with v_limit = 20 m/s while v_now = 25 m/s
    # Required decel: (20^2 - 25^2) / (2 * 100) = -225 / 200 = -1.125 m/s^2
    cs = CurveSpeedSP(dt=2.0)  # large dt so jerk limit doesn't clamp in a single step
    v_now = 25.0
    v_limit = 20.0
    kappa_apex = MAX_LAT_ACCEL / (v_limit * v_limit)
    model = _make_model(
      times=[0.0, 2.0, 4.0],
      velocities=[v_now, v_now, v_now],
      yaw_rates=[0.0, 0.0, v_now * kappa_apex],
      desired_accel=0.0,
      positions_x=[0.0, 50.0, 100.0],
    )
    offset = cs.update(model, 0.0)
    self.assertAlmostEqual(offset, -1.125, places=4)

  def test_decel_clamped_to_max_decel(self):
    cs = CurveSpeedSP(dt=10.0)
    v_now = 30.0
    kappa_tight = MAX_LAT_ACCEL / (10.0 * 10.0)
    model = _make_model(
      times=[0.0, 1.0],
      velocities=[v_now, v_now],
      yaw_rates=[v_now * kappa_tight, v_now * kappa_tight],
      desired_accel=0.0,
    )
    offset = cs.update(model, 0.0)
    self.assertAlmostEqual(offset, MAX_DECEL, places=5)

  def test_roll_compensation_banked_vs_off_camber(self):
    v = 20.0
    kappa = MAX_LAT_ACCEL / (v * v)  # positive = left turn
    roll = 0.05  # positive roll = banked inward for left turn, off-camber for right turn

    # Banked left turn: v_limit > 20 m/s
    cs_banked = CurveSpeedSP(dt=1.0)
    model_left = _make_model([0.0, 2.0], [v, v], [v * kappa, v * kappa], desired_accel=0.0)
    cs_banked.update(model_left, roll)
    expected_banked = math.sqrt((MAX_LAT_ACCEL + ACCELERATION_DUE_TO_GRAVITY * roll) / kappa)
    self.assertAlmostEqual(cs_banked.v_target, expected_banked, places=4)
    self.assertGreater(cs_banked.v_target, v)

    # Off-camber left turn (negative roll): v_limit < 20 m/s
    cs_off_camber_left = CurveSpeedSP(dt=1.0)
    cs_off_camber_left.update(model_left, -roll)
    expected_off_camber = math.sqrt((MAX_LAT_ACCEL - ACCELERATION_DUE_TO_GRAVITY * roll) / kappa)
    self.assertAlmostEqual(cs_off_camber_left.v_target, expected_off_camber, places=4)
    self.assertLess(cs_off_camber_left.v_target, v)

    # Banked right turn (negative kappa, negative roll): v_limit > 20 m/s
    cs_banked_right = CurveSpeedSP(dt=1.0)
    model_right = _make_model([0.0, 2.0], [v, v], [-v * kappa, -v * kappa], desired_accel=0.0)
    cs_banked_right.update(model_right, -roll)
    self.assertAlmostEqual(cs_banked_right.v_target, expected_banked, places=4)

    # Off-camber right turn (negative kappa, positive roll): v_limit < 20 m/s
    cs_off_camber_right = CurveSpeedSP(dt=1.0)
    cs_off_camber_right.update(model_right, roll)
    self.assertAlmostEqual(cs_off_camber_right.v_target, expected_off_camber, places=4)

  def test_jerk_slew_limit_and_reset(self):
    cs = CurveSpeedSP(dt=DT_MDL)
    v_now = 25.0
    kappa = MAX_LAT_ACCEL / (15.0 * 15.0)
    model = _make_model([0.0, 2.0], [v_now, v_now], [v_now * kappa, v_now * kappa], desired_accel=0.0)
    first_offset = cs.update(model, 0.0)
    self.assertAlmostEqual(first_offset, -MAX_OFFSET_JERK * DT_MDL, places=6)

    cs.reset()
    self.assertEqual(cs.accel_offset, 0.0)
    self.assertEqual(cs.v_target, math.inf)
