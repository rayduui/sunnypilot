import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from openpilot.common.parameterized import parameterized
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import camera_file, find_routes, format_clock, next_playable, segment_at_time
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import (
  FALLBACK_SIZE, PlayerState, VideoPlayer, ffmpeg_command, find_keyframe, output_size, video_filter,
)

ROUTE = "0000001a--c20ba54385"


class TempDirTestCase(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)

  def add_segment(self, folder: str, *files: str, mtime: float = 1e9) -> Path:
    path = self.root / folder
    path.mkdir(parents=True)
    for file in files or ("rlog.zst", "qcamera.ts"):
      (path / file).touch()
    os.utime(path, (mtime, mtime))
    return path


class TestRouteLibrary(TempDirTestCase):
  def find(self, external: bool = False):
    return find_routes([(self.root, external)])

  def test_groups_segments(self):
    for i in (10, 0, 2):
      self.add_segment(f"{ROUTE}--{i}", "rlog.zst", "qcamera.ts", "fcamera.hevc")
    route, = self.find()
    assert route.name == ROUTE
    assert [s.number for s in route.segments] == [0, 2, 10]
    assert route.cameras == ["qcamera", "fcamera"]
    assert route.duration == 11 * 60

  def test_ignores_other_folders(self):
    for folder in ("boot", "clips", "crash", ".hidden--0", "boot/0", "clips/1"):
      self.add_segment(folder)
    self.add_segment("empty--0", "notes.txt")
    (self.root / "file--0").touch()
    assert self.find() == []

  def test_nested_folders(self):
    self.add_segment(f"{ROUTE}/0")
    self.add_segment(f"{ROUTE}/1")
    self.add_segment(f"{ROUTE}/other")
    self.add_segment("0000001b--1234567890/0")  # a route id can be all digits
    routes = {r.name: [s.number for s in r.segments] for r in self.find()}
    assert routes == {ROUTE: [0, 1], "0000001b--1234567890": [0]}

  def test_newest_first(self):
    self.add_segment("0000001a--aaaaaaaaaa--0", mtime=1e9)
    self.add_segment("0000001b--bbbbbbbbbb--0", mtime=1.2e9)
    self.add_segment("0000001b--bbbbbbbbbb--1", mtime=1.1e9)
    self.add_segment("2024-05-06--07-08-09--0", mtime=1)
    routes = self.find()
    assert [r.name for r in routes] == ["2024-05-06--07-08-09", "0000001b--bbbbbbbbbb", "0000001a--aaaaaaaaaa"]
    assert routes[0].start_time == datetime(2024, 5, 6, 7, 8, 9)
    assert routes[1].start_time == datetime.fromtimestamp(1.1e9)

  def test_skips_gaps_and_locked_segments(self):
    self.add_segment(f"{ROUTE}--3")
    self.add_segment(f"{ROUTE}--5", "qcamera.ts", "rlog.lock")
    self.add_segment(f"{ROUTE}--6", "rlog.zst")
    self.add_segment(f"{ROUTE}--7")
    route, = self.find()
    assert route.recording

    def playable(number, camera="qcamera"):
      segment = next_playable(route, number, camera)
      return segment.number if segment else None
    assert [playable(n) for n in (0, 3, 4, 5, 7, 8)] == [3, 3, 7, 7, 7, None]
    assert playable(0, "fcamera") is None

  def test_segment_at_time(self):
    self.add_segment(f"{ROUTE}--3")
    self.add_segment(f"{ROUTE}--5")
    route, = self.find()
    numbers = [s.number if s else None for s in (segment_at_time(route, t) for t in (-1, 0, 59.9, 60, 120, 180))]
    assert numbers == [None, 3, 3, None, 5, None]
    assert route.time_of(route.segments[1]) == 120

  def test_camera_file(self):
    path = self.add_segment(f"{ROUTE}--0", "fcamera.hevc")
    segment = self.find()[0].segments[0]
    assert camera_file(segment, "fcamera") == path / "fcamera.hevc"
    assert camera_file(segment, "qcamera") is None

  def test_external(self):
    self.add_segment(f"in/{ROUTE}--0")
    self.add_segment(f"in/{ROUTE}--1")
    self.add_segment(f"ex/{ROUTE}--1")
    self.add_segment("ex/0000001b--bbbbbbbbbb--0")
    routes = {r.name: r for r in find_routes([(self.root / "in", False), (self.root / "ex", True)])}
    assert not routes[ROUTE].external and len(routes[ROUTE].segments) == 2
    assert routes["0000001b--bbbbbbbbbb"].external

  def test_missing_and_unreadable_folders(self):
    assert find_routes([(self.root / "missing", False)]) == []
    self.add_segment(f"{ROUTE}--0")
    locked = self.add_segment(f"{ROUTE}--1")
    locked.chmod(0)
    self.addCleanup(locked.chmod, 0o755)
    assert self.find()[0].segments[0].number == 0

  @parameterized.expand([(0, "0:00"), (59.9, "0:59"), (61, "1:01"), (3600, "1:00:00"), (3661, "1:01:01"), (-5, "0:00")])
  def test_format_clock(self, seconds, expected):
    assert format_clock(seconds) == expected


