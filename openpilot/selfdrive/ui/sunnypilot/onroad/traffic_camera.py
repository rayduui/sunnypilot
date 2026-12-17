"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import raylib_nb as rl

from openpilot.cereal import custom
from openpilot.common.constants import CV
from openpilot.selfdrive.ui.onroad.hud_renderer import UI_CONFIG
from openpilot.selfdrive.ui.sunnypilot.onroad.speed_limit import Colors, SpeedLimitRenderer
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

CameraKind = custom.LiveMapDataSP.TrafficCamera.Kind

BOX_HEIGHT = 190
BOX_MARGIN = 30
TEXT_PADDING = 12


class TrafficCameraRenderer(Widget):
  """Box below the set speed with the next enforcement camera, its speed limit and the distance to it."""

  def __init__(self):
    super().__init__()
    self._visible = False
    self._red_light = False
    self._distance = 0.0
    self._speed_limit = 0
    self._speeding = False
    self._font_bold = gui_app.font(FontWeight.BOLD)
    self._font_demi = gui_app.font(FontWeight.SEMI_BOLD)

  def update(self) -> None:
    sm = ui_state.sm
    camera = sm["liveMapDataSP"].trafficCamera
    self._visible = ui_state.started and sm.alive["liveMapDataSP"] and camera.valid
    if not self._visible:
      return

    speed_conv = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    self._red_light = camera.kind == CameraKind.redLight
    self._distance = camera.distance
    self._speed_limit = round(camera.speedLimit * speed_conv)
    self._speeding = self._speed_limit > 0 and round(sm["carState"].vEgo * speed_conv) > self._speed_limit

  def _draw_text(self, font: rl.Font, text: str, size: int, center_x: float, center_y: float, color: rl.Color, max_width: float) -> None:
    measured = measure_text_cached(font, text, size)
    if measured.x > max_width:
      size = int(size * max_width / measured.x)
      measured = measure_text_cached(font, text, size)
    rl.draw_text_ex(font, text, rl.Vector2(center_x - measured.x / 2, center_y - measured.y / 2), size, 0, color)

  @staticmethod
  def _draw_camera(center_x: float, center_y: float, color: rl.Color) -> None:
    rl.draw_rectangle_rounded(rl.Rectangle(center_x - 42, center_y - 24, 58, 48), 0.3, 10, color)
    lens = [rl.Vector2(center_x + 42, center_y - 22), rl.Vector2(center_x + 16, center_y), rl.Vector2(center_x + 42, center_y + 22)]
    rl.draw_triangle_fan(lens, len(lens), color)

  def _render(self, rect: rl.Rectangle) -> None:
    if not self._visible:
      return

    width = UI_CONFIG.set_speed_width_metric if ui_state.is_metric else UI_CONFIG.set_speed_width_imperial
    box = rl.Rectangle(rect.x + 60 + (UI_CONFIG.set_speed_width_imperial - width) // 2,
                       rect.y + 45 + UI_CONFIG.set_speed_height + BOX_MARGIN, width, BOX_HEIGHT)
    rl.draw_rectangle_rounded(box, 0.35, 10, Colors.SUB_BG)
    rl.draw_rectangle_rounded_lines_ex(box, 0.35, 10, 6 if self._speeding else 3, Colors.RED if self._speeding else Colors.MUTCD_LINES)

    center_x = box.x + box.width / 2
    text_width = box.width - 2 * TEXT_PADDING
    self._draw_text(self._font_demi, tr("RED LIGHT") if self._red_light else tr("CAMERA"), 34, center_x, box.y + 32, Colors.GREY, text_width)
    if self._speed_limit > 0:
      self._draw_text(self._font_bold, str(self._speed_limit), 76, center_x, box.y + 93, Colors.RED if self._speeding else Colors.WHITE, text_width)
    else:
      self._draw_camera(center_x, box.y + 93, Colors.WHITE)
    self._draw_text(self._font_demi, SpeedLimitRenderer._format_dist(self._distance), 38, center_x, box.y + 156, Colors.WHITE, text_width)
