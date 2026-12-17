"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import csv
import hashlib
import html
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from openpilot.common.basedir import BASEDIR
from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings import overlay_export
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.overlay_export import OverlayJob, feed_hevc, playlist_input
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import RouteInfo, Sample
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import (
  CAMERA_NAMES, SEGMENT_SECONDS, Route, Segment, camera_file, segment_at_time,
)
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import CAMERA_FPS, find_keyframe, leave_ui_core
from openpilot.system.loggerd.deleter import MIN_BYTES, MIN_PERCENT
from openpilot.system.ui.lib.multilang import tr

PAGE_FILE = Path(__file__).with_suffix(".html")
# the values of HudItem, in the order of the page
EXPORT_ITEMS = ("speed", "set_speed", "status", "signals", "time", "road", "position", "car")
MAX_OVERLAY_SECONDS = 600  # every frame has to be drawn and encoded, which takes a while
MAX_BODY = 10_000  # bytes
FRAME_WIDTH = 960
FRAME_TIMEOUT = 20  # seconds

SIOCGIFADDR = 0x8915
LAN_INTERFACES = ("wl", "en", "eth")

# Prepared videos are temporary copies. The deleter removes the oldest drives when space runs out, so big
# copies need enough space to not cause that.
SMALL_CLIP = 200_000_000  # bytes
CACHE_SIZE = 500_000_000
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
class ExportSpec:
  """What the phone asked for. Times are in seconds on the route's timeline."""
  camera: str
  start: int
  end: int
  items: frozenset[str] = frozenset()  # the info to draw on the video, the original video without any
  small: bool = False  # only with info, since the original isn't encoded again
  sound: bool = True
  utc_offset: int = 0  # minutes, the phone knows the time zone and the device doesn't

  @property
  def id(self) -> str:
    return hashlib.sha256(repr((self.camera, self.start, self.end, sorted(self.items), self.small, self.sound, self.utc_offset)).encode()).hexdigest()[:16]


def parse_spec(route: Route, data: Any) -> ExportSpec | None:
  """Checks everything, since it comes from the network. None if it isn't valid."""
  if not isinstance(data, dict):
    return None
  camera, start, end, items = (data.get(k) for k in ("camera", "start", "end", "items"))
  if not isinstance(camera, str) or camera not in route.cameras or type(start) is not int or type(end) is not int or not isinstance(items, list):
    return None
  if not 0 <= start < end <= route.duration or any(not isinstance(i, str) or i not in EXPORT_ITEMS for i in items):
    return None
  if items and end - start > MAX_OVERLAY_SECONDS:
    return None
  utc_offset = data.get("utc_offset")
  if type(utc_offset) is not int or abs(utc_offset) > 14 * 60:
    utc_offset = 0
  spec = ExportSpec(camera, start, end, frozenset(items), small=bool(items) and camera != "qcamera" and data.get("small") is True,
                    sound=camera == "qcamera" and data.get("sound") is True, utc_offset=utc_offset)
  return spec if get_parts(route, spec) else None


def get_parts(route: Route, spec: ExportSpec) -> list[tuple[Segment, float, float]]:
  """The segments with the video, where to start in each one and for how long."""
  parts = []
  for segment in route.segments:
    begin = route.time_of(segment)
    start, end = max(spec.start, begin), min(spec.end, begin + SEGMENT_SECONDS)
    if start < end and spec.camera in segment.cameras and not segment.recording:
      parts.append((segment, start - begin, end - start))
  return parts


def estimate_size(route: Route, spec: ExportSpec) -> int:
  size = sum(s.camera_size(spec.camera) * duration / SEGMENT_SECONDS for s, _, duration in get_parts(route, spec))
  return int(size * (4 if spec.items and spec.camera == "qcamera" else 1))  # it's made bigger


def has_space(folder: Path, size: int) -> bool:
  usage = shutil.disk_usage(folder)
  reserve = SMALL_CLIP if size <= SMALL_CLIP else max(MIN_BYTES, usage.total * MIN_PERCENT / 100)
  return usage.free - size > reserve


