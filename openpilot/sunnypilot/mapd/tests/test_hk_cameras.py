"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.mapd.hk_cameras import CameraAlertMode, road_data
from openpilot.sunnypilot.mapd.hk_cameras.tracker import METERS_PER_DEGREE, REPEAT_TIME, Camera, CameraKind, CameraTracker

LATITUDE, LONGITUDE = 0., 114.  # at the equator a degree is the same length both ways


def camera(east=0., north=0., bearing: float | None = 0., kind=CameraKind.speed, camera_id=1, exact=True, limit=70) -> Camera:
  return Camera(kind, camera_id, LATITUDE + north / METERS_PER_DEGREE, LONGITUDE + east / METERS_PER_DEGREE, bearing, exact, limit)


def drive(tracker, start, end, speed=20., heading=0., east=0., red_light=True, t0=0.):
  """Drive north from start to end (meters) at 1 Hz and return the (position, result) pairs."""
  results = []
  position, t = float(start), t0
  while position <= end:
    results.append((position, tracker.update(t, LATITUDE + position / METERS_PER_DEGREE, LONGITUDE + east / METERS_PER_DEGREE,
                                             heading, speed, red_light)))
    position += max(speed, 1.)
    t += 1.
  return results


class TestCameraTracker(OpenpilotTestCase):
  def test_announced_once_and_cleared_after_passing(self):
    tracker = CameraTracker([camera()])
    results = drive(tracker, -800, 100)
    seen = [p for p, r in results if r is not None]
    assert tracker.announce_count == 1
    assert -300 <= seen[0] <= -280  # 15 s at 20 m/s
    assert -20 <= seen[-1] < 0
    assert all(abs(r.distance + p) < 0.5 for p, r in results if r is not None)

  def test_range_grows_with_speed(self):
    first = {}
    for speed in (8., 20., 30., 60.):
      first[speed] = next(p for p, r in drive(CameraTracker([camera()]), -800, 0, speed=speed) if r is not None)
    assert first[8.] >= -200 and first[60.] >= -500
    assert first[8.] > first[20.] > first[30.]

  def test_opposite_traffic_is_not_announced(self):
    tracker = CameraTracker([camera(bearing=180.)])
    assert all(r is None for _, r in drive(tracker, -800, 100))

  def test_unknown_direction_is_announced(self):
    tracker = CameraTracker([camera(bearing=None)])
    drive(tracker, -800, 100)
    assert tracker.announce_count == 1

  def test_compass_word_gets_more_tolerance(self):
    for exact, count in ((True, 0), (False, 1)):
      tracker = CameraTracker([camera(bearing=60., exact=exact)])
      drive(tracker, -800, 100)
      assert tracker.announce_count == count

  def test_parallel_road_is_not_announced(self):
    tracker = CameraTracker([camera(east=150.)])
    assert all(r is None for _, r in drive(tracker, -800, 100))

  def test_red_light_cameras_follow_the_setting(self):
    for enabled, count in ((False, 0), (True, 1)):
      tracker = CameraTracker([camera(kind=CameraKind.red_light)])
      drive(tracker, -800, 100, red_light=enabled)
      assert tracker.announce_count == count

  def test_twin_cameras_are_announced_once(self):
    tracker = CameraTracker([camera(), camera(east=20., north=15., camera_id=2)])
    drive(tracker, -800, 100)
    assert tracker.announce_count == 1

  def test_two_cameras_in_a_row(self):
    tracker = CameraTracker([camera(), camera(north=600., camera_id=2)])
    drive(tracker, -800, 700)
    assert tracker.announce_count == 2

  def test_traffic_jam_does_not_repeat_the_alert(self):
    tracker = CameraTracker([camera()])
    drive(tracker, -400, -100)
    for t in range(int(3 * REPEAT_TIME)):
      assert tracker.update(100. + t, LATITUDE - 100. / METERS_PER_DEGREE, LONGITUDE, 0., 0., True) is not None
    drive(tracker, -100, 100, t0=1000.)
    assert tracker.announce_count == 1

  def test_same_camera_on_a_later_trip(self):
    tracker = CameraTracker([camera()])
    drive(tracker, -800, 100)
    drive(tracker, -800, 100, t0=3600.)
    assert tracker.announce_count == 2

  def test_nothing_new_while_crawling(self):
    tracker = CameraTracker([camera()])
    assert tracker.update(0., LATITUDE - 100. / METERS_PER_DEGREE, LONGITUDE, 0., 1., True) is None


