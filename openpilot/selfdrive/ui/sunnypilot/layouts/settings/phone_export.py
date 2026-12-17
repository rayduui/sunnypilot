"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import html
import json
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import (
  CAMERA_NAMES, SEGMENT_SECONDS, Route, Segment, camera_file, format_clock, format_size,
)
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import CAMERA_FPS, leave_ui_core
from openpilot.system.loggerd.deleter import MIN_BYTES, MIN_PERCENT
from openpilot.system.ui.lib.multilang import tr

SIOCGIFADDR = 0x8915
LAN_INTERFACES = ("wl", "en", "eth")

# Prepared videos are temporary copies. The deleter removes the oldest drives when space runs out, so big
# copies need enough space to not cause that.
SMALL_CLIP = 200_000_000  # bytes
CACHE_SIZE = 500_000_000
COPY_CHUNK = 1 << 20
SOCKET_TIMEOUT = 60  # seconds


def lan_address() -> str | None:
  """The device's IPv4 address on Wi-Fi or ethernet, never the cellular one. Also works for its own hotspot."""
  names = sorted((name for _, name in socket.if_nameindex() if name.startswith(LAN_INTERFACES)), key=lambda n: not n.startswith("wl"))
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    if PC:
      try:
        s.connect(("192.0.2.1", 9))  # only picks the interface, UDP doesn't send anything to connect
        return s.getsockname()[0]
      except OSError:
        return None

    import fcntl
    for name in names:
      try:
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", name.encode()[:15]))[20:24])
      except OSError:
        continue  # has no address
  return None


def default_folder() -> Path:
  return Path(Paths.log_root()).parent / "phone_export"


@dataclass(frozen=True)
class Clip:
  id: str
  camera: str
  segments: tuple[Segment, ...]
  filename: str

  @property
  def size(self) -> int:
    return sum(s.camera_size(self.camera) for s in self.segments)

  @property
  def files(self) -> list[Path]:
    return [path for s in self.segments if (path := camera_file(s, self.camera)) is not None]


def make_clips(route: Route, start: datetime) -> dict[str, Clip]:
  """For each camera the whole drive, and each of its segments."""
  clips = {}
  date = f"{start:%Y-%m-%d_%H-%M}"
  for camera in route.cameras:
    segments = tuple(s for s in route.segments if camera in s.cameras and not s.recording)
    if segments:
      clips[camera] = Clip(camera, camera, segments, f"{date}_{camera}.mp4")
    for s in segments:
      clips[f"{camera}-{s.number}"] = Clip(f"{camera}-{s.number}", camera, (s,), f"{date}_{camera}_{s.number:03}.mp4")
  return clips


def has_space(folder: Path, size: int) -> bool:
  usage = shutil.disk_usage(folder)
  reserve = SMALL_CLIP if size <= SMALL_CLIP else max(MIN_BYTES, usage.total * MIN_PERCENT / 100)
  return usage.free - size > reserve