def remux_command(spec: ExportSpec, source: str, output: Path, start: float, duration: float, metadata: list[str]) -> list[str]:
  """Phones can't open the recorded files, but can play the same video in an .mp4. Nothing is encoded again, so it's quick."""
  cmd = ["ffmpeg", "-v", "error", "-y"]
  if spec.camera == "qcamera":
    cmd += ["-nostdin", *playlist_input(source, start), "-map", "0:v:0"]
    cmd += ["-map", "0:a:0?"] if spec.sound else []
    cmd += ["-c", "copy"]
  else:
    # raw HEVC can be joined as is. Apple only plays it with the hvc1 tag
    cmd += ["-f", "hevc", "-framerate", str(CAMERA_FPS), "-i", source, "-map", "0:v:0", "-c", "copy", "-tag:v", "hvc1"]
  return cmd + ["-t", f"{duration:.3f}", *metadata, "-f", "mp4", str(output)]


class ExportState(Enum):
  WAITING = auto()
  READY = auto()
  FAILED = auto()
  NO_SPACE = auto()


class ExportActivity(Enum):
  WAITING = auto()  # nobody opened the page yet
  CONNECTED = auto()
  PREPARING = auto()
  SENDING = auto()


@dataclass
class Export:
  spec: ExportSpec
  size: int  # estimated
  state: ExportState = ExportState.WAITING
  progress: int = 0  # percent
  cancelled: bool = False


