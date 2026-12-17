"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import bz2
import json
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path

import zstandard as zstd

from openpilot.common.basedir import BASEDIR
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import SEGMENT_SECONDS, Route, Segment
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import leave_ui_core

QLOG_FILES = ("qlog.zst", "qlog.bz2", "qlog")
MAX_SAMPLE_GAP = 1.0  # seconds, the car's speed is unknown during longer gaps
MIN_YEAR = 2024  # the clock isn't set yet if it's before this


@dataclass
class SegmentInfo:
  """What the qlog of a segment says about it."""
  start: float | None = None  # unix time
  length: float = 0.0  # seconds
  distance: float = 0.0  # meters
  moving_time: float = 0.0  # seconds
  engaged_time: float = 0.0  # seconds
  speeds: list[float | None] = field(default_factory=list)  # m/s, for each second
  engaged: list[bool | None] = field(default_factory=list)  # for each second
  first_position: tuple[float, float] | None = None  # latitude, longitude
  last_position: tuple[float, float] | None = None
  car: str = ""
  version: str = ""
  branch: str = ""
  commit: str = ""
  device: str = ""


@dataclass(frozen=True)
class RouteInfo:
  """The segments that were read so far, put together. Never changes, so what the UI draws is only worked out once."""
  segments: dict[int, SegmentInfo] = field(default_factory=dict)
  complete: bool = False

  def _first(self, attribute: str):
    return next((v for _, s in sorted(self.segments.items()) if (v := getattr(s, attribute))), None)

  def _last(self, attribute: str):
    return next((v for _, s in sorted(self.segments.items(), reverse=True) if (v := getattr(s, attribute))), None)

  def _sum(self, attribute: str) -> float:
    return sum(getattr(s, attribute) for s in self.segments.values())

  @cached_property
  def start(self) -> datetime | None:
    return to_datetime(self._first("start"))

  @cached_property
  def end(self) -> datetime | None:
    if not self.segments or (last := self.segments[max(self.segments)]).start is None:
      return None
    return to_datetime(last.start + last.length)

  @cached_property
  def length(self) -> float:
    return self._sum("length")

  @cached_property
  def distance(self) -> float:
    return self._sum("distance")

  @cached_property
  def average_speed(self) -> float:
    """While moving, in m/s."""
    moving_time = self._sum("moving_time")
    return self.distance / moving_time if moving_time > 0 else 0.0

  @cached_property
  def max_speed(self) -> float:
    return max((v for s in self.segments.values() for v in s.speeds if v is not None), default=0.0)

  @cached_property
  def engaged_fraction(self) -> float:
    return self._sum("engaged_time") / self.length if self.length > 0 else 0.0

  @cached_property
  def engaged_spans(self) -> list[tuple[int, int, int]]:
    """Where it was engaged: the segment, and the first and last second in it."""
    spans: list[tuple[int, int, int]] = []
    for number, segment in sorted(self.segments.items()):
      for second, engaged in enumerate(segment.engaged[:SEGMENT_SECONDS]):
        if not engaged:
          continue
        if spans and spans[-1][0] == number and spans[-1][2] == second:
          spans[-1] = (number, spans[-1][1], second + 1)
        else:
          spans.append((number, second, second + 1))
    return spans

  @cached_property
  def first_position(self) -> tuple[float, float] | None:
    return self._first("first_position")

  @cached_property
  def last_position(self) -> tuple[float, float] | None:
    return self._last("last_position")

  @cached_property
  def car(self) -> str:
    return self._first("car") or ""

  @cached_property
  def device(self) -> str:
    return self._first("device") or ""

  @cached_property
  def software(self) -> str:
    return " ".join(v for v in (self._first("version"), self._first("branch"), (self._first("commit") or "")[:8]) if v)

  def at(self, segment: int, seconds: float) -> tuple[float | None, bool | None]:
    """The speed in m/s and whether it was engaged, at a time in a segment."""
    info, second = self.segments.get(segment), int(seconds)
    if info is None or not 0 <= second < len(info.speeds):
      return None, None
    return info.speeds[second], info.engaged[second]


def to_datetime(timestamp: float | None) -> datetime | None:
  return None if timestamp is None else datetime.fromtimestamp(timestamp, UTC).astimezone()


def read_log(path: Path) -> bytes:
  data = path.read_bytes()
  if path.suffix == ".zst":
    with zstd.ZstdDecompressor().stream_reader(data) as reader:
      return reader.read()
  return bz2.decompress(data) if path.suffix == ".bz2" else data


