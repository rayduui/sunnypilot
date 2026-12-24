"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import time

import raylib_nb as rl

from openpilot.common.qrcode import make_texture
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.phone_settings.link import get_token, lan_address, settings_url
from openpilot.system.ui.lib.application import FontWeight, TextAlignment, gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.wrap_text import wrap_text
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import gui_label

BG_COLOR = rl.Color(51, 51, 51, 255)
SUBTEXT_COLOR = rl.Color(170, 170, 170, 255)
ADDRESS_INTERVAL = 2  # seconds between checks of the network
MARGIN = 60
TITLE_SIZE = 65
TEXT_SIZE = 42
LINE_HEIGHT = 54
URL_SIZE = 28


class PhoneSettingsWidget(Widget):
  """The QR code of the settings page that phone_settingsd serves."""

  def __init__(self):
    super().__init__()
    self._url: str | None = None
    self._texture: rl.Texture | None = None
    self._last_check = -float("inf")

  def _update_state(self):
    if time.monotonic() - self._last_check < ADDRESS_INTERVAL:
      return
    self._last_check = time.monotonic()
    try:
      address = lan_address()
      url = settings_url(address, get_token()) if address is not None else None
      if url == self._url:
        return
      if self._texture is not None:
        rl.unload_texture(self._texture)
        self._texture = None
      self._url = None
      if url is not None:
        self._texture = make_texture(url)
        self._url = url
    except Exception:
      cloudlog.exception("failed to show the phone settings link")

  def _render(self, rect: rl.Rectangle):
    rl.draw_rectangle_rounded(rect, 0.025, 10, BG_COLOR)
    x, y, width = rect.x + MARGIN, rect.y + 45, rect.width - 2 * MARGIN
    gui_label(rl.Rectangle(x, y, width, 80), tr("Settings on your phone"), TITLE_SIZE, font_weight=FontWeight.BOLD)
    y += 100

    connected = self._url is not None and self._texture is not None
    text = tr("Scan with a phone on the same Wi-Fi. No internet needed.") if connected else \
           tr("Connect this device to Wi-Fi, or turn on its hotspot in the network settings, to change settings from your phone.")
    font = gui_app.font(FontWeight.NORMAL)
    for line in wrap_text(font, text, TEXT_SIZE, int(width)):
      rl.draw_text_ex(font, line, rl.Vector2(x, y), TEXT_SIZE, 0, rl.WHITE)
      y += LINE_HEIGHT
    if not connected:
      return

    y += 20
    size = min(width, rect.y + rect.height - y - 70)
    qr_rect = rl.Rectangle(rect.x + (rect.width - size) / 2, y, size, size)
    rl.draw_texture_pro(self._texture, rl.Rectangle(0, 0, self._texture.width, self._texture.height), qr_rect, rl.Vector2(0, 0), 0, rl.WHITE)
    gui_label(rl.Rectangle(x, y + size, width, 60), self._url, URL_SIZE, SUBTEXT_COLOR, alignment=TextAlignment.CENTER)