class PhoneExport:
  """
  Serves the videos of one route to phones on the same network, until it's stopped.
  The address contains a random token, so only who sees the QR code can open it.
  """
  def __init__(self, route: Route, current: int, address: str, get_info: Callable[[], RouteInfo], is_metric: bool, folder: Path | None = None):
    self.route = route
    self.address = address
    self._current = current  # seconds on the route's timeline
    self._get_info = get_info
    self._is_metric = is_metric
    self._token = secrets.token_urlsafe(12)

    parent = folder or default_folder()
    shutil.rmtree(parent, ignore_errors=True)  # left behind by a crash
    parent.mkdir(parents=True, exist_ok=True)
    self._folder = Path(tempfile.mkdtemp(dir=parent))

    self._lock = threading.Lock()
    self._prepare_lock = threading.Lock()  # one at a time
    self._frame_lock = threading.Lock()
    self._exports: dict[str, Export] = {}
    self._procs: dict[subprocess.Popen, str] = {}  # with the id of the export
    self._connections: set[socket.socket] = set()
    self._sending = 0
    self._opened = False
    self._stopped = False
    self._last_activity = time.monotonic()

    try:
      self._page = self._make_page().encode()
      self._server = ExportServer((address, 0), self)
    except Exception:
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
      if any(e.state == ExportState.WAITING for e in self._exports.values()):
        return ExportActivity.PREPARING
      return ExportActivity.CONNECTED if self._opened else ExportActivity.WAITING

  @property
  def progress(self) -> int:
    """Percent of the export that's being prepared."""
    with self._lock:
      return max((e.progress for e in self._exports.values() if e.state == ExportState.WAITING), default=0)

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
      for proc in self._procs:
        kill(proc)
      for connection in self._connections:
        try:
          connection.shutdown(socket.SHUT_RDWR)
        except OSError:
          pass  # already closed
    threading.Thread(target=self._clean_up, daemon=True).start()

  def _clean_up(self) -> None:
    self._server.shutdown()
    self._server.server_close()
    with self._prepare_lock, self._frame_lock:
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

  def path_of(self, export_id: str) -> Path:
    return self._folder / f"{export_id}.mp4"

  def request(self, data: Any) -> str | None:
    """Starts an export, or returns the id of the same one from before. None if the request isn't valid."""
    spec = parse_spec(self.route, data)
    if spec is None:
      return None
    with self._lock:
      export = self._exports.get(spec.id)
      if export is None or export.state in (ExportState.FAILED, ExportState.NO_SPACE) or export.cancelled:
        if self._stopped:
          return None
        export = self._exports[spec.id] = Export(spec, estimate_size(self.route, spec))
        threading.Thread(target=self._prepare, args=(export,), daemon=True).start()
    return spec.id

  def status(self, export_id: str) -> dict | None:
    with self._lock:
      export = self._exports.get(export_id)
      return {"state": export.state.name.lower(), "progress": export.progress} if export is not None else None

  def cancel(self, export_id: str) -> bool:
    with self._lock:
      export = self._exports.get(export_id)
      if export is None or export.state != ExportState.WAITING:
        return False
      export.cancelled = True
      del self._exports[export_id]
      for proc, owner in self._procs.items():
        if owner == export_id:
          kill(proc)
    return True

  def open_video(self, export_id: str) -> tuple[Any, str] | None:
    """The file and the name to save it as."""
    with self._lock:
      export = self._exports.get(export_id)
      if export is None or export.state != ExportState.READY:
        return None
      self._sending += 1
    try:
      return self.path_of(export_id).open("rb"), self._filename(export.spec)
    except OSError:
      self.sent()
      return None

  def sent(self) -> None:
    with self._lock:
      self._sending -= 1
      self._last_activity = time.monotonic()

  def info(self) -> dict:
    """What the page shows about the drive. The samples are only included once all logs were read."""
    info = self._get_info()
    if not info.complete:
      return {"complete": False, "read": len(info.segments)}
    result: dict[str, Any] = {"complete": True, "has_logs": bool(info.segments), "car": info.car.replace("_", " "), "distance": info.distance,
                              "engaged": info.engaged_fraction, "average": info.average_speed, "top": info.max_speed,
                              "spans": [[(n - self.route.first) * SEGMENT_SECONDS + a, (n - self.route.first) * SEGMENT_SECONDS + b]
                                        for n, a, b in info.engaged_spans]}
    samples = []
    for _, sample in self._samples(info, 0, int(self.route.duration)):
      samples.append(None if sample is None else [
        sample.speed, sample.set_speed, sample.status, sample.left_blinker, sample.right_blinker, sample.road,
        sample.position, sample.time.timestamp() if sample.time is not None else None])
    return result | {"samples": samples}

  def _samples(self, info: RouteInfo, start: int, end: int) -> Iterator[tuple[int, Sample | None]]:
    for second in range(start, end):
      segment, offset = divmod(second, SEGMENT_SECONDS)
      yield second, info.at(self.route.first + segment, offset)

  def _start_time(self, second: int) -> datetime:
    sample = self._get_info().at(self.route.first + second // SEGMENT_SECONDS, second % SEGMENT_SECONDS)
    if sample is not None and sample.time is not None:
      return sample.time
    return self.route.start_time.astimezone() + timedelta(seconds=second)

  def _filename(self, spec: ExportSpec) -> str:
    start = self._start_time(spec.start).astimezone(UTC) + timedelta(minutes=spec.utc_offset)
    return f"{start:%Y-%m-%d_%H-%M-%S}_{spec.camera}{'_info' if spec.items else ''}.mp4"

  def data_file(self, name: str) -> tuple[bytes, str] | None:
    """The positions as .gpx or all info as .csv, for each second of a part of the drive."""
    match = re.fullmatch(r"(\d{1,6})-(\d{1,6})\.(gpx|csv)", name)
    if match is None or not int(match[1]) < int(match[2]) <= self.route.duration:
      return None
    samples = [s for _, s in self._samples(self._get_info(), int(match[1]), int(match[2])) if s is not None]
    if match[3] == "gpx":
      points = "".join(f'<trkpt lat="{s.position[0]:.6f}" lon="{s.position[1]:.6f}">' +
                       (f"<time>{s.time.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}</time>" if s.time is not None else "") + "</trkpt>\n"
                       for s in samples if s.position is not None)
      text = ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="sunnypilot" xmlns="http://www.topografix.com/GPX/1/1">\n' +
              f"<trk><name>{html.escape(self.route.name)}</name><trkseg>\n{points}</trkseg></trk>\n</gpx>\n")
      return text.encode(), "application/gpx+xml"

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["time", "latitude", "longitude", "speed_kmh", "set_speed_kmh", "status", "left_blinker", "right_blinker", "road"])
    for s in samples:
      latitude, longitude = s.position or ("", "")
      writer.writerow([f"{s.time.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}" if s.time is not None else "", latitude, longitude,
                       f"{s.speed * 3.6:.1f}" if s.speed is not None else "", f"{s.set_speed:.0f}" if s.set_speed is not None else "",
                       s.status, int(s.left_blinker), int(s.right_blinker), s.road])
    return output.getvalue().encode(), "text/csv; charset=utf-8"

  def frame(self, camera: str, second: int) -> bytes | None:
    """A small picture of a moment, for the preview."""
    segment = segment_at_time(self.route, second)
    path = camera_file(segment, camera) if segment is not None and not segment.recording and camera in CAMERA_NAMES else None
    if path is None:
      return None
    offset = second % SEGMENT_SECONDS
    with self._frame_lock:
      if self._stopped:
        return None
      output = self._folder / "frame.jpg"
      output.unlink(missing_ok=True)
      raw = path.suffix == ".hevc"
      cmd = ["ffmpeg", "-v", "error", "-y"] + (["-f", "hevc", "-i", "pipe:0"] if raw else ["-nostdin", "-ss", str(offset), "-i", str(path)])
      cmd += ["-frames:v", "1", "-vf", f"scale='min({FRAME_WIDTH},iw)':-2,format=yuvj420p"]
      cmd += ["-c:v", "mjpeg", "-q:v", "5", "-f", "image2", "-update", "1", str(output)]
      proc = self._spawn(cmd, "", stdin=subprocess.PIPE if raw else subprocess.DEVNULL, stderr=subprocess.DEVNULL)
      if proc is None:
        return None
      try:
        if proc.stdin is not None:
          feed_hevc([str(path)], offset, proc.stdin)
        proc.wait(FRAME_TIMEOUT)
        return output.read_bytes()
      except (OSError, subprocess.TimeoutExpired):
        return None
      finally:
        self._end(proc)

  # *** preparing ***

  def _spawn(self, cmd: list[str], owner: str, **kwargs) -> subprocess.Popen | None:
    leave_ui_core()
    with self._lock:
      if self._stopped or (owner and owner not in self._exports):
        return None
      # its own group, so that what it started ends with it
      proc = subprocess.Popen(cmd, start_new_session=True, **kwargs)
      self._procs[proc] = owner
      return proc

  def _end(self, proc: subprocess.Popen) -> None:
    with self._lock:
      self._procs.pop(proc, None)
      kill(proc)
    proc.wait()
    for pipe in (proc.stdout, proc.stderr):
      if pipe is not None:
        pipe.close()

  def _prepare(self, export: Export) -> None:
    export_id = export.spec.id
    with self._prepare_lock:
      state = ExportState.FAILED
      try:
        if not self._stopped and not export.cancelled:
          self._make_room(export)
          if not has_space(self._folder, export.size):
            state = ExportState.NO_SPACE
          elif self._run(export):
            state = ExportState.READY
      except Exception:
        if not self._stopped and not export.cancelled:
          cloudlog.exception("failed to prepare a video for a phone")
      if state != ExportState.READY or export.cancelled:
        self.path_of(export_id).unlink(missing_ok=True)
      with self._lock:
        export.state = state
        self._last_activity = time.monotonic()

  def _make_room(self, export: Export) -> None:
    """Remove the oldest prepared videos. A download that's still reading one can finish, the file stays until it's closed."""
    with self._lock:
      ready = [i for i, e in self._exports.items() if e.state == ExportState.READY]
      while ready and sum(self._exports[i].size for i in ready) + export.size > CACHE_SIZE:
        oldest = ready.pop(0)
        del self._exports[oldest]
        self.path_of(oldest).unlink(missing_ok=True)

  def _run(self, export: Export) -> bool:
    spec, output = export.spec, self.path_of(export.spec.id)
    parts = get_parts(self.route, spec)
    files = [str(path.absolute()) for s, _, _ in parts if (path := camera_file(s, spec.camera)) is not None]
    start, duration = parts[0][1], sum(p[2] for p in parts)
    # where photo apps sort it
    metadata = ["-metadata", f"creation_time={self._start_time(spec.start).astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"]

    playlist = ""
    if spec.camera == "qcamera":
      playlist = str(self._folder / "playlist.txt")
      Path(playlist).write_text("".join("file '{}'\n".format(f.replace("'", "'\\''")) for f in files))

    if spec.items:
      info = self._get_info()
      segments = {str(s.number): asdict(info.segments[s.number]) for s, _, _ in parts if s.number in info.segments}
      job = OverlayJob(files, [(s.number, a, b) for s, a, b in parts], segments, str(output), playlist, sorted(spec.items), self._is_metric,
                       info.car, spec.small, spec.sound, spec.utc_offset, metadata)
      job_file = self._folder / "job.json"
      job_file.write_text(job.to_json())
      cmd = [sys.executable, "-m", overlay_export.__name__, str(job_file)]
      env = os.environ | {"RAYLIB_BACKEND": "desktop" if PC else "headless", "SCALE": "1"}
      return self._wait(export, self._spawn(cmd, spec.id, cwd=BASEDIR, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE))

    if not playlist and start > 0:
      # it can only start at a keyframe, so begin a little earlier
      with open(files[0], "rb") as f:
        keyframe = find_keyframe(f, start)
      duration += start - (keyframe[2] if keyframe is not None else 0.0)
    cmd = remux_command(spec, playlist or "pipe:0", output, start, duration, metadata)
    proc = self._spawn(cmd, spec.id, stdin=subprocess.DEVNULL if playlist else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc is not None and proc.stdin is not None:
      threading.Thread(target=feed_hevc, args=(files, start, proc.stdin), daemon=True).start()
    return self._wait(export, proc)

  def _wait(self, export: Export, proc: subprocess.Popen | None) -> bool:
    if proc is None:
      return False
    errors: list[bytes] = []
    assert proc.stdout is not None and proc.stderr is not None
    stdout, stderr = proc.stdout, proc.stderr

    def read_errors():
      for line in stderr:
        errors.append(line)
        del errors[:-10]

    def read_progress():
      for line in stdout:
        if line.strip().isdigit():
          export.progress = min(99, int(line))

    readers = [threading.Thread(target=target, daemon=True) for target in (read_errors, read_progress)]
    for reader in readers:
      reader.start()
    try:
      output = self.path_of(export.spec.id)
      while proc.poll() is None:
        if not export.spec.items and output.exists():
          export.progress = min(99, 100 * output.stat().st_size // max(1, export.size))
        time.sleep(0.05)
      for reader in readers:
        reader.join(timeout=2)
      if proc.returncode != 0 and not self._stopped and not export.cancelled:
        cloudlog.error(f"exit code {proc.returncode} while preparing a video for a phone: {b''.join(errors)[-1000:]!r}")
      return proc.returncode == 0
    finally:
      self._end(proc)

  # *** page ***

  def _make_page(self) -> str:
    config = {
      "duration": int(self.route.duration), "current": min(max(0, self._current), int(self.route.duration) - 1), "metric": self._is_metric,
      "start": self.route.start_time.timestamp(), "segments": len(self.route.segments), "maxOverlay": MAX_OVERLAY_SECONDS,
      "cameras": [{"id": c, "name": tr(CAMERA_NAMES[c]),
                   # bytes per second of video, and where there is any
                   "rate": self.route.camera_size(c) / SEGMENT_SECONDS / max(1, sum(c in s.cameras for s in self.route.segments)),
                   "parts": [int(self.route.time_of(s)) for s in self.route.segments if c in s.cameras and not s.recording]}
                  for c in self.route.cameras],
      "text": page_texts(),
    }
    # nothing in it may end the script
    data = json.dumps(config).replace("<", "\\u003c").replace("\u2028", "").replace("\u2029", "")
    return PAGE_FILE.read_text(encoding="utf-8").replace("/*CONFIG*/null", data)


def kill(proc: subprocess.Popen) -> None:
  if proc.poll() is None:
    try:
      os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
      proc.kill()


def page_texts() -> dict[str, str]:
  return {
    "title": tr("Export drive"), "camera": tr("Camera"), "length": tr("Length"), "minute": tr("This minute"), "ten": tr("10 minutes"),
    "whole": tr("Whole drive"), "from": tr("From"), "to": tr("To"), "info": tr("Show info on the video"),
    "info_hint": tr("Takes longer, since every frame is drawn again."), "info_limit": tr("Up to {} minutes at once."),
    "speed": tr("Speed"), "set_speed": tr("Set speed"), "status": tr("Engaged border"), "signals": tr("Turn signals"),
    "time": tr("Date and time"), "road": tr("Road name"), "position": tr("Location"), "car": tr("Car"),
    "none": tr("not in this drive"), "options": tr("Options"), "small": tr("Smaller video"), "small_hint": tr("Faster to make and to send"),
    "sound": tr("Sound"), "sound_hint": tr("If it was recorded"), "data": tr("Drive data"),
    "gpx": tr("Route for maps (.gpx)"), "csv": tr("Table (.csv)"), "export": tr("Save video"), "cancel": tr("Cancel"),
    "preparing": tr("Preparing"), "ready": tr("Downloading. Save it again"), "failed": tr("Failed, tap to try again"),
    "no_space": tr("Not enough free space on the device"), "lost": tr("Lost the connection to the device"),
    "no_video": tr("No video here"), "left": tr("left"), "reading": tr("Reading logs..."),
    "distance": tr("Distance"), "engaged": tr("Engaged"), "top": tr("Top speed"), "max": tr("MAX"),
    "keep": tr("Keep the QR code open on the device until the download is done."),
    "hint": tr("On an iPhone, downloads go to the Files app. To add one to Photos, open it there, tap Share and then Save Video."),
    "private": tr("Location and time can show where you live. Check them before you share a video."),
  }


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
    path = self.export.strip_token(self.path)
    if path == "":
      self._send(200, "text/html; charset=utf-8", self.export.page())
      return
    action, _, name = (path or "").partition("/")
    if action == "info" and not name:
      self._send_json(self.export.info())
    elif action == "status" and (status := self.export.status(name)) is not None:
      self._send_json(status)
    elif action == "video":
      self._send_video(name)
    elif action == "data" and (data := self.export.data_file(name)) is not None:
      self._send(200, data[1], data[0], {"Content-Disposition": f'attachment; filename="drive_{name}"'})
    elif (action == "frame" and (match := re.fullmatch(r"([a-z]+)/(\d{1,6})\.jpg", name)) is not None and
          (frame := self.export.frame(match[1], int(match[2]))) is not None):
      self._send(200, "image/jpeg", frame, {"Cache-Control": "private, max-age=600"})
    else:
      self._send(404, "text/plain", b"Not found")

  do_HEAD = do_GET

  def do_POST(self) -> None:
    self.close_connection = True  # the body might not be read
    path = self.export.strip_token(self.path)
    action, _, name = (path or "").partition("/")
    if action == "cancel" and self.export.cancel(name):
      self._send_json({})
    elif path == "export":
      try:
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length)) if 0 < length <= MAX_BODY else None
      except ValueError:
        data = None
      export_id = self.export.request(data)
      if export_id is None:
        self._send(400, "text/plain", b"Bad request")
      else:
        self._send_json({"id": export_id})
    else:
      self._send(404, "text/plain", b"Not found")

  def _headers(self, status: int, content_type: str, length: int, headers: dict[str, str] | None = None) -> None:
    self.send_response(status)
    base = {"Content-Type": content_type, "Content-Length": str(length), "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
    for name, value in (base | (headers or {})).items():
      self.send_header(name, value)
    self.end_headers()

  def _send(self, status: int, content_type: str, body: bytes, headers: dict[str, str] | None = None) -> None:
    self._headers(status, content_type, len(body), headers)
    if self.command != "HEAD":
      self.wfile.write(body)

  def _send_json(self, data: dict) -> None:
    self._send(200, "application/json", json.dumps(data).encode())

  def _send_video(self, export_id: str) -> None:
    video = self.export.open_video(export_id)
    if video is None:
      self._send(404, "text/plain", b"Not found")
      return
    file, filename = video
    try:
      with file:
        size = file.seek(0, 2)
        headers = {"Accept-Ranges": "bytes", "Content-Disposition": f'attachment; filename="{filename}"'}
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
