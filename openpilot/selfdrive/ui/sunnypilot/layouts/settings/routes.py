"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import raylib_nb as rl

from openpilot.common.constants import CV
from openpilot.common.qrcode import make_texture
from openpilot.common.realtime import drop_realtime
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import (
  CAMERA_FILES, CAMERA_NAMES, SEGMENT_SECONDS, Route, Segment,
  camera_file, find_routes, format_clock, format_size, next_playable, segment_at_time,
)
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.phone_export import ExportActivity, PhoneExport, lan_address
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import RouteInfo, RouteInfoLoader, to_datetime
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import CAMERA_FPS, PlayerError, PlayerState, Snapshot, VideoPlayer
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.system.ui.lib.application import FontWeight, MouseEvent, MousePos, TextAlignment, gui_app
from openpilot.system.ui.lib.multilang import tr, trn
from openpilot.system.ui.lib.scroll_panel import GuiScrollPanel
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.lib.wrap_text import wrap_text
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.label import gui_label

SKIP_SECONDS = 10
AWAKE_TIMEOUT = 60  # seconds the screen stays on for after the last frame played
EXPORT_IDLE_TIMEOUT = 300  # seconds without a phone doing anything until the screen may turn off, which ends the export
ADDRESS_INTERVAL = 2  # seconds between checks of the network

SPACING = 20
BUTTON_HEIGHT = 100
BUTTON_FONT_SIZE = 45
ROW_HEIGHT = 160
ROW_SPACING = 15
SEEK_BAR_HEIGHT = 80

# Info card, on top of the video
CARD_WIDTH = 700
CARD_MARGIN = 15
CARD_PADDING = 28
CARD_ROW_HEIGHT = 38
CARD_FONT_SIZE = 29
TILE_HEIGHT = 96
TILE_SPACING = 12
HUD_HEIGHT = 170

TEXT_COLOR = rl.WHITE
SUBTEXT_COLOR = rl.Color(160, 160, 160, 255)
ROW_COLOR = rl.Color(41, 41, 41, 255)
ROW_PRESSED_COLOR = rl.Color(59, 59, 59, 255)
RECORDING_COLOR = rl.Color(201, 34, 49, 255)
EXTERNAL_COLOR = rl.Color(70, 91, 234, 255)
BOOKMARK_COLOR = rl.Color(150, 110, 20, 255)
ENGAGED_COLOR = rl.Color(23, 134, 68, 255)
CARD_COLOR = rl.Color(12, 12, 12, 225)
TILE_COLOR = rl.Color(255, 255, 255, 22)
CARD_SUBTEXT_COLOR = rl.Color(185, 185, 185, 255)  # brighter, the video shines through
HUD_COLOR = rl.Color(0, 0, 0, 190)
TRACK_COLOR = rl.Color(90, 90, 90, 255)
GAP_COLOR = rl.Color(45, 45, 45, 255)
PLAYED_COLOR = rl.Color(70, 91, 234, 255)


def format_position(position: tuple[float, float]) -> str:
  return f"{position[0]:.5f}, {position[1]:.5f}"


def format_span(start: datetime, end: datetime | None) -> str:
  # the device doesn't know the local time zone, so always show which one it is
  text = f"{start:%Y-%m-%d %H:%M}"
  if end is not None:
    text += f" – {end:%H:%M}" if end.date() == start.date() else f" – {end:%m-%d %H:%M}"
  return f"{text} {start.astimezone().tzname()}"