def parse_qlog(data: bytes) -> SegmentInfo:
  # only needed in the process that reads the logs
  import capnp
  from openpilot.cereal import log

  info = SegmentInfo()
  speeds: dict[int, float] = {}
  engaged: dict[int, bool] = {}
  start = last = None  # seconds since boot
  boot_time = gps_boot_time = None  # unix time
  last_speed: tuple[float, float] | None = None
  last_engaged: tuple[float, bool] | None = None
  mads = False

  try:
    for event in log.Event.read_multiple_bytes(data):
      which = event.which()
      t = event.logMonoTime * 1e-9
      if which == "initData":
        # it's from the start of the route in every segment, so its time doesn't count for this one
        init = event.initData
        info.version, info.branch, info.commit = init.version, init.gitBranch, init.gitCommit
        info.device = str(init.deviceType)
        boot_time = init.wallTimeNanos * 1e-9 - t
        continue
      if start is None:
        start = t
      last = t if last is None else max(last, t)
      second = int(t - start)

      if which == "carState":
        speed = event.carState.vEgo
        if last_speed is not None and 0 < (dt := t - last_speed[0]) <= MAX_SAMPLE_GAP:
          info.distance += abs(speed + last_speed[1]) / 2 * dt
          info.moving_time += dt if abs(speed) > 0.3 else 0.0
        last_speed = (t, speed)
        speeds[second] = speed
      elif which == "selfdriveStateSP":
        mads = event.selfdriveStateSP.mads.enabled
      elif which == "selfdriveState":
        is_engaged = event.selfdriveState.enabled or mads
        if last_engaged is not None and last_engaged[1] and 0 < (dt := t - last_engaged[0]) <= MAX_SAMPLE_GAP:
          info.engaged_time += dt
        last_engaged = (t, is_engaged)
        engaged[second] = is_engaged
      elif which == "carParams":
        info.car = event.carParams.carFingerprint
      elif which in ("gpsLocation", "gpsLocationExternal"):
        gps = getattr(event, which)
        if gps.hasFix:
          info.last_position = (gps.latitude, gps.longitude)
          info.first_position = info.first_position or info.last_position
          gps_boot_time = gps_boot_time or gps.unixTimestampMillis * 1e-3 - t
  except capnp.KjException:
    pass  # the end of the log can be cut off

  if start is not None and last is not None:
    info.length = last - start
    for boot in (gps_boot_time, boot_time):
      if boot is not None and datetime.fromtimestamp(boot + start, UTC).year >= MIN_YEAR:
        info.start = boot + start
        break
    seconds = range(min(int(info.length) + 1, 2 * SEGMENT_SECONDS))
    info.speeds = [speeds.get(s) for s in seconds]
    info.engaged = [engaged.get(s) for s in seconds]
  return info


def qlog_file(segment: Segment) -> Path | None:
  return next((segment.path / f for f in QLOG_FILES if f in segment.sizes), None)


class RouteInfoLoader:
  """
  Reads the qlogs of one route at a time. It's done in another process, since parsing in a thread
  would keep the UI waiting for the interpreter. Poll info, it fills up segment by segment.
  """
  def __init__(self):
    self._lock = threading.Lock()
    self._request = 0
    self._proc: subprocess.Popen | None = None
    self._cache: dict[tuple[Path, float], SegmentInfo] = {}
    self.info = RouteInfo()

  def load(self, route: Route) -> None:
    missing = []
    segments = {}
    for segment in route.segments:
      path = qlog_file(segment)
      if path is None or segment.recording:
        continue
      if (cached := self._cache.get((path, segment.mtime))) is not None:
        segments[segment.number] = cached
      else:
        missing.append((segment, path))

    with self._lock:
      request = self._cancel()
      self.info = RouteInfo(segments, complete=not missing)
    if missing:
      threading.Thread(target=self._run, args=(request, missing), daemon=True).start()

  def cancel(self) -> None:
    """Stop reading, what was read so far stays."""
    with self._lock:
      self._cancel()

  def reset(self) -> None:
    with self._lock:
      self._cancel()
      self.info = RouteInfo()

  def _cancel(self) -> int:
    self._request += 1
    if self._proc is not None:
      self._proc.kill()  # its thread reaps it
      self._proc = None
    return self._request

  def _run(self, request: int, missing: list[tuple[Segment, Path]]) -> None:
    proc = None
    try:
      leave_ui_core()
      proc = subprocess.Popen([sys.executable, "-m", __name__], cwd=BASEDIR, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
      with self._lock:
        if request != self._request:
          return
        self._proc = proc
      assert proc.stdin is not None and proc.stdout is not None
      with proc.stdin:
        proc.stdin.write(json.dumps([str(path) for _, path in missing]))
      for (segment, path), line in zip(missing, proc.stdout, strict=False):
        result = json.loads(line)
        with self._lock:
          if request != self._request:
            return
          if result is not None:
            info = self._cache[(path, segment.mtime)] = SegmentInfo(**result)
            self.info = RouteInfo(self.info.segments | {segment.number: info})
    except Exception:
      with self._lock:
        cancelled = request != self._request
      if not cancelled:
        cloudlog.exception("failed to read the info of a route")
    finally:
      if proc is not None:
        proc.kill()
        if proc.stdout is not None:
          proc.stdout.close()
        proc.wait()
      with self._lock:
        if request == self._request:
          self._proc = None
          self.info = RouteInfo(self.info.segments, complete=True)


def main() -> None:
  """Takes a list of qlogs on stdin, and prints a line for each one."""
  for path in json.load(sys.stdin):
    try:
      result = asdict(parse_qlog(read_log(Path(path))))
    except Exception:
      result = None  # deleted or broken
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
  main()
