"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import bz2
import json
import math
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

import zstandard as zstd

from openpilot.common.basedir import BASEDIR
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import SEGMENT_SECONDS, Route, Segment
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import leave_ui_core

QLOG_FILES = ("qlog.zst", "qlog.bz2", "qlog")
MAX_SAMPLE_GAP = 1.0  # seconds, the car's speed is unknown during longer gaps
MIN_YEAR = 2024  # the clock isn't set yet if it's before this
SAMPLE_RATE = 4  # per second, for what changes quickly
MAX_SET_SPEED = 255  # km/h, means that it isn't set

HARD_BRAKE = -3.0  # m/s^2, for this many samples in a row
HARD_BRAKE_SAMPLES = 2
HARD_BRAKE_END = -2.0  # m/s^2, it's still the same one until it's less than this
TAKEOVER_SAMPLES = 2 * SAMPLE_RATE  # steering and speed that are taken over within this are one takeover

DISENGAGED = "disengaged"
# What it controls. An override isn't here, since it can go on after that
CONTROLS = {DISENGAGED: frozenset(), "engaged": frozenset(("lateral", "longitudinal")), "lat_only": frozenset(("lateral",)),
            "long_only": frozenset(("longitudinal",))}
LEFT_BLINKER = 1
RIGHT_BLINKER = 2


@dataclass(frozen=True)
class Sample:
  """What was going on at one moment, for drawing on top of its frame."""
  speed: float | None = None  # m/s, as the car shows it
  set_speed: float | None = None  # km/h
  status: str = DISENGAGED  # a value of UIStatus
  left_blinker: bool = False
  right_blinker: bool = False
  position: tuple[float, float] | None = None  # latitude, longitude
  road: str = ""
  time: datetime | None = None


@dataclass
class SegmentInfo:
  """What the qlog of a segment says about it."""
  start: float | None = None  # unix time
  length: float = 0.0  # seconds
  distance: float = 0.0  # meters
  moving_time: float = 0.0  # seconds
  engaged_time: float = 0.0  # seconds
  max_speed: float = 0.0  # m/s
  # SAMPLE_RATE values for each second, the last one stays until there's a new one
  speeds: list[float | None] = field(default_factory=list)  # m/s
  set_speeds: list[float | None] = field(default_factory=list)  # km/h
  statuses: list[str | None] = field(default_factory=list)
  blinkers: list[int | None] = field(default_factory=list)
  accelerations: list[float | None] = field(default_factory=list)  # m/s^2, the lowest
  # for each second
  positions: list[tuple[float, float] | None] = field(default_factory=list)
  roads: list[str | None] = field(default_factory=list)
  engaged: list[bool | None] = field(default_factory=list)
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
    return max((s.max_speed for s in self.segments.values()), default=0.0)

  @cached_property
  def engaged_fraction(self) -> float:
    return self._sum("engaged_time") / self.length if self.length > 0 else 0.0

  def _runs(self, attribute: str) -> list[list]:
    """The samples of segments that follow each other, put together. A missing segment starts a new list."""
    runs: list[list] = []
    previous = None
    for number, segment in sorted(self.segments.items()):
      if previous is None or number != previous + 1:
        runs.append([])
      runs[-1] += getattr(segment, attribute)[:SEGMENT_SECONDS * SAMPLE_RATE]
      previous = number
    return runs

  @cached_property
  def takeovers(self) -> int:
    """How often it stopped controlling the steering or the speed."""
    return sum(count_takeovers(run) for run in self._runs("statuses"))

  @cached_property
  def hard_brakes(self) -> int:
    """By anyone, also while it wasn't engaged."""
    return sum(count_hard_brakes(run) for run in self._runs("accelerations"))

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

  def at(self, segment: int, seconds: float) -> Sample | None:
    """What was going on at a time in a segment, None if it isn't known."""
    info = self.segments.get(segment)
    index, second = int(seconds * SAMPLE_RATE), int(seconds)
    if info is None or not 0 <= index < len(info.speeds):
      return None
    blinkers = info.blinkers[index] or 0
    position = info.positions[second]
    return Sample(info.speeds[index], info.set_speeds[index], info.statuses[index] or DISENGAGED,
                  bool(blinkers & LEFT_BLINKER), bool(blinkers & RIGHT_BLINKER),
                  (position[0], position[1]) if position is not None else None, info.roads[second] or "",
                  to_datetime(info.start + seconds) if info.start is not None else None)


def to_datetime(timestamp: float | None) -> datetime | None:
  return None if timestamp is None else datetime.fromtimestamp(timestamp, UTC).astimezone()


def count_takeovers(statuses: Sequence[str | None]) -> int:
  count = 0
  last = -TAKEOVER_SAMPLES
  controls: frozenset[str] = frozenset()
  for i, status in enumerate(statuses):
    if status is None or (now := CONTROLS.get(status)) is None:
      continue
    if controls - now:
      if i - last >= TAKEOVER_SAMPLES:
        count += 1
      last = i
    controls = now
  return count


