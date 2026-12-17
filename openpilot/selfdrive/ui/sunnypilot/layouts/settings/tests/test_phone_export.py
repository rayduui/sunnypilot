import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openpilot.common.basedir import BASEDIR
from openpilot.common.parameterized import parameterized
from openpilot.selfdrive.ui.sunnypilot.layouts.settings import phone_export
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.overlay_export import OverlayJob, frame_times, output_size
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.phone_export import ExportActivity, PhoneExport, get_parts, parse_range, parse_spec, remux_command
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import RouteInfo, parse_qlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import find_routes
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.tests.test_route_info import make_qlog
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.tests.test_route_library import ROUTE, TempDirTestCase

VIDEO = bytes(range(256)) * 1000
SPEC = {"camera": "qcamera", "start": 0, "end": 60, "items": [], "small": False, "sound": True, "utc_offset": 480}


def make_video(path: Path, seconds: int) -> None:
  try:
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "64x48", "-r", "20", "-i", "pipe:0"]
    subprocess.run([*cmd, "-c:v", "libx264", "-bf", "0", "-g", "10", str(path)], input=bytes(64 * 48 * 3 // 2) * 20 * seconds, check=True, capture_output=True)
  except (OSError, subprocess.CalledProcessError) as e:
    raise unittest.SkipTest("needs an ffmpeg that can encode") from e


def count_frames(path: Path) -> int:
  output = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets",
                                    "-of", "csv=p=0", str(path)])
  return int(output.strip().strip(b","))


