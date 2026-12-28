import time
from pathlib import Path

import zstandard as zstd

from openpilot.cereal import log
from openpilot.common.parameterized import parameterized
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import (
  SAMPLE_RATE, RouteInfo, RouteInfoLoader, SegmentInfo, count_hard_brakes, count_takeovers, parse_qlog, read_log,
)
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import find_routes
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.tests.test_route_library import ROUTE, TempDirTestCase

START = 1.75e9  # unix time
BOOT = 1000.0  # seconds from boot to the start of the route


def event(which: str, t: float, **fields) -> bytes:
  msg = log.Event.new_message(logMonoTime=int(t * 1e9))
  struct = msg.init(which)
  for name, value in fields.items():
    setattr(struct, name, value)
  return msg.to_bytes()


def make_qlog(segment: int = 0, seconds: int = 10, speed: float = 20.0, wall_time: float = START, gps: bool = False) -> bytes:
  start = BOOT + segment * 60
  data = [event("initData", BOOT - 5, version="1.2.3", gitBranch="test", gitCommit="abcdef0123456", deviceType="tizi",
                wallTimeNanos=int((wall_time - 5) * 1e9)),
          event("sentinel", start), event("carParams", start, carFingerprint="TEST_CAR")]
  for i in range(seconds * 10 + 1):
    t = start + i / 10
    data.append(event("carState", t, vEgo=speed, vCruiseCluster=100.0 if i < 80 else 255.0, leftBlinker=i == 0, rightBlinker=i >= 50))
    data.append(event("selfdriveState", t, enabled=i >= seconds * 5))
  if gps:
    data.append(event("gpsLocation", start + 1, hasFix=False, latitude=1.0))
    data.append(event("gpsLocation", start + 2, hasFix=True, latitude=2.0, longitude=3.0, unixTimestampMillis=int((START + 102) * 1e3)))
    data.append(event("gpsLocation", start + 3, hasFix=True, latitude=4.0, longitude=5.0, unixTimestampMillis=int((START + 103) * 1e3)))
  return b"".join(data)


