import json
import shutil
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

from openpilot.common.parameterized import parameterized
from openpilot.selfdrive.ui.sunnypilot.layouts.settings import phone_export
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.phone_export import ClipState, ExportActivity, PhoneExport, make_clips, parse_range, remux_command
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import find_routes
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.tests.test_route_library import ROUTE, TempDirTestCase

VIDEO = bytes(range(256)) * 1000


class TestPhoneExport(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.add_segment(f"routes/{ROUTE}--0", "qcamera.ts", "fcamera.hevc")
    self.add_segment(f"routes/{ROUTE}--2", "qcamera.ts")
    self.add_segment(f"routes/{ROUTE}--3", "qcamera.ts", "rlog.lock")
    (self.root / "routes" / f"{ROUTE}--0" / "secret").write_text("secret")
    self.route, = find_routes([(self.root / "routes", False)])

  def export(self) -> PhoneExport:
    export = PhoneExport(self.route, 0, "127.0.0.1", self.root / "export", description="<b>")
    self.addCleanup(export.stop)
    return export

  def fake_remux(self, export: PhoneExport, state: ClipState = ClipState.READY):
    def remux(clip):
      export.path_of(clip).write_bytes(VIDEO)
      return state
    patch = mock.patch.object(export, "_remux", side_effect=remux)
    patch.start()
    self.addCleanup(patch.stop)

  def get(self, url: str, **headers):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=5) as response:
      return response.status, response.headers, response.read()

  def get_error(self, url: str, **headers) -> int:
    with self.assertRaises(urllib.error.HTTPError) as e:
      self.get(url, **headers)
    e.exception.close()
    return e.exception.code

  def prepare(self, export: PhoneExport, clip: str) -> str:
    end = time.monotonic() + 10
    while time.monotonic() < end:
      state = json.loads(self.get(f"{export.url}status/{clip}")[2])["state"]
      if state != "waiting":
        return state
      time.sleep(0.01)
    raise AssertionError("not prepared in time")

  def test_clips(self):
    clips = make_clips(self.route, datetime(2024, 5, 6, 7, 8))
    assert set(clips) == {"qcamera", "qcamera-0", "qcamera-2", "fcamera", "fcamera-0"}  # not the one being recorded
    assert [s.number for s in clips["qcamera"].segments] == [0, 2]
    assert clips["qcamera-2"].filename == "2024-05-06_07-08_qcamera_002.mp4"

  def test_page(self):
    export = self.export()
    assert export.activity == ExportActivity.WAITING
    status, headers, body = self.get(export.url)
    assert status == 200 and headers.get_content_type() == "text/html"
    assert b'data-clip="qcamera-2"' in body and b"&lt;b&gt;" in body and b"$" not in body
    assert export.activity == ExportActivity.CONNECTED

  def test_only_serves_the_clips(self):
    export = self.export()
    base = export.url.rsplit("/", 2)[0]
    token = export.url.split("/")[3]
    for path in ("/", "/wrong/", f"/{token[:-1]}/", f"/{token}", "/wrong/video/qcamera", f"/{token}/video/", f"/{token}/video/qcamera",
                 f"/{token}/video/../routes/{ROUTE}--0/secret", f"/{token}/secret", f"/{token}/status/dcamera", "/%F0%9F%98%80/"):
      assert self.get_error(base + path) == 404, path
    assert not export._states

  def test_download(self):
    export = self.export()
    self.fake_remux(export)
    assert self.prepare(export, "qcamera") == "ready"
    url = f"{export.url}video/qcamera"
    status, headers, body = self.get(url)
    assert status == 200 and body == VIDEO
    assert headers.get_content_type() == "video/mp4" and "attachment" in headers["Content-Disposition"]
    # phones read videos in parts
    status, headers, body = self.get(url, Range="bytes=100-199")
    assert status == 206 and body == VIDEO[100:200] and headers["Content-Range"] == f"bytes 100-199/{len(VIDEO)}"
    assert self.get_error(url, Range=f"bytes={len(VIDEO)}-") == 416

  def test_failure_can_be_retried(self):
    export = self.export()
    self.fake_remux(export, ClipState.FAILED)
    assert self.prepare(export, "qcamera") == "failed"
    assert not export.path_of(export.clips["qcamera"]).exists()
    self.fake_remux(export)
    assert self.prepare(export, "qcamera") == "ready"

  def test_no_space(self):
    export = self.export()
    with mock.patch.object(phone_export, "has_space", return_value=False):
      assert self.prepare(export, "qcamera") == "no_space"

  def test_big_clips_keep_the_drives(self):
    usage = SimpleNamespace(total=100e9, free=11e9)
    with mock.patch.object(phone_export.shutil, "disk_usage", return_value=usage):
      assert phone_export.has_space(self.root, 100_000_000)
      assert phone_export.has_space(self.root, 900_000_000)
      assert not phone_export.has_space(self.root, 2_000_000_000)  # the deleter would start

  def test_removes_the_oldest_clip(self):
    export = self.export()
    self.fake_remux(export)
    with mock.patch.object(phone_export, "CACHE_SIZE", -1):
      assert self.prepare(export, "qcamera-0") == "ready"
      assert self.prepare(export, "qcamera-2") == "ready"
    assert self.get_error(f"{export.url}video/qcamera-0") == 404
    assert self.get(f"{export.url}video/qcamera-2")[0] == 200
    assert self.prepare(export, "qcamera-0") == "ready"  # again

  def test_stop(self):
    export = self.export()
    self.fake_remux(export)
    assert self.prepare(export, "qcamera") == "ready"
    folder = export._folder
    export.stop()
    end = time.monotonic() + 5
    while folder.exists() and time.monotonic() < end:
      time.sleep(0.01)
    assert not folder.exists()
    with self.assertRaises(OSError):
      self.get(export.url)

  @parameterized.expand([
    ("bytes=0-", (0, 100)), ("bytes=10-19", (10, 20)), ("bytes=90-200", (90, 100)), ("bytes=-10", (90, 100)), ("bytes=-200", (0, 100)),
    ("bytes=100-", None), ("bytes=20-10", None), ("bytes=-", None), ("bytes=0-1,5-6", None), ("other", None),
  ])
  def test_parse_range(self, header, expected):
    assert parse_range(header, 100) == expected

  def test_command(self):
    clips = make_clips(self.route, self.route.start_time)
    cmd = remux_command(clips["fcamera"], "pipe:0", self.root / "out.mp4", datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC))
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1" and cmd[cmd.index("-c") + 1] == "copy"
    assert "creation_time=2024-05-06T07:08:09Z" in cmd
    assert "0:a:0?" in remux_command(clips["qcamera"], "list", self.root / "out.mp4", None)

  @unittest.skipIf(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, "needs ffmpeg")
  def test_remux(self):
    for number in (0, 2):
      path = self.root / "routes" / f"{ROUTE}--{number}" / "qcamera.ts"
      try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "64x48", "-r", "20", "-i", "pipe:0", str(path)],
                       input=bytes(64 * 48 * 3 // 2) * 40, check=True, capture_output=True)
      except subprocess.CalledProcessError:
        self.skipTest("this ffmpeg can't encode")
    export = self.export()
    assert self.prepare(export, "qcamera") == "ready"
    video = self.root / "video.mp4"
    video.write_bytes(self.get(f"{export.url}video/qcamera")[2])
    frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(video)])
    assert int(frames.strip().strip(b",")) == 80
    assert self.prepare(export, "fcamera") == "failed"  # an empty file