class TestPhoneExport(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.add_segment(f"routes/{ROUTE}--0", "qcamera.ts", "fcamera.hevc")
    self.add_segment(f"routes/{ROUTE}--2", "qcamera.ts")
    self.add_segment(f"routes/{ROUTE}--3", "qcamera.ts", "rlog.lock")
    (self.root / "routes" / f"{ROUTE}--0" / "secret").write_text("secret")
    self.route, = find_routes([(self.root / "routes", False)])
    self.info = RouteInfo({0: parse_qlog(make_qlog(gps=True))}, complete=True)

  def export(self) -> PhoneExport:
    export = PhoneExport(self.route, 0, "127.0.0.1", lambda: self.info, True, self.root / "export")
    self.addCleanup(export.stop)
    return export

  def fake_run(self, export: PhoneExport, success: bool = True):
    def run(e):
      export.path_of(e.spec.id).write_bytes(VIDEO)
      return success
    patch = mock.patch.object(export, "_run", side_effect=run)
    patch.start()
    self.addCleanup(patch.stop)

  def get(self, url: str, data: bytes | None = None, **headers):
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=10) as response:
      return response.status, response.headers, response.read()

  def get_error(self, url: str, data: bytes | None = None, **headers) -> int:
    with self.assertRaises(urllib.error.HTTPError) as e:
      self.get(url, data, **headers)
    e.exception.close()
    return e.exception.code

  def request(self, export: PhoneExport, **changes) -> str:
    return json.loads(self.get(f"{export.url}export", json.dumps(SPEC | changes).encode())[2])["id"]

  def prepare(self, export: PhoneExport, **changes) -> tuple[str, str]:
    """The id, and the state it ended in."""
    export_id = self.request(export, **changes)
    end = time.monotonic() + 60
    while time.monotonic() < end:
      state = json.loads(self.get(f"{export.url}status/{export_id}")[2])["state"]
      if state != "waiting":
        return export_id, state
      time.sleep(0.01)
    raise AssertionError("not prepared in time")

  @parameterized.expand([
    ({},), ({"items": ["speed", "time"]},), ({"camera": "fcamera"},), ({"start": 30, "end": 180},), ({"utc_offset": "x"},),
  ])
  def test_valid_specs(self, changes):
    assert parse_spec(self.route, SPEC | changes) is not None

  @parameterized.expand([
    ({"camera": "dcamera"},), ({"camera": "../secret"},), ({"camera": None},), ({"start": -1},), ({"start": 60},), ({"end": 241},), ({"end": 1.5},),
    ({"start": True},), ({"items": ["other"]},), ({"items": "speed"},), ({"items": [[]]},), ({"start": 60, "end": 120},), ({"camera": "fcamera", "start": 60},),
  ])
  def test_invalid_specs(self, changes):
    assert parse_spec(self.route, SPEC | changes) is None

  def test_overlay_limit(self):
    with mock.patch.object(phone_export, "MAX_OVERLAY_SECONDS", 100):
      assert parse_spec(self.route, SPEC | {"end": 180}) is not None
      assert parse_spec(self.route, SPEC | {"end": 180, "items": ["speed"]}) is None

  def test_parts(self):
    spec = parse_spec(self.route, SPEC | {"start": 50, "end": 240})
    assert spec is not None
    # not the missing one, and not the one being recorded
    assert [(s.number, start, duration) for s, start, duration in get_parts(self.route, spec)] == [(0, 50, 10), (2, 0, 60)]

  def test_page(self):
    export = self.export()
    assert export.activity == ExportActivity.WAITING
    status, headers, body = self.get(export.url)
    assert status == 200 and headers.get_content_type() == "text/html"
    assert b'"duration": 240' in body and b"/*CONFIG*/" not in body
    assert export.activity == ExportActivity.CONNECTED

  def test_info(self):
    export = self.export()
    info = json.loads(self.get(f"{export.url}info")[2])
    assert info["complete"] and info["car"] == "TEST CAR" and len(info["samples"]) == 240
    assert info["samples"][7][:3] == [20.0, 100.0, "engaged"] and info["samples"][100] is None
    self.info = RouteInfo()
    assert not json.loads(self.get(f"{export.url}info")[2])["complete"]

  def test_data_files(self):
    export = self.export()
    _, headers, body = self.get(f"{export.url}data/0-60.gpx")
    assert "attachment" in headers["Content-Disposition"] and body.count(b"<trkpt") == 9 and b'lat="4.000000" lon="5.000000"' in body
    lines = self.get(f"{export.url}data/5-8.csv")[2].decode().splitlines()
    assert len(lines) == 4 and lines[1].split(",")[1:6] == ["4.0", "5.0", "72.0", "100", "engaged"]
    for name in ("0-241.gpx", "5-5.csv", "0-60.txt", "a-b.csv", "0-60.gpx/../secret"):
      assert self.get_error(f"{export.url}data/{name}") == 404

  def test_only_serves_the_drive(self):
    export = self.export()
    base = export.url.rsplit("/", 2)[0]
    token = export.url.split("/")[3]
    for path in ("/", "/wrong/", f"/{token[:-1]}/", f"/{token}", "/wrong/info", f"/{token}/video/", f"/{token}/video/qcamera", f"/{token}/status/x",
                 f"/{token}/video/../routes/{ROUTE}--0/secret", f"/{token}/secret", f"/{token}/frame/dcamera/0.jpg", f"/{token}/frame/secret/0.jpg",
                 f"/{token}/frame/qcamera/70.jpg", "/%F0%9F%98%80/"):
      assert self.get_error(base + path) == 404, path
    assert self.get_error(f"{base}/wrong/export", json.dumps(SPEC).encode()) == 404
    for data in (b"", b"{", b"[]", b"x" * 20_000, json.dumps(SPEC | {"camera": "secret"}).encode()):
      assert self.get_error(f"{export.url}export", data) == 400
    assert not export._exports

  def test_download(self):
    export = self.export()
    self.fake_run(export)
    export_id, state = self.prepare(export)
    assert state == "ready" and self.request(export) == export_id  # isn't made again
    url = f"{export.url}video/{export_id}"
    status, headers, body = self.get(url)
    assert status == 200 and body == VIDEO and headers.get_content_type() == "video/mp4"
    assert headers["Content-Disposition"] == 'attachment; filename="2025-06-15_23-08-20_qcamera.mp4"'  # the phone's time
    # phones read videos in parts
    status, headers, body = self.get(url, Range="bytes=100-199")
    assert status == 206 and body == VIDEO[100:200] and headers["Content-Range"] == f"bytes 100-199/{len(VIDEO)}"
    assert self.get_error(url, Range=f"bytes={len(VIDEO)}-") == 416

  def test_failure_can_be_retried(self):
    export = self.export()
    self.fake_run(export, success=False)
    export_id, state = self.prepare(export)
    assert state == "failed" and not export.path_of(export_id).exists()
    self.fake_run(export)
    assert self.prepare(export) == (export_id, "ready")

  def test_cancel(self):
    export = self.export()
    with mock.patch.object(phone_export, "remux_command", return_value=["sleep", "60"]):
      export_id = self.request(export)
      end = time.monotonic() + 5
      while not export._procs and time.monotonic() < end:
        time.sleep(0.01)
      proc, = export._procs
      self.get(f"{export.url}cancel/{export_id}", b"")
      assert proc.wait(5) != 0
    assert self.get_error(f"{export.url}status/{export_id}") == 404
    assert self.get_error(f"{export.url}cancel/{export_id}", b"") == 404
    self.fake_run(export)
    assert self.prepare(export) == (export_id, "ready")

  def test_no_space(self):
    export = self.export()
    with mock.patch.object(phone_export, "has_space", return_value=False):
      assert self.prepare(export)[1] == "no_space"

  def test_big_exports_keep_the_drives(self):
    usage = SimpleNamespace(total=100e9, free=11e9)
    with mock.patch.object(phone_export.shutil, "disk_usage", return_value=usage):
      assert phone_export.has_space(self.root, 100_000_000)
      assert phone_export.has_space(self.root, 900_000_000)
      assert not phone_export.has_space(self.root, 2_000_000_000)  # the deleter would start

  def test_removes_the_oldest(self):
    export = self.export()
    self.fake_run(export)
    with mock.patch.object(phone_export, "CACHE_SIZE", -1):
      first, _ = self.prepare(export, start=0)
      second, _ = self.prepare(export, start=1)
    assert self.get_error(f"{export.url}video/{first}") == 404
    assert self.get(f"{export.url}video/{second}")[0] == 200
    assert self.prepare(export, start=0) == (first, "ready")  # again

  def test_stop(self):
    export = self.export()
    with mock.patch.object(phone_export, "remux_command", return_value=["sleep", "60"]):
      self.request(export)
      end = time.monotonic() + 5
      while not export._procs and time.monotonic() < end:
        time.sleep(0.01)
      proc, = export._procs
      export.stop()
      assert proc.wait(5) != 0
    end = time.monotonic() + 5
    while export._folder.exists() and time.monotonic() < end:
      time.sleep(0.01)
    assert not export._folder.exists()
    with self.assertRaises(OSError):
      self.get(export.url)

  @parameterized.expand([
    ("bytes=0-", (0, 100)), ("bytes=10-19", (10, 20)), ("bytes=90-200", (90, 100)), ("bytes=-10", (90, 100)), ("bytes=-200", (0, 100)),
    ("bytes=100-", None), ("bytes=20-10", None), ("bytes=-", None), ("bytes=0-1,5-6", None), ("other", None),
  ])
  def test_parse_range(self, header, expected):
    assert parse_range(header, 100) == expected

  def test_command(self):
    spec = parse_spec(self.route, SPEC | {"camera": "fcamera"})
    silent = parse_spec(self.route, SPEC | {"sound": False})
    sound = parse_spec(self.route, SPEC)
    assert spec is not None and silent is not None and sound is not None
    cmd = remux_command(spec, "pipe:0", self.root / "out.mp4", 0, 60, [])
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1" and cmd[cmd.index("-c") + 1] == "copy"
    assert "0:a:0?" in remux_command(sound, "list", self.root / "out.mp4", 0, 60, [])
    assert "0:a:0?" not in remux_command(silent, "list", self.root / "out.mp4", 0, 60, [])

  def test_remux(self):
    for number in (0, 2):
      make_video(self.root / "routes" / f"{ROUTE}--{number}" / "qcamera.ts", 4)
    export = self.export()
    export_id, state = self.prepare(export, end=180)
    assert state == "ready"
    assert count_frames(export.path_of(export_id)) == 160
    assert self.prepare(export, camera="fcamera")[1] == "failed"  # an empty file
    assert self.get(f"{export.url}frame/qcamera/1.jpg")[2].startswith(b"\xff\xd8")

  def test_overlay(self):
    make_video(self.root / "routes" / f"{ROUTE}--0" / "qcamera.ts", 4)
    export = self.export()
    export_id, state = self.prepare(export, start=1, end=3, items=list(phone_export.EXPORT_ITEMS))
    assert state == "ready"
    assert count_frames(export.path_of(export_id)) == 40
    pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(export.path_of(export_id)), "-frames:v", "1", "-pix_fmt", "gray",
                                      "-f", "rawvideo", "pipe:1"])
    assert len(pixels) == 128 * 96 and max(pixels) > 150  # the source is black