def count_hard_brakes(accelerations: Sequence[float | None]) -> int:
  count = samples = 0
  braking = False
  for acceleration in accelerations:
    samples = samples + 1 if acceleration is not None and acceleration <= HARD_BRAKE else 0
    if samples >= HARD_BRAKE_SAMPLES and not braking:
      braking = True
      count += 1
    elif acceleration is None or acceleration > HARD_BRAKE_END:
      braking = False
  return count


def read_log(path: Path) -> bytes:
  data = path.read_bytes()
  if path.suffix == ".zst":
    with zstd.ZstdDecompressor().stream_reader(data) as reader:
      return reader.read()
  return bz2.decompress(data) if path.suffix == ".bz2" else data


def fill(values: dict[int, Any], count: int) -> list:
  """A list with each value repeated until the next one."""
  filled, value = [], None
  for i in range(count):
    value = values.get(i, value)
    filled.append(value)
  return filled


def get_status(state, mads, override_longitudinal: bool) -> str:
  """The same as UIStateSP.update_status, which can't be imported without starting to listen to all services."""
  enabled = state.enabled
  if str(state.state) == "preEnabled":
    return "override"
  if str(state.state) == "overriding" and (mads is None or not mads.available or override_longitudinal):
    return "override"
  if mads is not None and str(mads.state) in ("paused", "overriding"):
    return "override"
  if mads is None or not mads.available:
    return "engaged" if enabled else DISENGAGED
  if mads.enabled:
    return "engaged" if enabled else "lat_only"
  return "long_only" if enabled else DISENGAGED


def parse_qlog(data: bytes) -> SegmentInfo:
  # only needed in the process that reads the logs
  import capnp
  from openpilot.cereal import log

  info = SegmentInfo()
  samples: dict[str, dict[int, Any]] = {name: {} for name in ("speeds", "set_speeds", "statuses", "blinkers", "accelerations", "engaged", "positions", "roads")}
  start = last = None  # seconds since boot
  boot_time = gps_boot_time = None  # unix time
  last_speed: tuple[float, float] | None = None
  last_engaged: tuple[float, bool] | None = None
  mads = None
  override_longitudinal = has_cluster_speed = False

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
      second, index = int(t - start), int((t - start) * SAMPLE_RATE)

      if which == "carState":
        car_state = event.carState
        speed = car_state.vEgo
        if last_speed is not None and 0 < (dt := t - last_speed[0]) <= MAX_SAMPLE_GAP:
          info.distance += abs(speed + last_speed[1]) / 2 * dt
          info.moving_time += dt if abs(speed) > 0.3 else 0.0
        last_speed = (t, speed)
        has_cluster_speed = has_cluster_speed or car_state.vEgoCluster != 0.0
        shown_speed = max(0.0, car_state.vEgoCluster if has_cluster_speed else speed)
        info.max_speed = max(info.max_speed, shown_speed)
        set_speed = car_state.vCruiseCluster
        samples["speeds"][index] = shown_speed
        samples["set_speeds"][index] = set_speed if 0 < set_speed < MAX_SET_SPEED else None
        samples["accelerations"][index] = min(car_state.aEgo, samples["accelerations"].get(index, math.inf))
        samples["blinkers"][index] = LEFT_BLINKER * car_state.leftBlinker + RIGHT_BLINKER * car_state.rightBlinker
      elif which == "selfdriveStateSP":
        mads = event.selfdriveStateSP.mads
      elif which == "onroadEvents":
        override_longitudinal = any(e.overrideLongitudinal for e in event.onroadEvents)
      elif which == "selfdriveState":
        is_engaged = event.selfdriveState.enabled or (mads is not None and mads.enabled)
        if last_engaged is not None and last_engaged[1] and 0 < (dt := t - last_engaged[0]) <= MAX_SAMPLE_GAP:
          info.engaged_time += dt
        last_engaged = (t, is_engaged)
        samples["engaged"][second] = is_engaged
        samples["statuses"][index] = get_status(event.selfdriveState, mads, override_longitudinal)
      elif which == "liveMapDataSP":
        samples["roads"][second] = event.liveMapDataSP.roadName
      elif which == "carParams":
        info.car = event.carParams.carFingerprint
      elif which in ("gpsLocation", "gpsLocationExternal"):
        gps = getattr(event, which)
        if gps.hasFix:
          info.last_position = samples["positions"][second] = (gps.latitude, gps.longitude)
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
    seconds = min(int(info.length) + 1, 2 * SEGMENT_SECONDS)
    for name, values in samples.items():
      rate = 1 if name in ("engaged", "positions", "roads") else SAMPLE_RATE
      setattr(info, name, fill(values, seconds * rate))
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