def hevc(frames: int, gop: int, frame_size: int) -> bytes:
  """The structure of raw HEVC: parameter sets, then one slice per frame."""
  data = b"".join(b"\x00\x00\x00\x01" + bytes([t << 1, 1]) + b"\xff" * 8 for t in (32, 33, 34))
  for i in range(frames):
    data += b"\x00\x00\x01" + bytes([(19 if i % gop == 0 else 1) << 1, 1, 0x80]) + b"\xff" * frame_size
  return data


class TestVideoPlayer(TempDirTestCase):
  def test_output_size(self):
    assert output_size(None) == FALLBACK_SIZE
    assert output_size((526, 330)) == (1052, 660)  # smoothed by ffmpeg, since the UI draws without
    width, height = output_size((1928, 1208))
    assert width == 1344 and height % 2 == 0 and abs(width / height - 1928 / 1208) < 0.01

  def test_native_size_is_not_scaled(self):
    assert output_size((1344, 760)) == (1344, 760) and video_filter((1344, 760)) == "null"

  def test_unknown_size_is_padded(self):
    assert "pad=960:540" in video_filter(None)
    assert "pad" not in video_filter((526, 330))

  @parameterized.expand([("qcamera.ts", "1"), ("fcamera.hevc", "2")])
  def test_command(self, file, threads):
    cmd = ffmpeg_command(Path(file), 12.5, (526, 330))
    assert "-an" in cmd and "-re" in cmd
    assert cmd[cmd.index("-threads") + 1] == threads
    assert cmd[cmd.index("-ss") + 1] == "12.500"
    assert cmd.index("-ss") < cmd.index("-i")
    assert "-ss" not in ffmpeg_command(Path(file), 0, (526, 330))

  def test_single_frame_command(self):
    cmd = ffmpeg_command(Path("qcamera.ts"), 0, None, single_frame=True)
    assert "-re" not in cmd
    assert cmd[cmd.index("-frames:v") + 1] == "1"

  @parameterized.expand([(10,), (100_003,)])  # within a chunk, and with frames split between chunks
  def test_find_keyframe(self, frame_size):
    data = hevc(60, 20, frame_size)
    for start, expected in ((0, 0), (0.95, 0), (1, 1), (2.7, 2), (99, 2)):
      keyframe = find_keyframe(io.BytesIO(data), start)
      assert keyframe is not None
      header_size, offset, position = keyframe
      assert position == expected
      assert header_size == 3 * 14
      assert data[offset:offset + 4] == b"\x00\x00\x01" + bytes([19 << 1])
    assert find_keyframe(io.BytesIO(b"not a video"), 1) is None

  def wait_for(self, player: VideoPlayer, *states: PlayerState):
    end = time.monotonic() + 10
    while player.snapshot().state not in states and time.monotonic() < end:
      time.sleep(0.01)
    assert player.snapshot().state in states, player.snapshot().state
    return player.snapshot()

  def test_broken_file(self):
    path = self.root / "qcamera.ts"
    path.write_bytes(b"not a video")
    player = VideoPlayer()
    self.addCleanup(player.close)
    player.start(path)
    assert self.wait_for(player, PlayerState.ERROR).error is not None

  @unittest.skipIf(shutil.which("ffmpeg") is None, "needs ffmpeg")
  def test_playback(self):
    path = self.root / "qcamera.ts"
    try:
      subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "64x48", "-r", "20", "-i", "pipe:0", "-g", "10", str(path)],
                     input=bytes(64 * 48 * 3 // 2) * 60, check=True, capture_output=True)
    except subprocess.CalledProcessError:
      self.skipTest("this ffmpeg can't encode")

    player = VideoPlayer()
    self.addCleanup(player.close)
    player.start(path, 1.0, paused=True)
    shown = self.wait_for(player, PlayerState.PAUSED)
    assert shown.position == 1.0 and shown.frame is not None and shown.size == (128, 96) and len(shown.frame) == 128 * 96 * 3 // 2

    player.resume()
    self.wait_for(player, PlayerState.PLAYING)
    proc = player._proc
    assert proc is not None
    player.start(path, 2.5)  # replaces the first one
    assert self.wait_for(player, PlayerState.ENDED).position > 2.5
    assert proc.poll() is not None

    player.start(path)
    self.wait_for(player, PlayerState.PLAYING)
    proc = player._proc
    assert proc is not None
    player.close()
    assert proc.poll() is not None
    assert player.snapshot().state == PlayerState.IDLE and player.snapshot().frame is None
