"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from enum import StrEnum

import numpy as np
import raylib_nb as rl

from openpilot.common.constants import CV
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import DISENGAGED, Sample
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached


class HudItem(StrEnum):
  SPEED = "speed"
  SET_SPEED = "set_speed"
  STATUS = "status"
  SIGNALS = "signals"
  ROAD = "road"
  TIME = "time"
  POSITION = "position"
  CAR = "car"


ALL_ITEMS = frozenset(HudItem)

# The look of the onroad UI: hud_renderer.py, augmented_road_view.py and road_name.py. Importing those starts to
# listen to all services, which the process that exports videos shouldn't. A test checks that the colors stay the same.
STATUS_COLORS = {
  "disengaged": rl.Color(0x12, 0x28, 0x39, 0xFF),
  "override": rl.Color(0x89, 0x92, 0x8D, 0xFF),
  "engaged": rl.Color(0x16, 0x7F, 0x40, 0xFF),
  "lat_only": rl.Color(0x00, 0xC8, 0xC8, 0xFF),
  "long_only": rl.Color(0x96, 0x1C, 0xA8, 0xFF),
}
MAX_ENGAGED_COLOR = rl.Color(128, 216, 166, 255)
MAX_DISENGAGED_COLOR = rl.Color(145, 155, 149, 255)
MAX_UNSET_COLOR = rl.Color(166, 166, 166, 255)
SET_SPEED_UNSET_COLOR = rl.Color(114, 114, 114, 255)
BOX_COLOR = rl.Color(0, 0, 0, 166)
BOX_BORDER_COLOR = rl.Color(255, 255, 255, 75)
HEADER_COLOR = rl.Color(0, 0, 0, 114)
UNIT_COLOR = rl.Color(255, 255, 255, 200)
ROAD_COLOR = rl.Color(0, 0, 0, 120)

DESIGN_HEIGHT = 1080  # of the onroad UI, which the sizes below are for
BORDER_SIZE = 24
STRIP_HEIGHT = 64
BLINK_PERIOD = 0.8  # seconds


def format_position(position: tuple[float, float]) -> str:
  latitude, longitude = position
  return f"{abs(latitude):.5f}° {'N' if latitude >= 0 else 'S'}  {abs(longitude):.5f}° {'E' if longitude >= 0 else 'W'}"


# the recordings are limited range, the screen is full range. For channel values -512 to 767, see color_curve in cameraview.py
LIMITED_RANGE = np.clip((np.arange(-512, 768) - 16) * 255 / 219, 0, 255).astype(np.uint8)


def draw_frame(frame: bytes, size: tuple[int, int], rect: rl.Rectangle, new: bool) -> None:
  """Draws an NV12 frame like the onroad UI's CameraView does. A texture of the same size takes several times as long."""
  width, height = size
  rl.cpu.target_raylib()
  rl.cpu.nv12(np.frombuffer(frame, np.uint8), width * height, width, width, height, rect, False, LIMITED_RANGE, 256, new)