class TestRoadData(OpenpilotTestCase):
  def setup_method(self):
    self.folder = Path(tempfile.mkdtemp())
    self.path = self.folder / "hk_road_data"

  def teardown_method(self):
    shutil.rmtree(self.folder)

  @staticmethod
  def release(date="2099-01-01", schema_version=1) -> dict[str, bytes]:
    record = {"id": 1, "lat": 22.3, "lon": 114.2, "bearing": 90, "bearing_source": "road", "limit_kph": 70}
    files = {name: json.dumps({"records": [record]}).encode() for name in road_data.FILES}
    manifest = {"schema_version": schema_version, "road_network_date": date,
                "files": {n: {"bytes": len(c), "sha256": hashlib.sha256(c).hexdigest()} for n, c in files.items()}}
    return files | {"manifest.json": json.dumps(manifest).encode()}

  def download(self, release) -> str:
    with mock.patch.object(road_data, "fetch", side_effect=lambda name: release[name]):
      return road_data.download(self.path)

  @staticmethod
  def updater(**values) -> road_data.RoadDataUpdater:
    params = Params()
    for key in ("IsOffroad", "NetworkMetered", "HkRoadDataUpdate"):
      params.put_bool(key, values.get(key, False), block=True)
    params.put("HkCameraAlert", int(values.get("HkCameraAlert", CameraAlertMode.off)), block=True)
    return road_data.RoadDataUpdater(params)

  @staticmethod
  def run_update(updater: road_data.RoadDataUpdater) -> None:
    updater.update()
    if updater.thread is not None:
      updater.thread.join()

  def test_bundled_data(self):
    date, cameras = road_data.read_folder(road_data.BUNDLED_PATH)
    assert date >= "2026-12-11"
    assert sum(c.kind == CameraKind.speed for c in cameras) > 100
    assert sum(c.kind == CameraKind.red_light for c in cameras) > 150
    assert all(22.1 < c.latitude < 22.6 and 113.8 < c.longitude < 114.5 for c in cameras)

  def test_download_is_used(self):
    assert self.download(self.release()) == "2099-01-01"
    assert road_data.load_cameras(self.path) == ("2099-01-01", road_data.read_folder(self.path)[1])
    assert [p.name for p in self.folder.iterdir()] == ["hk_road_data"]

  def test_older_download_is_not_used(self):
    self.download(self.release(date="2020-01-01"))
    assert road_data.load_cameras(self.path)[0] >= "2026-12-11"

  def test_bad_download_keeps_the_old_data(self):
    self.download(self.release())
    damaged = self.release(date="2099-02-01")
    damaged["speed_cameras.json"] = b'{"records": []}'
    for release in (damaged, self.release(date="2099-02-01", schema_version=2)):
      with self.assertRaises(ValueError):
        self.download(release)
      assert road_data.load_cameras(self.path)[0] == "2099-01-01"

  def test_damaged_file_on_disk_falls_back_to_bundled(self):
    self.download(self.release())
    (self.path / "speed_cameras.json").write_bytes(b"")
    assert road_data.load_cameras(self.path)[0] < "2099"

  def test_when_updates_run(self):
    for values, expected in (
      ({"IsOffroad": True, "HkCameraAlert": CameraAlertMode.speed}, True),
      ({"IsOffroad": True, "HkCameraAlert": CameraAlertMode.off}, False),
      ({"IsOffroad": True, "HkCameraAlert": CameraAlertMode.speed, "NetworkMetered": True}, False),
      ({"IsOffroad": True, "NetworkMetered": True, "HkRoadDataUpdate": True}, True),
      ({"IsOffroad": False, "HkCameraAlert": CameraAlertMode.speed, "HkRoadDataUpdate": True}, False),
    ):
      with mock.patch.object(road_data, "download") as download:
        updater = self.updater(**values)
        self.run_update(updater)
        self.run_update(updater)  # must not start again right away
      assert download.call_count == expected, values

  def test_failure_is_reported_and_retried_later(self):
    updater = self.updater(IsOffroad=True, HkRoadDataUpdate=True)
    with mock.patch.object(road_data, "download", side_effect=OSError("no network")):
      self.run_update(updater)
    assert updater.params.get("HkRoadDataStatus")["error"] and not updater.params.get_bool("HkRoadDataUpdate")
    assert not updater.reload_needed and updater.next_check > 0