class TestRouteInfo(TempDirTestCase):
  def test_parse(self):
    info = parse_qlog(make_qlog())
    assert (info.version, info.branch, info.device, info.car) == ("1.2.3", "test", "tizi", "TEST_CAR")
    assert info.start is not None and abs(info.start - START) < 0.01
    assert abs(info.length - 10) < 0.01
    assert abs(info.distance - 200) < 0.1
    assert abs(info.engaged_time - 5) < 0.11
    assert info.speeds[3 * SAMPLE_RATE] == 20.0 and info.max_speed == 20.0
    assert info.statuses[3 * SAMPLE_RATE] == "disengaged" and info.statuses[7 * SAMPLE_RATE] == "engaged"
    assert info.set_speeds[3 * SAMPLE_RATE] == 100.0
    assert info.engaged[3] is False and info.engaged[7] is True
    assert info.first_position is None

  def test_gps(self):
    info = parse_qlog(make_qlog(gps=True))
    assert info.first_position == (2.0, 3.0) and info.last_position == (4.0, 5.0)
    assert info.start is not None and abs(info.start - (START + 100)) < 0.01  # more reliable than the device's clock

  def test_later_segment(self):
    # initData is a copy from the start of the route
    info = parse_qlog(make_qlog(segment=3))
    assert info.start is not None and abs(info.start - (START + 180)) < 0.01
    assert abs(info.length - 10) < 0.01

  def test_clock_not_set(self):
    assert parse_qlog(make_qlog(wall_time=1000)).start is None

  def test_cut_off_log(self):
    data = make_qlog()
    info = parse_qlog(data[:len(data) // 2 + 3])
    assert info.car == "TEST_CAR" and 0 < info.length < 10
    assert parse_qlog(b"") == SegmentInfo()

  def test_takeovers(self):
    second = SAMPLE_RATE
    on, off, steering, override = (["engaged"] * 5 * second, ["disengaged"] * 5 * second, ["lat_only"] * 5 * second, ["override"] * 5 * second)
    for statuses, count in (([], 0), ([None] * 9, 0), (off + on, 0), (on + off, 1), (on + off + on + off, 2),
                            (on + override + on, 0), (on + override + off, 1),  # pressing the gas isn't one by itself
                            (on + steering, 1), (steering + on, 0), (on + steering + off, 2),
                            (on + ["lat_only"] * second + off, 1), (on + [None] * second + off, 1)):
      with self.subTest(statuses=statuses[::second]):
        assert count_takeovers(statuses) == count

  def test_hard_brakes(self):
    for accelerations, count in (([], 0), ([None, -4.0, None, -4.0], 0), ([0.0, -4.0, 0.0], 0), ([-4.0, -2.5, -4.0], 0), ([-3.0, -3.0], 1),
                                 ([-4.0, -4.0, -2.5, -4.0, -4.0, 0.0], 1), ([-4.0, -4.0, 0.0, -4.0, -4.0], 2), ([-2.9] * 20, 0)):
      with self.subTest(accelerations=accelerations):
        assert count_hard_brakes(accelerations) == count

  def test_counts_across_segments(self):
    length = 60 * SAMPLE_RATE
    ends = SegmentInfo(statuses=["engaged"] * (length + 3), accelerations=[0.0] * (length - 1) + [-4.0])
    starts = SegmentInfo(statuses=["disengaged"] * length, accelerations=[-4.0] * 3 + [0.0] * (length - 3))
    info = RouteInfo({4: starts, 3: ends})
    assert (info.takeovers, info.hard_brakes) == (1, 1)
    info = RouteInfo({5: starts, 3: ends})  # what happened in between isn't known
    assert (info.takeovers, info.hard_brakes) == (0, 1)

  def test_parse_accelerations(self):
    data = b"".join(event("carState", BOOT + i / 10, vEgo=20.0, aEgo=-5.0 if 20 <= i < 30 else 0.0) for i in range(100))
    info = parse_qlog(data)
    assert min(a for a in info.accelerations if a is not None) == -5.0
    assert RouteInfo({0: info}).hard_brakes == 1

  def add_qlog(self, number: int, data: bytes) -> Path:
    path = self.add_segment(f"{ROUTE}--{number}", "qlog.zst", "qcamera.ts")
    (path / "qlog.zst").write_bytes(zstd.compress(data))
    return path

  def load(self, loader: RouteInfoLoader):
    route, = find_routes([(self.root, False)])
    loader.load(route)
    end = time.monotonic() + 30
    while not loader.info.complete and time.monotonic() < end:
      time.sleep(0.01)
    assert loader.info.complete
    return loader.info

  def test_loader(self):
    path = self.add_qlog(0, make_qlog(gps=True))
    assert read_log(path / "qlog.zst") == make_qlog(gps=True)
    self.add_qlog(1, b"")
    (self.root / f"{ROUTE}--1" / "qlog.zst").write_bytes(b"broken")
    self.add_qlog(2, make_qlog(segment=2, speed=10.0))
    self.add_segment(f"{ROUTE}--3", "qcamera.ts")  # has no log

    loader = RouteInfoLoader()
    info = self.load(loader)
    assert sorted(info.segments) == [0, 2]
    assert abs(info.distance - 300) < 0.2 and abs(info.average_speed - 15) < 0.1 and info.max_speed == 20.0
    assert abs(info.engaged_fraction - 0.5) < 0.02
    assert info.software == "1.2.3 test abcdef01"
    assert info.engaged_spans == [(0, 5, 11), (2, 5, 11)]
    sample = info.at(0, 7.5)
    assert sample is not None and (sample.speed, sample.status, sample.set_speed, sample.position) == (20.0, "engaged", 100.0, (4.0, 5.0))
    assert sample.right_blinker and not sample.left_blinker
    assert sample.time is not None and abs(sample.time.timestamp() - (START + 107.5)) < 0.01
    sample = info.at(2, 9)
    assert sample is not None and (sample.speed, sample.set_speed, sample.position) == (10.0, None, None)
    assert info.at(1, 0) is info.at(0, 99) is info.at(0, -1) is None

  def test_cancel(self):
    self.add_qlog(0, make_qlog())
    route, = find_routes([(self.root, False)])
    loader = RouteInfoLoader()
    loader.load(route)
    loader.cancel()
    time.sleep(0.2)
    assert loader.info.segments == {}
    assert self.load(loader).segments  # can be loaded again

  @parameterized.expand([("qlog.bz2",), ("qlog",)])
  def test_other_formats(self, file):
    import bz2
    path = self.root / file
    path.write_bytes(bz2.compress(b"data") if file.endswith(".bz2") else b"data")
    assert read_log(path) == b"data"