def remux_command(clip: Clip, source: str, output: Path, start: datetime | None) -> list[str]:
  """Phones can't open the recorded files, but can play the same video in an .mp4. Nothing is encoded again, so it's quick."""
  cmd = ["ffmpeg", "-v", "error", "-y"]
  if clip.camera == "qcamera":
    cmd += ["-nostdin", "-f", "concat", "-safe", "0", "-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
  else:
    # raw HEVC can be joined as is. Apple only plays it with the hvc1 tag
    cmd += ["-f", "hevc", "-framerate", str(CAMERA_FPS), "-i", source, "-map", "0:v:0", "-c", "copy", "-tag:v", "hvc1"]
  if start is not None:
    cmd += ["-metadata", f"creation_time={start.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"]  # where photo apps sort it
  return cmd + ["-f", "mp4", str(output)]


class ClipState(Enum):
  WAITING = auto()
  READY = auto()
  FAILED = auto()
  NO_SPACE = auto()


class ExportActivity(Enum):
  WAITING = auto()  # nobody opened the page yet
  CONNECTED = auto()
  PREPARING = auto()
  SENDING = auto()


class PhoneExport:
  """
  Serves the videos of one route to phones on the same network, until it's stopped.
  The address contains a random token, so only who sees the QR code can open it.
  """
  def __init__(self, route: Route, current: int | None, address: str, folder: Path | None = None,
               start: datetime | None = None, start_of: Callable[[int], datetime | None] = lambda number: None, description: str = ""):
    self.route = route
    self.address = address
    self._start = start or route.start_time.astimezone()
    self.clips = make_clips(route, self._start)
    self._current = current  # the segment to show first
    self._start_of = start_of
    self._description = description
    self._token = secrets.token_urlsafe(12)

    parent = folder or default_folder()
    shutil.rmtree(parent, ignore_errors=True)  # left behind by a crash
    parent.mkdir(parents=True, exist_ok=True)
    self._folder = Path(tempfile.mkdtemp(dir=parent))

    self._lock = threading.Lock()
    self._prepare_lock = threading.Lock()  # one at a time
    self._states: dict[str, ClipState] = {}
    self._proc: subprocess.Popen | None = None
    self._connections: set[socket.socket] = set()
    self._sending = 0
    self._opened = False
    self._stopped = False
    self._last_activity = time.monotonic()

    self._page = self._make_page().encode()
    try:
      self._server = ExportServer((address, 0), self)
    except OSError:
      shutil.rmtree(self._folder, ignore_errors=True)
      raise
    threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()

  @property
  def url(self) -> str:
    return f"http://{self.address}:{self._server.server_address[1]}/{self._token}/"

  @property
  def activity(self) -> ExportActivity:
    with self._lock:
      if self._sending:
        return ExportActivity.SENDING
      if ClipState.WAITING in self._states.values():
        return ExportActivity.PREPARING
      return ExportActivity.CONNECTED if self._opened else ExportActivity.WAITING

  @property
  def idle_seconds(self) -> float:
    if self.activity in (ExportActivity.SENDING, ExportActivity.PREPARING):
      return 0.0
    return time.monotonic() - self._last_activity

  def stop(self) -> None:
    """Also ends running downloads. Doesn't block."""
    with self._lock:
      if self._stopped:
        return
      self._stopped = True
      if self._proc is not None:
        self._proc.kill()
      for connection in self._connections:
        try:
          connection.shutdown(socket.SHUT_RDWR)
        except OSError:
          pass  # already closed
    threading.Thread(target=self._clean_up, daemon=True).start()

  def _clean_up(self) -> None:
    self._server.shutdown()
    self._server.server_close()
    with self._prepare_lock:
      shutil.rmtree(self._folder, ignore_errors=True)

  # *** used by the server's threads ***

  def add_connection(self, connection: socket.socket) -> bool:
    with self._lock:
      if not self._stopped:
        self._connections.add(connection)
      return not self._stopped

  def remove_connection(self, connection: socket.socket) -> None:
    with self._lock:
      self._connections.discard(connection)

  def strip_token(self, path: str) -> str | None:
    """The path after the token, None if the token is wrong."""
    parts = path.split("?", maxsplit=1)[0].split("/", 2)
    if len(parts) != 3 or not secrets.compare_digest(parts[1].encode(), self._token.encode()):
      return None
    with self._lock:
      self._opened = True
      self._last_activity = time.monotonic()
    return parts[2]

  def page(self) -> bytes:
    return self._page

  def path_of(self, clip: Clip) -> Path:
    return self._folder / f"{clip.id}.mp4"

  def status(self, clip: Clip) -> dict:
    """Starts to prepare the clip if it isn't yet."""
    with self._lock:
      state = self._states.get(clip.id)
      if state in (ClipState.FAILED, ClipState.NO_SPACE):
        del self._states[clip.id]  # another tap tries again
      elif state is None and not self._stopped:
        self._states[clip.id] = ClipState.WAITING
        threading.Thread(target=self._prepare, args=(clip,), daemon=True).start()
    if state == ClipState.READY:
      return {"state": "ready"}
    if state in (ClipState.FAILED, ClipState.NO_SPACE):
      return {"state": "failed" if state == ClipState.FAILED else "no_space"}
    try:
      written = self.path_of(clip).stat().st_size
    except OSError:
      written = 0
    return {"state": "waiting", "progress": min(99, 100 * written // max(1, clip.size))}

  def open_clip(self, clip: Clip):
    with self._lock:
      if self._states.get(clip.id) != ClipState.READY:
        return None
      self._sending += 1
    try:
      return self.path_of(clip).open("rb")
    except OSError:
      self.sent()
      return None

  def sent(self) -> None:
    with self._lock:
      self._sending -= 1
      self._last_activity = time.monotonic()

  # *** preparing ***

  def _prepare(self, clip: Clip) -> None:
    with self._prepare_lock:
      state = ClipState.FAILED
      try:
        if not self._stopped:
          self._make_room(clip)
          state = self._remux(clip) if has_space(self._folder, clip.size) else ClipState.NO_SPACE
      except Exception:
        if not self._stopped:
          cloudlog.exception(f"failed to prepare {clip.id} for a phone")
      if state != ClipState.READY:
        self.path_of(clip).unlink(missing_ok=True)
      with self._lock:
        self._states[clip.id] = state
        self._last_activity = time.monotonic()

  def _make_room(self, clip: Clip) -> None:
    """Remove the oldest prepared clips. A download that's still reading one can finish, the file stays until it's closed."""
    with self._lock:
      ready = [c for c, state in self._states.items() if state == ClipState.READY]
      sizes = {c: self.clips[c].size for c in ready}
      while ready and sum(sizes.values()) + clip.size > CACHE_SIZE:
        oldest = ready.pop(0)
        del sizes[oldest], self._states[oldest]
        self.path_of(self.clips[oldest]).unlink(missing_ok=True)

  def _remux(self, clip: Clip) -> ClipState:
    if shutil.which("ffmpeg") is None:
      cloudlog.error("ffmpeg is missing, can't prepare videos for phones")
      return ClipState.FAILED

    leave_ui_core()
    from_list = clip.camera == "qcamera"
    source = "pipe:0"
    if from_list:
      playlist = self._folder / "playlist.txt"
      playlist.write_text("".join("file '{}'\n".format(str(f.absolute()).replace("'", "'\\''")) for f in clip.files))
      source = str(playlist)

    cmd = remux_command(clip, source, self.path_of(clip), self._start_of(clip.segments[0].number))
    with tempfile.TemporaryFile() as stderr:
      with self._lock:
        if self._stopped:
          return ClipState.FAILED
        proc = self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if from_list else subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr)
      complete = True
      try:
        if proc.stdin is not None:
          try:
            with proc.stdin:
              for path in clip.files:
                with path.open("rb") as f:
                  shutil.copyfileobj(f, proc.stdin, COPY_CHUNK)
          except OSError:
            complete = False  # ffmpeg ended, or a file was deleted
        returncode = proc.wait()
      finally:
        proc.kill()
        proc.wait()
        with self._lock:
          self._proc = None
      if returncode == 0 and complete:
        return ClipState.READY
      if not self._stopped:
        stderr.seek(0)
        cloudlog.error(f"ffmpeg exited with {returncode} for {clip.id}: {stderr.read(500)!r}")
      return ClipState.FAILED

  # *** page ***

  def _make_page(self) -> str:
    def row(clip: Clip, title: str) -> str:
      return (f'<button data-clip="{clip.id}"><span>{html.escape(title)}</span>' +
              f'<span class="state">{format_size(clip.size)}</span></button>')

    def minute(clip: Clip) -> str:
      start = self.route.time_of(clip.segments[0])
      return f"{format_clock(start)} – {format_clock(start + SEGMENT_SECONDS)}"

    sections = []
    current = [c for c in self.clips.values() if c.id == f"{c.camera}-{self._current}"]
    if current:
      rows = "".join(row(c, tr(CAMERA_NAMES[c.camera])) for c in current)
      sections.append(f"<h2>{html.escape(tr('The minute on the screen'))} ({minute(current[0])})</h2>{rows}")
    sections.append(f"<h2>{html.escape(tr('Whole drive'))}</h2>" +
                    "".join(row(c, tr(CAMERA_NAMES[c.camera])) for c in self.clips.values() if c.id == c.camera))
    sections.append(f"<h2>{html.escape(tr('Single minutes'))}</h2>")
    for camera in self.route.cameras:
      rows = "".join(row(c, minute(c)) for c in self.clips.values() if c.camera == camera and c.id != camera)
      if rows:
        sections.append(f"<details><summary>{html.escape(tr(CAMERA_NAMES[camera]))}</summary>{rows}</details>")

    texts = {"waiting": tr("Preparing"), "ready": tr("Downloading"), "failed": tr("Failed, tap to try again"),
             "no_space": tr("Not enough free space on the device"), "lost": tr("Lost the connection to the device")}
    values = {
      "TITLE": html.escape(f"{self._start:%Y-%m-%d %H:%M} {self._start.tzname()}"),
      "DESCRIPTION": html.escape(self._description),
      "HINT": html.escape(tr("On an iPhone, downloads go to the Files app. To add one to Photos, open it there, tap Share and then Save Video.")),
      "NOTE": html.escape(tr("Keep the QR code open on the device until the download is done.")),
      "SECTIONS": "".join(sections),
      "TEXTS": json.dumps(texts).replace("<", "\\u003c"),
    }
    return re.sub(r"\$([A-Z]+)\$", lambda m: values[m[1]], PAGE)


class ExportHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  timeout = SOCKET_TIMEOUT

  @property
  def export(self) -> PhoneExport:
    assert isinstance(self.server, ExportServer)
    return self.server.export

  def handle(self) -> None:
    if not self.export.add_connection(self.connection):
      return
    try:
      super().handle()
    except OSError:
      pass  # the phone is gone, or the export was stopped
    finally:
      self.export.remove_connection(self.connection)

  def do_GET(self) -> None:
    export = self.export
    path = export.strip_token(self.path)
    if path == "":
      self._send(200, "text/html; charset=utf-8", export.page())
      return
    action, _, clip_id = (path or "").partition("/")
    clip = export.clips.get(clip_id)  # nothing else can be read
    if clip is not None and action == "status":
      self._send(200, "application/json", json.dumps(export.status(clip)).encode())
    elif clip is not None and action == "video":
      self._send_clip(clip)
    else:
      self._send(404, "text/plain", b"Not found")

  do_HEAD = do_GET

  def _headers(self, status: int, content_type: str, length: int, headers: dict[str, str] | None = None) -> None:
    self.send_response(status)
    base = {"Content-Type": content_type, "Content-Length": str(length), "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
    for name, value in (base | (headers or {})).items():
      self.send_header(name, value)
    self.end_headers()

  def _send(self, status: int, content_type: str, body: bytes) -> None:
    self._headers(status, content_type, len(body))
    if self.command != "HEAD":
      self.wfile.write(body)

  def _send_clip(self, clip: Clip) -> None:
    file = self.export.open_clip(clip)
    if file is None:
      self._send(404, "text/plain", b"Not found")
      return
    try:
      with file:
        size = file.seek(0, 2)
        headers = {"Accept-Ranges": "bytes", "Content-Disposition": f'attachment; filename="{clip.filename}"'}
        requested = self.headers.get("Range")
        span = parse_range(requested, size) if requested else (0, size)
        if span is None:
          self._headers(416, "video/mp4", 0, {"Content-Range": f"bytes */{size}"})
          return
        start, end = span
        if requested:
          headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        self._headers(206 if requested else 200, "video/mp4", end - start, headers)
        if self.command != "HEAD":
          self.connection.sendfile(file, start, end - start)
    finally:
      self.export.sent()

  def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # overrides the stdlib
    pass


class ExportServer(ThreadingHTTPServer):
  daemon_threads = True

  def __init__(self, address: tuple[str, int], export: PhoneExport):
    self.export = export
    super().__init__(address, ExportHandler)

  def server_bind(self) -> None:
    # HTTPServer looks up its own host name here, which can take seconds
    self.socket.bind(self.server_address)
    self.server_address = self.socket.getsockname()
    self.server_name, self.server_port = self.server_address[:2]

  def handle_error(self, request, client_address) -> None:
    cloudlog.exception("phone export request failed")


def parse_range(header: str, size: int) -> tuple[int, int] | None:
  """The start and end of a single byte range, None if it can't be satisfied."""
  match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
  if match is None or not (match[1] or match[2]):
    return None
  if not match[1]:
    start, end = max(0, size - int(match[2])), size
  else:
    start, end = int(match[1]), min(size, int(match[2]) + 1) if match[2] else size
  return (start, end) if start < end else None


PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$TITLE$</title>
<style>
  body { margin: 0 auto; max-width: 600px; padding: 20px 16px 40px; background: #000; color: #fff; font: 17px -apple-system, Roboto, sans-serif; }
  h1 { font-size: 26px; margin: 0 0 4px; }
  h2 { font-size: 17px; margin: 28px 0 8px; }
  p { color: #a0a0a0; margin: 4px 0; line-height: 1.4; }
  button, summary { box-sizing: border-box; width: 100%; min-height: 52px; margin: 0 0 8px; padding: 12px 16px; border: 0; border-radius: 12px;
                    background: #292929; color: #fff; font: inherit; text-align: left; cursor: pointer; }
  button { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
  button.busy { background: #465bea; }
  button.error { background: #7a1c28; }
  .state { color: #c0c0c0; text-align: right; }
  .busy .state, .error .state { color: #fff; }
  details button { background: #1c1c1c; }
</style>
</head>
<body>
<h1>$TITLE$</h1>
<p>$DESCRIPTION$</p>
$SECTIONS$
<p style="margin-top: 28px">$NOTE$</p>
<p>$HINT$</p>
<script>
const texts = $TEXTS$;
const base = location.pathname;
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function download(button) {
  if (button.classList.contains("busy")) return;
  const state = button.querySelector(".state");
  const size = button.dataset.size = button.dataset.size || state.textContent;
  const clip = button.dataset.clip;
  button.className = "busy";
  state.textContent = texts.waiting;
  let result = "lost";
  try {
    while (true) {
      const status = await (await fetch(base + "status/" + clip)).json();
      result = status.state;
      if (result !== "waiting") break;
      state.textContent = texts.waiting + " " + status.progress + "%";
      await wait(500);
    }
  } catch (e) {
    result = "lost";
  }
  state.textContent = texts[result];
  if (result !== "ready") {
    button.className = "error";
    return;
  }
  location.href = base + "video/" + clip;
  await wait(4000);
  button.className = "";
  state.textContent = size;
}

document.querySelectorAll("button").forEach(b => b.addEventListener("click", () => download(b)));
</script>
</body>
</html>
"""
