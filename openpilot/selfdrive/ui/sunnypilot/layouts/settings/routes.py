"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import threading
from collections.abc import Callable

import raylib_nb as rl

from openpilot.common.realtime import drop_realtime
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import (
  CAMERA_FILES, SEGMENT_SECONDS, Route, Segment, camera_file, find_routes, format_clock, next_playable, segment_at_time,
)
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import PlayerError, PlayerState, Snapshot, VideoPlayer
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.system.ui.lib.application import FontWeight, MouseEvent, MousePos, TextAlignment, gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop, trn
from openpilot.system.ui.lib.scroll_panel import GuiScrollPanel
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.button import Button, ButtonStyle
from openpilot.system.ui.widgets.label import gui_label

CAMERA_NAMES = {
  "qcamera": tr_noop("Road"),
  "fcamera": tr_noop("Road HD"),
  "ecamera": tr_noop("Wide"),
  "dcamera": tr_noop("Driver"),
}
SKIP_SECONDS = 10
AWAKE_TIMEOUT = 60  # seconds the screen stays on for after the last frame played

SPACING = 20
BUTTON_HEIGHT = 100
BUTTON_FONT_SIZE = 45
ROW_HEIGHT = 160
ROW_SPACING = 15
SEEK_BAR_HEIGHT = 80

TEXT_COLOR = rl.WHITE
SUBTEXT_COLOR = rl.Color(160, 160, 160, 255)
ROW_COLOR = rl.Color(41, 41, 41, 255)
ROW_PRESSED_COLOR = rl.Color(59, 59, 59, 255)
RECORDING_COLOR = rl.Color(201, 34, 49, 255)
EXTERNAL_COLOR = rl.Color(70, 91, 234, 255)
TRACK_COLOR = rl.Color(90, 90, 90, 255)
GAP_COLOR = rl.Color(45, 45, 45, 255)
PLAYED_COLOR = rl.Color(70, 91, 234, 255)


class SeekBar(Widget):
  TRACK_HEIGHT = 16
  HANDLE_RADIUS = 20

  def __init__(self, on_seek: Callable[[float], None]):
    super().__init__()
    self._on_seek = on_seek
    self._drag_time: float | None = None
    self.route: Route | None = None
    self.camera = ""
    self.time = 0.0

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
      self._stop_playback()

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
    details = [format_clock(route.duration), trn("{} segment", "{} segments", count).format(count), cameras]
    rl.draw_text_ex(self._font_medium, f"{route.start_time:%Y-%m-%d  %H:%M}", rl.Vector2(rect.x + 40, rect.y + 20), 50, 0, TEXT_COLOR)
    rl.draw_text_ex(self._font, "  •  ".join(details), rl.Vector2(rect.x + 40, rect.y + 90), 38, 0, SUBTEXT_COLOR)

    right = rect.x + rect.width - 40
    for shown, text, color in ((route.recording, tr("Recording"), RECORDING_COLOR), (route.external, tr("External"), EXTERNAL_COLOR)):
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

  def _close_route(self):
    self._stop_playback()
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

    self._keep_awake(self._playing)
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
      rl.draw_texture_pro(self._texture, rl.Rectangle(0, 0, self._texture.width, self._texture.height),
                          rl.Rectangle(video_rect.x + (video_rect.width - width) / 2, video_rect.y + (video_rect.height - height) / 2, width, height),
                          rl.Vector2(0, 0), 0, rl.WHITE)

    # Seek bar, with room for the handle at the ends
    self._seek_bar.route = route
    self._seek_bar.camera = self._camera
    self._seek_bar.time = self._time
    self._seek_bar.render(rl.Rectangle(rect.x + SPACING, seek_y, rect.width - 2 * SPACING, SEEK_BAR_HEIGHT))

    # Controls
    x = rect.x
    for button, width in ((self._rewind_button, 180), (self._play_button, 260), (self._forward_button, 180)):
      button.render(rl.Rectangle(x, controls_y, width, BUTTON_HEIGHT))
      x += width + SPACING
    info = rl.Rectangle(x + SPACING, controls_y, rect.x + rect.width - x - SPACING, BUTTON_HEIGHT)
    gui_label(info, f"{route.start_time:%Y-%m-%d  %H:%M}", 45, SUBTEXT_COLOR)
    gui_label(info, f"{format_clock(self._seek_bar.shown_time)} / {format_clock(route.duration)}", 50, alignment=TextAlignment.RIGHT)

  def _render_message(self, rect: rl.Rectangle, text: str):
    gui_label(rect, text, 50, SUBTEXT_COLOR, alignment=TextAlignment.CENTER)

  def _render(self, rect: rl.Rectangle):
    if self._route is None:
      self._render_list(rect)
    else:
      self._render_player(rect, self._route)