class TestOverlay(TempDirTestCase):
  def test_output_size(self):
    assert output_size(526, 330, True, False) == (1052, 660)
    assert output_size(1928, 1208, False, False) == (1928, 1208)
    assert output_size(1928, 1208, False, True) == (1280, 802)
    assert output_size(1000, 600, False, True) == (1000, 600)

  def test_frame_times(self):
    times = frame_times([(0, 59.5, 0.5), (2, 0.0, 1.0)])
    assert len(times) == 30 and times[0] == (0, 59.5) and times[10] == (2, 0.0)

  def test_job(self):
    job = OverlayJob(["a"], [(0, 1.0, 2.0)], {"0": asdict(parse_qlog(b""))}, "out", "", ["speed"], True)
    assert OverlayJob(**json.loads(job.to_json())).segments == job.segments

  def test_hud_matches_the_onroad_ui(self):
    # in its own process, since it needs the UI
    code = """
from openpilot.selfdrive.ui.onroad.augmented_road_view import BORDER_COLORS
from openpilot.selfdrive.ui.onroad.hud_renderer import COLORS
from openpilot.selfdrive.ui.sunnypilot.layouts.settings import drive_hud as hud
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.phone_export import EXPORT_ITEMS
rgba = lambda c: (c.r, c.g, c.b, c.a)
assert {s.value: rgba(c) for s, c in BORDER_COLORS.items()} == {s: rgba(c) for s, c in hud.STATUS_COLORS.items()}
assert [rgba(c) for c in (COLORS.ENGAGED, COLORS.DISENGAGED, COLORS.GREY, COLORS.DARK_GREY, COLORS.BLACK_TRANSLUCENT, COLORS.BORDER_TRANSLUCENT)] == \\
       [rgba(c) for c in (hud.MAX_ENGAGED_COLOR, hud.MAX_DISENGAGED_COLOR, hud.MAX_UNSET_COLOR, hud.SET_SPEED_UNSET_COLOR, hud.BOX_COLOR, hud.BOX_BORDER_COLOR)]
assert set(EXPORT_ITEMS) == set(hud.HudItem)
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=BASEDIR, env=os.environ | {"BIG": "1"}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


