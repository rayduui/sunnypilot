"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
import re
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from opendbc.car.structs import car
from openpilot.cereal import log, messaging
from openpilot.common.constants import CV
from openpilot.common.hardware import HARDWARE
from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.selfdrived.alertmanager import OFFROAD_ALERTS
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_library import SEGMENT_SECONDS, Route, find_routes
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import RouteInfoLoader, qlog_file
from openpilot.sunnypilot.models.helpers import get_active_bundle
from openpilot.sunnypilot.sunnylink.capabilities import generate_capabilities

MAX_DRIVES = 50  # shown, the totals are of all of them
DRIVES_INTERVAL = 30  # seconds, finding them looks at every stored file
SUMMARY_TIMEOUT = 5  # seconds without a phone asking until another drive can be read
HTML_TAG = re.compile(r"<[^>]+>")


class PhoneInformation:
  """What the phone shows about the device, the car and the stored drives. Only reads."""

  def __init__(self, params: Params | None = None):
    self._params = params or Params()
    self._lock = threading.Lock()
    self._drives: dict = {}
    self._drives_time = -math.inf
    self._routes: dict[str, Route] = {}
    self._summary_lock = threading.Lock()
    self._loader = RouteInfoLoader()
    self._summary_route: Route | None = None
    self._summary_time = -math.inf

  def state(self) -> dict:
    parts: dict[str, Callable[[], Any]] = {
      "alerts": self._alerts, "car": self._car, "software": self._software, "model": self._model,
      "device": self._device, "storage": self._storage, "stats": self._stats, "calibration": self._calibration,
    }
    result: dict[str, Any] = {"metric": self._params.get_bool("IsMetric")}
    for name, read in parts.items():
      try:
        result[name] = read()
      except Exception:
        cloudlog.exception(f"phone settings: can't read the {name} information")
        result[name] = None  # the others still work
    return result

  def drives(self) -> dict:
    with self._lock:  # several requests wait for the same search
      if time.monotonic() - self._drives_time >= DRIVES_INTERVAL:
        routes = find_routes()
        self._drives = {"count": len(routes), "size": sum(r.size for r in routes), "seconds": sum(map(_stored_seconds, routes)),
                        "drives": [self._drive(r) for r in routes[:MAX_DRIVES]]}
        self._routes = {r.name: r for r in routes}
        self._drives_time = time.monotonic()
      return self._drives

  def drive(self, name: str) -> dict | None:
    """What happened on a drive, None if it isn't stored. Its logs are read in the background, ask again until it's done."""
    self.drives()
    route = self._routes.get(name)
    if route is None:
      return None
    logs = sum(qlog_file(s) is not None and not s.recording for s in route.segments)
    with self._summary_lock:
      now = time.monotonic()
      if route != self._summary_route:
        # one at a time, or two phones would keep stopping each other's
        if not self._loader.info.complete and now - self._summary_time < SUMMARY_TIMEOUT:
          return {"done": False, "read": 0, "logs": logs}
        self._summary_route = route
        self._loader.load(route)
      self._summary_time = now
      info = self._loader.info
    result: dict[str, Any] = {"done": info.complete, "read": len(info.segments), "logs": logs}
    if info.complete and info.segments:
      metric = self._params.get_bool("IsMetric")
      speed = CV.MS_TO_KPH if metric else CV.MS_TO_MPH
      result["summary"] = {
        "metric": metric, "seconds": info.length, "distance": info.distance / 1000 * (1 if metric else CV.KPH_TO_MPH),
        "engaged": round(info.engaged_fraction * 100), "takeovers": info.takeovers, "hard_brakes": info.hard_brakes,
        "average_speed": round(info.average_speed * speed), "top_speed": round(info.max_speed * speed),
        "missing": route.first + route.missing + sum(s.number not in info.segments for s in route.segments),
      }
    return result

  def stop(self) -> None:
    self._loader.cancel()

  @staticmethod
  def _drive(route: Route) -> dict:
    return {"name": route.name, "start": route.start_time.timestamp(), "seconds": _stored_seconds(route), "size": route.size,
            "bookmarks": route.bookmarks, "external": route.external}

  def _alerts(self) -> list[dict]:
    result = []
    for key, definition in OFFROAD_ALERTS.items():
      alert = self._params.get(key)
      if alert and definition["severity"] >= 0:  # below are hints for the device's own screen
        text = definition["text"].replace("%1", str(alert.get("extra") or ""))
        result.append({"key": key, "text": HTML_TAG.sub("", text).strip(), "severe": definition["severity"] > 0})
    return sorted(result, key=lambda a: not a["severe"])

  def _car(self) -> dict | None:
    bundle = self._params.get("CarPlatformBundle")
    name = bundle.get("name") if isinstance(bundle, dict) else None
    if not name and (data := self._params.get("CarParamsPersistent")):
      name = str(messaging.log_from_bytes(data, car.CarParams).carFingerprint).replace("_", " ")
    if not name:
      return None
    return {"name": name, "longitudinal": bool(generate_capabilities(self._params)["has_longitudinal_control"])}

  def _software(self) -> dict:
    # "version / branch / commit / date", not there until the updater started
    parts = [p.strip() for p in (self._params.get("UpdaterCurrentDescription") or "").split(" / ")]
    version, branch, commit, date = parts if len(parts) == 4 else \
      (self._params.get("Version") or "", self._params.get("GitBranch") or "", (self._params.get("GitCommit") or "")[:7], "")

    state = self._params.get("UpdaterState") or "idle"
    checked = self._params.get("LastUpdateTime")
    if self._params.get_bool("DisableUpdates"):
      update = "off"
    elif state != "idle":
      update = "busy"
    elif self._params.get_bool("UpdateAvailable"):
      update = "ready"
    elif (self._params.get("UpdateFailedCount") or 0) > 0:
      update = "failed"
    elif self._params.get_bool("UpdaterFetchAvailable"):
      update = "available"
    else:
      update = "current" if checked else "unknown"
    return {"version": version, "branch": branch, "commit": commit, "date": date, "update": update, "progress": state,
            "checked": _utc_timestamp(checked)}

  def _model(self) -> str | None:
    """None for the default one."""
    bundle = get_active_bundle(self._params)
    return (bundle.displayName or bundle.internalName) if bundle is not None else None

  def _device(self) -> dict:
    return {"type": HARDWARE.get_device_type(), "os": HARDWARE.get_os_version(), "serial": self._params.get("HardwareSerial") or "",
            "dongle_id": self._params.get("DongleId") or "", "sunnylink_id": self._params.get("SunnylinkDongleId") or "",
            "temperature": _temperature(), "memory": _memory_percent(), "uptime": _uptime()}

  def _storage(self) -> dict:
    usage = shutil.disk_usage(Paths.log_root())
    return {"total": usage.total, "free": usage.free}

  def _stats(self) -> dict | None:
    """From comma's servers, as they were when the device last got them."""
    stats = self._params.get("ApiCache_DriveStats")
    if not stats:
      return None
    scale = CV.MPH_TO_KPH if self._params.get_bool("IsMetric") else 1.0
    return {period: {"drives": int(values.get("routes", 0)), "distance": int(values.get("distance", 0) * scale),
                     "hours": int(values.get("minutes", 0) / 60)}
            for period in ("week", "all") if (values := stats.get(period)) is not None}

  def _calibration(self) -> dict | None:
    data = self._params.get("CalibrationParams")
    if not data:
      return None
    calibration = messaging.log_from_bytes(data, log.Event).extrinsicsCalibration
    if calibration.calStatus != log.ExtrinsicsCalibration.Status.calibrated or len(calibration.rpyCalib) != 3:
      return None
    return {"pitch": math.degrees(calibration.rpyCalib[1]), "yaw": math.degrees(calibration.rpyCalib[2])}


def _stored_seconds(route: Route) -> int:
  return len(route.segments) * SEGMENT_SECONDS


def _utc_timestamp(date: datetime | None) -> float | None:
  if date is None:
    return None
  return (date if date.tzinfo is not None else date.replace(tzinfo=UTC)).timestamp()


def _temperature() -> float | None:
  """The hottest part in °C, like the temperature that the device cools down for while parked."""
  message = HARDWARE.get_thermal_config().get_msg()
  values = [message.get("memoryTempC", 0.0), *message.get("cpuTempC", []), *message.get("gpuTempC", [])]
  return max(values) or None


def _memory_percent() -> int | None:
  try:
    with open("/proc/meminfo") as f:
      values = {name: int(value.split()[0]) for name, value in (line.split(":", 1) for line in f)}
    return round(100 * (1 - values["MemAvailable"] / values["MemTotal"]))
  except (OSError, KeyError, ValueError, IndexError):
    return None


def _uptime() -> float | None:
  try:
    with open("/proc/uptime") as f:
      return float(f.read().split()[0])
  except (OSError, ValueError, IndexError):
    return None
