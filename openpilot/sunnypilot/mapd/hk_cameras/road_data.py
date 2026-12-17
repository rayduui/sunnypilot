"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import hashlib
import json
import shutil
import threading
import time
from datetime import datetime, UTC
from pathlib import Path

import requests

from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.mapd.hk_cameras import CameraAlertMode
from openpilot.sunnypilot.mapd.hk_cameras.tracker import Camera, CameraKind

URL = "https://github.com/rayduui/hk-road-data/releases/latest/download"
SCHEMA_VERSION = 1
FILES = {"speed_cameras.json": CameraKind.speed, "red_light_cameras.json": CameraKind.red_light}
MAX_FILE_BYTES = 2_000_000

BUNDLED_PATH = Path(__file__).parent / "data"
DOWNLOAD_PATH = Path(Paths.mapd_root()).parent / "hk_road_data"

CHECK_INTERVAL = 24 * 60 * 60.  # s
RETRY_INTERVAL = 30 * 60.  # s


def parse_manifest(content: bytes) -> dict:
  manifest = json.loads(content)
  if manifest["schema_version"] != SCHEMA_VERSION:
    raise ValueError(f"unsupported schema version {manifest['schema_version']}")
  for name in FILES:
    if not 0 < manifest["files"][name]["bytes"] <= MAX_FILE_BYTES:
      raise ValueError(f"unexpected size of {name}")
  return manifest


def parse_cameras(content: bytes, kind: CameraKind) -> list[Camera]:
  return [Camera(kind=kind, id=int(r["id"]), latitude=float(r["lat"]), longitude=float(r["lon"]),
                 bearing=None if r["bearing"] is None else float(r["bearing"]), bearing_exact=r["bearing_source"] == "road",
                 limit_kph=int(r["limit_kph"] or 0)) for r in json.loads(content)["records"]]


def verify(name: str, content: bytes, manifest: dict) -> None:
  if hashlib.sha256(content).hexdigest() != manifest["files"][name]["sha256"]:
    raise ValueError(f"{name} does not match the manifest")


def read_folder(path: Path) -> tuple[str, list[Camera]]:
  """Data date and cameras of a folder. Raises if anything in it is missing, damaged or unsupported."""
  manifest = parse_manifest((path / "manifest.json").read_bytes())
  cameras = []
  for name, kind in FILES.items():
    content = (path / name).read_bytes()
    verify(name, content, manifest)
    cameras += parse_cameras(content, kind)
  return manifest["road_network_date"], cameras


def load_cameras(download_path: Path = DOWNLOAD_PATH, bundled_path: Path = BUNDLED_PATH) -> tuple[str, list[Camera]]:
  """The newer of the downloaded data and the copy that ships with the software."""
  found = []
  for path in (download_path, bundled_path):
    try:
      found.append(read_folder(path))
    except FileNotFoundError:
      pass
    except Exception:
      cloudlog.exception(f"hk_cameras: ignoring unusable data in {path}")
  # max keeps the first of equals, which is the download
  return max(found, key=lambda f: f[0], default=("", []))


def fetch(name: str) -> bytes:
  with requests.get(f"{URL}/{name}", timeout=30, stream=True) as response:
    response.raise_for_status()
    content = b""
    for chunk in response.iter_content(1 << 16):
      content += chunk
      if len(content) > MAX_FILE_BYTES:
        raise ValueError(f"{name} is too large")
  return content


def download(path: Path = DOWNLOAD_PATH) -> str:
  """Replace the data in path with the latest release. The old data stays if anything fails."""
  manifest_content = fetch("manifest.json")
  manifest = parse_manifest(manifest_content)
  try:
    if read_folder(path)[0] == manifest["road_network_date"] and (path / "manifest.json").read_bytes() == manifest_content:
      return manifest["road_network_date"]
  except Exception:
    pass  # nothing usable there yet

  partial = path.with_name(f"{path.name}.partial")
  shutil.rmtree(partial, ignore_errors=True)
  partial.mkdir(parents=True)
  try:
    (partial / "manifest.json").write_bytes(manifest_content)
    for name in FILES:
      (partial / name).write_bytes(fetch(name))
    date, _ = read_folder(partial)
    shutil.rmtree(path, ignore_errors=True)
    partial.rename(path)
  finally:
    shutil.rmtree(partial, ignore_errors=True)
  return date


class RoadDataUpdater:
  """Downloads new data in the background: daily on unmetered networks, or when asked to. Never while driving."""

  def __init__(self, params: Params):
    self.params = params
    self.thread: threading.Thread | None = None
    self.next_check = 0.
    self.reload_needed = False

  def update(self) -> None:
    if self.thread is not None and self.thread.is_alive():
      return
    if not self.params.get_bool("IsOffroad"):
      return

    requested = self.params.get_bool("HkRoadDataUpdate")
    scheduled = self.params.get("HkCameraAlert", return_default=True) != CameraAlertMode.off and \
                not self.params.get_bool("NetworkMetered") and time.monotonic() >= self.next_check
    if requested or scheduled:
      self.thread = threading.Thread(target=self._run, daemon=True)
      self.thread.start()

  def _run(self) -> None:
    status = {"checked": datetime.now(UTC).timestamp(), "error": False}
    try:
      download()
      self.reload_needed = True
      self.next_check = time.monotonic() + CHECK_INTERVAL
    except Exception as e:
      cloudlog.warning(f"hk_cameras: update failed: {e}")
      status["error"] = True
      self.next_check = time.monotonic() + RETRY_INTERVAL
    status["date"] = load_cameras()[0]
    self.params.put("HkRoadDataStatus", status, block=True)
    self.params.put_bool("HkRoadDataUpdate", False, block=True)