class SeekBar(Widget):
  TRACK_HEIGHT = 16
  ENGAGED_HEIGHT = 6
  HANDLE_RADIUS = 20

  def __init__(self, on_seek: Callable[[float], None]):
    super().__init__()
    self._on_seek = on_seek
    self._drag_time: float | None = None
    self.route: Route | None = None
    self.camera = ""
    self.time = 0.0
    self.engaged_spans: list[tuple[int, int, int]] = []

  @property
  def shown_time(self) -> float:
    return self.time if self._drag_time is None else self._drag_time

  def reset(self):
    self._drag_time = None

  def _handle_mouse_event(self, mouse_event: MouseEvent) -> None:
    if self.route is None or (self._drag_time is None and not mouse_event.left_pressed):
      return
    fraction = (mouse_event.pos.x - self._rect.x) / self._rect.width
    self._drag_time = min(max(fraction, 0.0), 1.0) * self.route.duration
    if mouse_event.left_released:
      seconds, self._drag_time = self._drag_time, None
      self._on_seek(seconds)

  def _render(self, rect: rl.Rectangle):
    if self.route is None:
      return
    if not self.enabled:
      self._drag_time = None

    y = rect.y + (rect.height - self.TRACK_HEIGHT) / 2
    played = rect.width * min(self.shown_time / self.route.duration, 1.0)

    # the space between the segments marks where they start
    rl.draw_rectangle_rec(rl.Rectangle(rect.x, y, rect.width, self.TRACK_HEIGHT), GAP_COLOR)
    width = rect.width * SEGMENT_SECONDS / self.route.duration
    mark = 3 if width > 12 else 0
    for segment in self.route.segments:
      if segment.recording or self.camera not in segment.cameras:
        continue
      x = width * (segment.number - self.route.first)
      rl.draw_rectangle_rec(rl.Rectangle(rect.x + x, y, width - mark, self.TRACK_HEIGHT), TRACK_COLOR)
      if played > x:
        rl.draw_rectangle_rec(rl.Rectangle(rect.x + x, y, min(played - x, width - mark), self.TRACK_HEIGHT), PLAYED_COLOR)

    # a line below the track where it was engaged
    second = rect.width / self.route.duration
    for number, start, end in self.engaged_spans:
      x = width * (number - self.route.first) + second * start
      rl.draw_rectangle_rec(rl.Rectangle(rect.x + x, y + self.TRACK_HEIGHT + 6, max(2, second * (end - start)), self.ENGAGED_HEIGHT), ENGAGED_COLOR)

    radius = self.HANDLE_RADIUS * (1.3 if self._drag_time is not None else 1)
    rl.draw_circle(int(rect.x + played), int(rect.y + rect.height / 2), radius, rl.WHITE)