class DriveHud:
  """Draws the info of a moment like the onroad UI does, with a strip at the bottom like the one of a dashcam."""

  def render(self, rect: rl.Rectangle, sample: Sample, seconds: float, is_metric: bool, car: str = "", items: frozenset[HudItem] = ALL_ITEMS) -> None:
    scale = min(rect.height / DESIGN_HEIGHT, rect.width / 1300)
    if items & {HudItem.SPEED, HudItem.SET_SPEED, HudItem.SIGNALS, HudItem.ROAD}:
      rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y), int(rect.width), int(300 * scale), HEADER_COLOR, rl.BLANK)
    self._draw_strip(rect, scale, sample, car, items)
    if HudItem.STATUS in items:
      self._draw_status(rect, scale, sample.status)
    if HudItem.SET_SPEED in items:
      self._draw_set_speed(rect, scale, sample, is_metric)
    if HudItem.SPEED in items and sample.speed is not None:
      self._draw_speed(rect, scale, sample.speed, is_metric)
    if HudItem.SIGNALS in items:
      self._draw_signals(rect, scale, sample, seconds)
    if HudItem.ROAD in items and sample.road:
      self._draw_road(rect, scale, sample.road)

  @staticmethod
  def _text(text: str, center_x: float, center_y: float, size: float, weight: FontWeight, color: rl.Color) -> None:
    font, font_size = gui_app.font(weight), max(1, round(size))
    text_size = measure_text_cached(font, text, font_size)
    rl.draw_text_ex(font, text, rl.Vector2(center_x - text_size.x / 2, center_y - text_size.y / 2), font_size, 0, color)

  @staticmethod
  def _draw_status(rect: rl.Rectangle, scale: float, status: str) -> None:
    size = max(3.0, BORDER_SIZE * scale)
    rl.draw_rectangle_lines_ex(rect, size, STATUS_COLORS.get(status, STATUS_COLORS[DISENGAGED]))

  def _draw_set_speed(self, rect: rl.Rectangle, scale: float, sample: Sample, is_metric: bool) -> None:
    width, height = (200 if is_metric else 172) * scale, 204 * scale
    box = rl.Rectangle(rect.x + 60 * scale, rect.y + 55 * scale, width, height)
    rl.draw_rectangle_rounded(box, 0.35, 10, BOX_COLOR)
    rl.draw_rectangle_rounded_lines_ex(box, 0.35, 10, max(1.0, 6 * scale), BOX_BORDER_COLOR)

    max_color, color, text = MAX_UNSET_COLOR, SET_SPEED_UNSET_COLOR, "–"
    if sample.set_speed is not None:
      max_color = MAX_ENGAGED_COLOR if sample.status == "engaged" else MAX_DISENGAGED_COLOR
      color, text = rl.WHITE, f"{sample.set_speed * (1 if is_metric else CV.KPH_TO_MPH):.0f}"
    center = box.x + width / 2
    self._text(tr("MAX"), center, box.y + 52 * scale, 40 * scale, FontWeight.SEMI_BOLD, max_color)
    self._text(text, center, box.y + 128 * scale, 90 * scale, FontWeight.BOLD, color)

  def _draw_speed(self, rect: rl.Rectangle, scale: float, speed: float, is_metric: bool) -> None:
    center = rect.x + rect.width / 2
    self._text(f"{speed * (CV.MS_TO_KPH if is_metric else CV.MS_TO_MPH):.0f}", center, rect.y + 180 * scale, 176 * scale, FontWeight.BOLD, rl.WHITE)
    self._text(tr("km/h") if is_metric else tr("mph"), center, rect.y + 290 * scale, 66 * scale, FontWeight.MEDIUM, UNIT_COLOR)

  @staticmethod
  def _draw_signals(rect: rl.Rectangle, scale: float, sample: Sample, seconds: float) -> None:
    if seconds % BLINK_PERIOD > BLINK_PERIOD * 0.6:
      return
    for shown, side in ((sample.left_blinker, -1), (sample.right_blinker, 1)):
      if not shown:
        continue
      texture = gui_app.texture("icons_mici/onroad/turn_signal_left.png", 120, 109, flip_x=side > 0)
      width, height = 120 * scale, 109 * scale
      target = rl.Rectangle(rect.x + rect.width / 2 + side * 270 * scale - width / 2, rect.y + 180 * scale - height / 2, width, height)
      rl.draw_texture_pro(texture, rl.Rectangle(0, 0, texture.width, texture.height), target, rl.Vector2(0, 0), 0, rl.WHITE)

  def _draw_road(self, rect: rl.Rectangle, scale: float, road: str) -> None:
    font, size = gui_app.font(FontWeight.SEMI_BOLD), max(1, round(46 * scale))
    max_width = rect.width - 600 * scale  # the set speed is next to it
    text = road
    while len(text) > 1 and measure_text_cached(font, text, size).x > max_width:
      text = text[:-2].rstrip() + "…"
    width = max(200 * scale, measure_text_cached(font, text, size).x + 40 * scale)
    box = rl.Rectangle(rect.x + (rect.width - width) / 2, rect.y + 28 * scale, width, 60 * scale)
    rl.draw_rectangle_rounded(box, 0.2, 10, ROAD_COLOR)
    self._text(text, box.x + width / 2, box.y + box.height / 2, size, FontWeight.SEMI_BOLD, UNIT_COLOR)

  @staticmethod
  def _draw_strip(rect: rl.Rectangle, scale: float, sample: Sample, car: str, items: frozenset[HudItem]) -> None:
    texts = []
    if HudItem.TIME in items and sample.time is not None:
      texts.append(f"{sample.time:%Y-%m-%d  %H:%M:%S}")
    if HudItem.POSITION in items and sample.position is not None:
      texts.append(format_position(sample.position))
    if HudItem.CAR in items and car:
      texts.append(car.replace("_", " "))
    if not texts:
      return

    border = max(3.0, BORDER_SIZE * scale) if HudItem.STATUS in items else 0.0
    height = STRIP_HEIGHT * scale
    strip = rl.Rectangle(rect.x + border, rect.y + rect.height - border - height, rect.width - 2 * border, height)
    rl.draw_rectangle_rec(strip, BOX_COLOR)

    # spread them out, and make them smaller if they don't fit
    font, size = gui_app.font(FontWeight.MEDIUM), 38 * scale
    padding = 24 * scale
    available = strip.width - padding * (len(texts) + 1)
    total = sum(measure_text_cached(font, text, max(1, round(size))).x for text in texts)
    font_size = max(1, int(size * min(1.0, available / total)))
    widths = [measure_text_cached(font, text, font_size) for text in texts]
    gap = (strip.width - 2 * padding - sum(w.x for w in widths)) / max(1, len(texts) - 1)
    x = strip.x + padding
    for text, text_size in zip(texts, widths, strict=True):
      rl.draw_text_ex(font, text, rl.Vector2(x, strip.y + (height - text_size.y) / 2), font_size, 0, rl.WHITE)
      x += text_size.x + gap