class RoutesLayout(Widget):
  def __init__(self):
    super().__init__()
    self._font = gui_app.font(FontWeight.NORMAL)
    self._font_medium = gui_app.font(FontWeight.MEDIUM)

    # Route list
    self._routes: list[Route] = []
    self._scan_thread: threading.Thread | None = None
    self._scan_failed = False
    self._scroll_panel = GuiScrollPanel()
    self._list_rect = rl.Rectangle(0, 0, 0, 0)
    self._pressed_row: int | None = None
    self._refresh_button = self._child(Button(lambda: tr("Refresh"), self._refresh, font_size=BUTTON_FONT_SIZE))
    self._refresh_button.set_enabled(lambda: not self._scanning)

    # Player
    self._player = VideoPlayer()
    self._texture: rl.Texture | None = None
    self._texture_frame = 0
    self._route: Route | None = None  # the list is shown without one
    self._segment: Segment | None = None
    self._camera = "qcamera"
    self._time = 0.0  # on the route's timeline
    self._playing = False  # what the user wants, the player can still be loading
    self._finished = False
    self._keeping_awake = False

    self._back_button = self._child(Button(lambda: tr("Back"), self._close_route, font_size=BUTTON_FONT_SIZE))
    self._camera_buttons: dict[str, Button] = {}
    for camera in CAMERA_FILES:
      button = Button(lambda c=camera: tr(CAMERA_NAMES[c]), lambda c=camera: self._set_camera(c), font_size=BUTTON_FONT_SIZE)
      button.set_enabled(lambda c=camera: self._can_play and self._route is not None and c in self._route.cameras)
      self._camera_buttons[camera] = self._child(button)
    self._play_button = self._child(Button(lambda: tr("Pause") if self._playing else tr("Play"), self._toggle_play,
                                           font_size=BUTTON_FONT_SIZE, button_style=ButtonStyle.PRIMARY))
    self._rewind_button = self._child(Button(f"-{SKIP_SECONDS}s", lambda: self._seek(self._time - SKIP_SECONDS), font_size=BUTTON_FONT_SIZE))
    self._forward_button = self._child(Button(f"+{SKIP_SECONDS}s", lambda: self._seek(self._time + SKIP_SECONDS), font_size=BUTTON_FONT_SIZE))
    self._seek_bar = self._child(SeekBar(self._seek))
    self._info = RouteInfoLoader()
    self._show_info = False
    self._info_button = self._child(Button(lambda: tr("Info"), self._toggle_info, font_size=BUTTON_FONT_SIZE))

    # Export to a phone
    self._sharing = False
    self._export: PhoneExport | None = None
    self._qr_texture: rl.Texture | None = None
    self._address_time = 0.0
    self._export_failed = False
    self._share_button = self._child(Button(lambda: tr("Send to phone"), self._open_share, font_size=BUTTON_FONT_SIZE))
    self._share_button.set_enabled(lambda: self._can_play and self._route is not None and bool(self._route.cameras))
    self._done_button = self._child(Button(lambda: tr("Done"), self._close_share, font_size=BUTTON_FONT_SIZE))

    for widget in (self._play_button, self._rewind_button, self._forward_button, self._seek_bar):
      widget.set_enabled(lambda: self._can_play)

    ui_state.add_offroad_transition_callback(self._on_offroad_transition)

  # *** lifecycle ***

  def show_event(self):
    super().show_event()
    self._refresh()

  def hide_event(self):
    super().hide_event()
    self._close_route()

  def _on_offroad_transition(self):
    if ui_state.started:
      self._close_share()
      self._stop_playback()
      self._info.cancel()
    elif self._route is not None:
      self._info.load(self._route)

  # *** route list ***

  @property
  def _scanning(self) -> bool:
    return self._scan_thread is not None and self._scan_thread.is_alive()

  def _refresh(self):
    if not self._scanning:
      self._scan_thread = threading.Thread(target=self._scan, daemon=True)
      self._scan_thread.start()

  def _scan(self):
    try:
      drop_realtime()
      self._routes = find_routes()
      self._scan_failed = False
    except Exception:
      cloudlog.exception("failed to list routes")
      self._scan_failed = True

  def _row_at(self, mouse_pos: MousePos) -> int | None:
    if self._route is not None or not rl.check_collision_point_rec(rl.Vector2(mouse_pos.x, mouse_pos.y), self._list_rect):
      return None
    row, y = divmod(mouse_pos.y - self._list_rect.y - self._scroll_panel.offset, ROW_HEIGHT + ROW_SPACING)
    return int(row) if 0 <= row < len(self._routes) and y < ROW_HEIGHT else None

  def _handle_mouse_press(self, mouse_pos: MousePos) -> None:
    self._pressed_row = self._row_at(mouse_pos)

  def _handle_mouse_release(self, mouse_pos: MousePos) -> None:
    # Only if the press was on the same row, the release of the back button also ends up here
    row, self._pressed_row = self._pressed_row, None
    if row is not None and row == self._row_at(mouse_pos) and self._scroll_panel.is_touch_valid():
      self._open_route(self._routes[row])

  def _render_list(self, rect: rl.Rectangle):
    header = rl.Rectangle(rect.x, rect.y, rect.width, BUTTON_HEIGHT)
    routes = self._routes
    gui_label(header, trn("{} drive", "{} drives", len(routes)).format(len(routes)), 60, font_weight=FontWeight.BOLD)
    self._refresh_button.render(rl.Rectangle(rect.x + rect.width - 300, rect.y, 300, BUTTON_HEIGHT))

    top = BUTTON_HEIGHT + SPACING
    self._list_rect = rl.Rectangle(rect.x, rect.y + top, rect.width, rect.height - top)
    if self._scan_failed:
      self._render_message(self._list_rect, tr("Failed to read the stored drives"))
      return
    if not routes:
      self._render_message(self._list_rect, tr("Loading drives...") if self._scanning else tr("No drives stored on this device"))
      return

    row_step = ROW_HEIGHT + ROW_SPACING
    offset = self._scroll_panel.update(self._list_rect, rl.Rectangle(0, 0, rect.width, len(routes) * row_step - ROW_SPACING))
    rl.begin_scissor_mode(int(self._list_rect.x), int(self._list_rect.y), int(self._list_rect.width), int(self._list_rect.height))
    first = max(0, int(-offset // row_step))
    for i in range(first, min(len(routes), first + int(self._list_rect.height // row_step) + 2)):
      self._render_row(rl.Rectangle(rect.x, self._list_rect.y + offset + i * row_step, rect.width, ROW_HEIGHT), routes[i],
                       i == self._pressed_row and self.is_pressed and self._scroll_panel.is_touch_valid())
    rl.end_scissor_mode()

  def _render_row(self, rect: rl.Rectangle, route: Route, pressed: bool):
    rl.draw_rectangle_rounded(rect, 0.15, 10, ROW_PRESSED_COLOR if pressed else ROW_COLOR)

    cameras = ", ".join(tr(CAMERA_NAMES[c]) for c in route.cameras) or tr("No video")
    count = len(route.segments)
    details = [format_clock(route.duration), trn("{} segment", "{} segments", count).format(count), format_size(route.size), cameras]
    rl.draw_text_ex(self._font_medium, f"{route.start_time:%Y-%m-%d  %H:%M}", rl.Vector2(rect.x + 40, rect.y + 20), 50, 0, TEXT_COLOR)
    rl.draw_text_ex(self._font, "  •  ".join(details), rl.Vector2(rect.x + 40, rect.y + 90), 38, 0, SUBTEXT_COLOR)

    right = rect.x + rect.width - 40
    labels = ((route.recording, tr("Recording"), RECORDING_COLOR), (route.external, tr("External"), EXTERNAL_COLOR),
              (route.bookmarks > 0, tr("Bookmarked"), BOOKMARK_COLOR))
    for shown, text, color in labels:
      if shown:
        size = measure_text_cached(self._font_medium, text, 34)
        label = rl.Rectangle(right - size.x - 40, rect.y + 22, size.x + 40, 56)
        rl.draw_rectangle_rounded(label, 0.5, 10, color)
        rl.draw_text_ex(self._font_medium, text, rl.Vector2(label.x + 20, label.y + (label.height - size.y) / 2), 34, 0, rl.WHITE)
        right = label.x - 15

  # *** player ***

  @property
  def _can_play(self) -> bool:
    return not ui_state.started

  def _open_route(self, route: Route):
    self._route = route
    self._camera = next(iter(route.cameras), "qcamera")  # lightest first
    self._time = 0.0
    self._playing = True
    self._seek(0.0)
    self._info.reset()
    if self._can_play:
      self._info.load(route)

  def _close_route(self):
    self._close_share()
    self._stop_playback()
    self._info.cancel()
    self._player.close()
    self._route = None
    self._segment = None
    self._unload_texture()

  def _stop_playback(self):
    self._playing = False
    self._player.stop()
    self._seek_bar.reset()
    self._keep_awake(False)

  def _set_camera(self, camera: str):
    if camera != self._camera:
      self._camera = camera
      self._seek(self._time)

  def _toggle_play(self):
    self._playing = not self._playing
    state = self._player.snapshot().state
    if self._playing and state == PlayerState.PAUSED:
      self._player.resume()
    elif not self._playing and state == PlayerState.PLAYING:
      self._player.pause()
    else:
      self._seek(0.0 if self._finished else self._time)

  def _seek(self, seconds: float):
    """Go to a time on the route's timeline, or to the next video after it. Stays paused if it was."""
    if self._route is None or not self._can_play:
      self._playing = False
      return

    self._time = min(max(seconds, 0.0), self._route.duration - 1)
    segment = segment_at_time(self._route, self._time)
    playable = next_playable(self._route, self._route.first + int(self._time // SEGMENT_SECONDS), self._camera)
    if playable is None:
      self._finish()
    else:
      self._start(playable, self._time % SEGMENT_SECONDS if playable is segment else 0.0)

  def _start(self, segment: Segment, position: float):
    path = camera_file(segment, self._camera)
    if self._route is None or path is None:
      return
    self._segment = segment
    self._finished = False
    self._time = self._route.time_of(segment) + position
    self._player.start(path, position, paused=not self._playing)

  def _finish(self):
    self._playing = False
    self._finished = True
    self._segment = None
    self._player.stop()

  def _update_state(self):
    if self._route is None:
      return
    if not self._can_play and (self._playing or self._segment is not None):
      self._stop_playback()
      self._segment = None

    snapshot = self._player.snapshot()
    if self._segment is not None:
      if snapshot.state in (PlayerState.PLAYING, PlayerState.PAUSED):
        self._time = self._route.time_of(self._segment) + min(snapshot.position, SEGMENT_SECONDS)
      elif snapshot.state == PlayerState.ENDED and self._playing:
        following = next_playable(self._route, self._segment.number + 1, self._camera)
        if following is not None:
          self._start(following, 0.0)
        else:
          self._playing = False
          self._finished = True
      elif snapshot.state == PlayerState.ERROR:
        self._playing = False

    if self._sharing:
      self._update_share()
    self._keep_awake(self._playing or (self._export is not None and self._export.idle_seconds < EXPORT_IDLE_TIMEOUT))
    self._update_texture(snapshot)

  def _keep_awake(self, awake: bool):
    # watching doesn't count as interaction, so push the timeout back while playing
    if awake:
      device.set_override_interactive_timeout(AWAKE_TIMEOUT)
    elif self._keeping_awake:
      device.set_override_interactive_timeout(None)
    self._keeping_awake = awake

  def _update_texture(self, snapshot: Snapshot):
    if snapshot.frame is None:
      self._unload_texture()
      return
    if snapshot.frame_id == self._texture_frame and self._texture is not None:
      return
    width, height = snapshot.size
    if self._texture is None or (self._texture.width, self._texture.height) != (width, height):
      self._unload_texture()
      self._texture = rl.load_texture_from_image(rl.Image(None, width, height, 1, rl.PixelFormat.PIXELFORMAT_UNCOMPRESSED_R8G8B8A8))
      rl.set_texture_filter(self._texture, rl.TextureFilter.TEXTURE_FILTER_BILINEAR)
    rl.update_texture(self._texture, snapshot.frame)
    self._texture_frame = snapshot.frame_id

  def _unload_texture(self):
    if self._texture is not None:
      rl.unload_texture(self._texture)
      self._texture = None

  # *** info ***

  def _toggle_info(self):
    self._show_info = not self._show_info

  @staticmethod
  def _speed(speed: float) -> tuple[str, str]:
    return (f"{speed * CV.MS_TO_KPH:.0f}", "km/h") if ui_state.is_metric else (f"{speed * CV.MS_TO_MPH:.0f}", "mph")

  def _info_tiles(self, info: RouteInfo) -> list[tuple[str, str, str]]:
    """The title, value and unit of the numbers that matter most. They need all of the logs."""
    ready = info.complete and bool(info.segments)
    distance = (f"{info.distance / 1000:.1f}", "km") if ui_state.is_metric else (f"{info.distance / 1000 * CV.KPH_TO_MPH:.1f}", "mi")
    tiles = ((tr("Distance"), *distance), (tr("Engaged"), f"{info.engaged_fraction * 100:.0f}", "%"),
             (tr("Average speed"), *self._speed(info.average_speed)), (tr("Top speed"), *self._speed(info.max_speed)))
    return [(title, value, unit) if ready else (title, "–", "") for title, value, unit in tiles]

  def _info_rows(self, route: Route, info: RouteInfo) -> list[tuple[str, str]]:
    video = format_size(route.camera_size(self._camera))
    path = camera_file(self._segment, self._camera) if self._segment is not None else None
    resolution = self._player.source_size(path) if path is not None else None
    if resolution is not None:
      video = f"{resolution[0]}×{resolution[1]}, {CAMERA_FPS} fps, {video}"

    rows = [
      (tr("Car"), info.car.replace("_", " ")),
      (tr("Start"), format_position(info.first_position) if info.first_position is not None else ""),
      (tr("End"), format_position(info.last_position) if info.last_position is not None and info.complete else ""),
      (tr("Software"), info.software),
      (tr("Device"), info.device),
      (tr(CAMERA_NAMES[self._camera]), video),
      (tr("All files"), format_size(route.size) + (f", {tr('External')}" if route.external else "")),
      (tr("Name"), route.name),
    ]
    return [(title, value) for title, value in rows if value]

  def _info_status(self, route: Route, info: RouteInfo) -> str:
    if not info.complete:
      return tr("Reading logs... {}/{}").format(len(info.segments), len(route.segments)) if self._can_play else tr("Available offroad")
    parts = [format_clock(info.length or route.duration), trn("{} segment", "{} segments", len(route.segments)).format(len(route.segments))]
    if route.missing:
      parts.append(tr("{} missing").format(route.missing))
    if route.bookmarks:
      parts.append(tr("{} bookmarked").format(route.bookmarks))
    if not info.segments:
      parts.append(tr("No logs stored"))
    return "  •  ".join(parts)

  def _render_card(self, rect: rl.Rectangle, route: Route):
    info = self._info.info
    rl.draw_rectangle_rounded(rect, 0.05, 10, CARD_COLOR)
    x, width = rect.x + CARD_PADDING, rect.width - 2 * CARD_PADDING
    y = rect.y + 18

    # When, and for how long
    start = info.start or route.start_time.astimezone()
    gui_label(rl.Rectangle(x, y, width, 46), format_span(start, info.end if info.complete else None), 38, font_weight=FontWeight.BOLD)
    gui_label(rl.Rectangle(x, y + 46, width, 38), self._info_status(route, info), 31, CARD_SUBTEXT_COLOR)
    y += 98

    tile_width = (width - TILE_SPACING) / 2
    for i, (title, value, unit) in enumerate(self._info_tiles(info)):
      tile = rl.Rectangle(x + i % 2 * (tile_width + TILE_SPACING), y + i // 2 * (TILE_HEIGHT + TILE_SPACING), tile_width, TILE_HEIGHT)
      rl.draw_rectangle_rounded(tile, 0.2, 10, TILE_COLOR)
      gui_label(rl.Rectangle(tile.x + 18, tile.y + 6, tile.width - 36, 32), title, 25, CARD_SUBTEXT_COLOR)
      self._draw_value(tile.x + 18, tile.y + 34, value, unit, 50, 28)
    y += 2 * TILE_HEIGHT + TILE_SPACING + 16

    title_width = 150
    for title, value in self._info_rows(route, info):
      if y + CARD_ROW_HEIGHT > rect.y + rect.height:
        break
      gui_label(rl.Rectangle(x, y, title_width - 10, CARD_ROW_HEIGHT), title, CARD_FONT_SIZE, CARD_SUBTEXT_COLOR)
      gui_label(rl.Rectangle(x + title_width, y, width - title_width, CARD_ROW_HEIGHT), value, CARD_FONT_SIZE)
      y += CARD_ROW_HEIGHT

  def _draw_value(self, x: float, y: float, value: str, unit: str, size: int, unit_size: int) -> float:
    """A number with a smaller unit on the same baseline. Returns where it ends."""
    bold = gui_app.font(FontWeight.BOLD)
    value_size = measure_text_cached(bold, value, size)
    unit_text = measure_text_cached(self._font_medium, unit, unit_size)
    rl.draw_text_ex(bold, value, rl.Vector2(x, y), size, 0, rl.WHITE)
    x += value_size.x + 8
    rl.draw_text_ex(self._font_medium, unit, rl.Vector2(x, y + (value_size.y - unit_text.y) * 0.8), unit_size, 0, CARD_SUBTEXT_COLOR)
    return x + unit_text.x

  def _render_hud(self, frame: rl.Rectangle):
    """The speed, the time of day and whether it was engaged, at the time of the frame."""
    if self._segment is None or self._route is None:
      return
    seconds = self._time - self._route.time_of(self._segment)
    speed, engaged = self._info.info.at(self._segment.number, seconds)
    if speed is None:
      return

    bottom = frame.y + frame.height
    rl.draw_rectangle_gradient_v(int(frame.x), int(bottom - HUD_HEIGHT), int(frame.width), HUD_HEIGHT, rl.BLANK, HUD_COLOR)
    x = self._draw_value(frame.x + 30, bottom - 112, *self._speed(speed), 88, 36) + 30

    if engaged:
      text = tr("Engaged")
      size = measure_text_cached(self._font_medium, text, 32)
      pill = rl.Rectangle(x, bottom - 78, size.x + 40, 50)
      rl.draw_rectangle_rounded(pill, 1.0, 10, ENGAGED_COLOR)
      rl.draw_text_ex(self._font_medium, text, rl.Vector2(pill.x + 20, pill.y + (pill.height - size.y) / 2), 32, 0, rl.WHITE)

    # the card covers the right side
    start = self._segment_start(self._segment.number)
    if start is not None and not self._show_info:
      gui_label(rl.Rectangle(frame.x + frame.width - 330, bottom - 78, 300, 50), f"{start + timedelta(seconds=seconds):%H:%M:%S}", 40,
                font_weight=FontWeight.MEDIUM, alignment=TextAlignment.RIGHT)

  # *** export to a phone ***

  def _open_share(self):
    if self._playing:
      self._toggle_play()
    self._sharing = True
    self._address_time = 0.0

  def _close_share(self):
    self._sharing = False
    self._stop_export()

  def _stop_export(self):
    if self._export is not None:
      self._export.stop()
      self._export = None
    if self._qr_texture is not None:
      rl.unload_texture(self._qr_texture)
      self._qr_texture = None

  def _update_share(self):
    """Start once there's a network, and again if the address changes."""
    if self._route is None or time.monotonic() - self._address_time < ADDRESS_INTERVAL:
      return
    self._address_time = time.monotonic()
    address = lan_address()
    if self._export is not None and self._export.address == address:
      return
    self._stop_export()
    self._export_failed = False
    if address is None:
      return

    info = self._info.info
    current = segment_at_time(self._route, self._time)
    description = [format_clock(self._route.duration), info.car]
    try:
      self._export = PhoneExport(self._route, current.number if current is not None else None, address,
                                 start=info.start, start_of=self._segment_start, description="  •  ".join(d for d in description if d))
      self._qr_texture = make_texture(self._export.url)
    except Exception:
      cloudlog.exception("failed to start the export to a phone")
      self._stop_export()
      self._export_failed = True

  def _segment_start(self, number: int) -> datetime | None:
    segment = self._info.info.segments.get(number)
    return to_datetime(segment.start) if segment is not None else None

  def _render_share(self, rect: rl.Rectangle):
    self._done_button.render(rl.Rectangle(rect.x, rect.y, 240, BUTTON_HEIGHT))
    if not self._sharing:
      return
    gui_label(rl.Rectangle(rect.x + 240 + 2 * SPACING, rect.y, rect.width - 240 - 2 * SPACING, BUTTON_HEIGHT),
              tr("Send to phone"), 60, font_weight=FontWeight.BOLD)

    top = rect.y + BUTTON_HEIGHT + 2 * SPACING
    content = rl.Rectangle(rect.x, top, rect.width, rect.y + rect.height - top)
    export, texture = self._export, self._qr_texture
    if export is None or texture is None:
      message = tr("Failed to start, trying again...") if self._export_failed else tr("Connect the device to Wi-Fi to send videos to your phone")
      self._render_message(content, message)
      return

    qr_size = min(content.height - 60, content.width * 0.5)
    qr_rect = rl.Rectangle(content.x + content.width - qr_size, content.y, qr_size, qr_size)
    rl.draw_texture_pro(texture, rl.Rectangle(0, 0, texture.width, texture.height), qr_rect, rl.Vector2(0, 0), 0, rl.WHITE)
    gui_label(rl.Rectangle(qr_rect.x, qr_rect.y + qr_size, qr_size, 60), export.url, 28, SUBTEXT_COLOR, alignment=TextAlignment.CENTER)

    width = int(content.width - qr_size - 60)
    y = content.y
    steps = [
      tr("Connect your phone to the same Wi-Fi as this device"),
      tr("Scan the QR code with the camera of your phone"),
      tr("Tap a video to download it, and keep this screen open until it's done"),
    ]
    for i, step in enumerate(steps):
      lines = wrap_text(self._font, f"{i + 1}.  {step}", 48, width)
      for line in lines:
        rl.draw_text_ex(self._font, line, rl.Vector2(content.x, y), 48, 0, TEXT_COLOR)
        y += 60
      y += 30
    status = {
      ExportActivity.WAITING: tr("Waiting for your phone..."),
      ExportActivity.CONNECTED: tr("Phone connected"),
      ExportActivity.PREPARING: tr("Preparing the video..."),
      ExportActivity.SENDING: tr("Sending the video..."),
    }[export.activity]
    gui_label(rl.Rectangle(content.x, qr_rect.y + qr_size - 70, width, 70), status, 48, SUBTEXT_COLOR, font_weight=FontWeight.MEDIUM)

  # *** player view ***

  def _player_message(self, snapshot: Snapshot) -> str | None:
    if not self._can_play:
      return tr("Playback is available offroad")
    if snapshot.state == PlayerState.ERROR:
      return tr("ffmpeg is missing on this device, so videos can't be played") if snapshot.error == PlayerError.NO_FFMPEG else tr("Failed to play this video")
    if self._segment is None and self._finished:
      return tr("No more video from this camera")
    if self._texture is None:
      return tr("Loading video...") if snapshot.state == PlayerState.LOADING else tr("Press play to start")
    return None

  def _render_player(self, rect: rl.Rectangle, route: Route):
    # Top row: back and cameras
    self._back_button.render(rl.Rectangle(rect.x, rect.y, 240, BUTTON_HEIGHT))
    x = rect.x + rect.width
    for camera, button in reversed(self._camera_buttons.items()):
      x -= 250
      button.set_button_style(ButtonStyle.PRIMARY if camera == self._camera else ButtonStyle.NORMAL)
      button.render(rl.Rectangle(x, rect.y, 250, BUTTON_HEIGHT))
      x -= SPACING
    # A button can close the route
    if self._route is None:
      return

    # Video
    controls_y = rect.y + rect.height - BUTTON_HEIGHT
    seek_y = controls_y - SEEK_BAR_HEIGHT - SPACING / 2
    video_y = rect.y + BUTTON_HEIGHT + SPACING
    video_rect = rl.Rectangle(rect.x, video_y, rect.width, seek_y - SPACING / 2 - video_y)
    rl.draw_rectangle_rec(video_rect, rl.BLACK)
    message = self._player_message(self._player.snapshot())
    if message is not None:
      self._render_message(video_rect, message)
    elif self._texture is not None:
      scale = min(video_rect.width / self._texture.width, video_rect.height / self._texture.height)
      width, height = self._texture.width * scale, self._texture.height * scale
      # to the left with the card open, so it covers less
      x = video_rect.x + (0 if self._show_info else (video_rect.width - width) / 2)
      frame_rect = rl.Rectangle(x, video_rect.y + (video_rect.height - height) / 2, width, height)
      rl.draw_texture_pro(self._texture, rl.Rectangle(0, 0, self._texture.width, self._texture.height), frame_rect, rl.Vector2(0, 0), 0, rl.WHITE)
      self._render_hud(frame_rect)
    if self._show_info:
      self._render_card(rl.Rectangle(video_rect.x + video_rect.width - CARD_WIDTH - CARD_MARGIN, video_rect.y + CARD_MARGIN,
                                     CARD_WIDTH, video_rect.height - 2 * CARD_MARGIN), route)

    # Seek bar, with room for the handle at the ends
    self._seek_bar.route = route
    self._seek_bar.camera = self._camera
    self._seek_bar.time = self._time
    self._seek_bar.engaged_spans = self._info.info.engaged_spans
    self._seek_bar.render(rl.Rectangle(rect.x + SPACING, seek_y, rect.width - 2 * SPACING, SEEK_BAR_HEIGHT))

    # Controls
    x = rect.x
    for button, width in ((self._rewind_button, 150), (self._play_button, 210), (self._forward_button, 150)):
      button.render(rl.Rectangle(x, controls_y, width, BUTTON_HEIGHT))
      x += width + SPACING
    right = rect.x + rect.width
    self._info_button.set_button_style(ButtonStyle.PRIMARY if self._show_info else ButtonStyle.NORMAL)
    for button, width in ((self._share_button, 360), (self._info_button, 150)):
      right -= width
      button.render(rl.Rectangle(right, controls_y, width, BUTTON_HEIGHT))
      right -= SPACING
    gui_label(rl.Rectangle(x, controls_y, right - x, BUTTON_HEIGHT),
              f"{format_clock(self._seek_bar.shown_time)} / {format_clock(route.duration)}", 45, alignment=TextAlignment.CENTER)

  def _render_message(self, rect: rl.Rectangle, text: str):
    gui_label(rect, text, 50, SUBTEXT_COLOR, alignment=TextAlignment.CENTER)

  def _render(self, rect: rl.Rectangle):
    if self._route is None:
      self._render_list(rect)
    elif self._sharing:
      self._render_share(rect)
    else:
      self._render_player(rect, self._route)
