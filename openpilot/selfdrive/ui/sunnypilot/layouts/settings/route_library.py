"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from openpilot.common.hardware.hw import Paths
from openpilot.system.loggerd.deleter import PRESERVE_ATTR_NAME, PRESERVE_ATTR_VALUE
from openpilot.system.loggerd.xattr_cache import getxattr
from openpilot.system.ui.lib.multilang import tr_noop

SEGMENT_SECONDS = 60
LOCK_FILE = "rlog.lock"
IGNORED_DIRS = {"boot", "clips", "crash"}

# Camera name to file, lightest to decode first
CAMERA_FILES = {
  "qcamera": "qcamera.ts",
  "fcamera": "fcamera.hevc",
  "ecamera": "ecamera.hevc",
  "dcamera": "dcamera.hevc",
}
CAMERA_NAMES = {
  "qcamera": tr_noop("Road"),
  "fcamera": tr_noop("Road HD"),
  "ecamera": tr_noop("Wide"),
  "dcamera": tr_noop("Driver"),
}
LOG_FILES = {f"{log}{ext}" for log in ("rlog", "qlog") for ext in ("", ".bz2", ".zst")}

# Segment numbers are short, route ids aren't: a route id can be all digits too
FLAT_SEGMENT = re.compile(r"(?P<route>.+)--(?P<segment>\d{1,5})")
NESTED_SEGMENT = re.compile(r"\d{1,5}")


@dataclass(frozen=True)
class Segment:
  number: int
  path: Path
  cameras: frozenset[str]
  mtime: float
  recording: bool = False
  external: bool = False
  sizes: dict[str, int] = field(default_factory=dict, hash=False)  # bytes of each file
  bookmarked: bool = False

  @property
  def size(self) -> int:
    return sum(self.sizes.values())

  def camera_size(self, camera: str) -> int:
    return self.sizes.get(CAMERA_FILES[camera], 0)


@dataclass
class Route:
  name: str
  segments: list[Segment] = field(default_factory=list)  # sorted by number, can have gaps

  @property
  def first(self) -> int:
    return self.segments[0].number

  @property
  def duration(self) -> float:
    """Length of the timeline in seconds, which starts at the first stored segment and includes gaps."""
    return (self.segments[-1].number - self.first + 1) * SEGMENT_SECONDS

  @property
  def start_time(self) -> datetime:
    try:
      return datetime.strptime(self.name, "%Y-%m-%d--%H-%M-%S")
    except ValueError:
      return datetime.fromtimestamp(min(s.mtime for s in self.segments))

  @property
  def cameras(self) -> list[str]:
    return [c for c in CAMERA_FILES if any(c in s.cameras for s in self.segments)]

  @property
  def recording(self) -> bool:
    return any(s.recording for s in self.segments)

  @property
  def external(self) -> bool:
    return any(s.external for s in self.segments)

  @property
  def size(self) -> int:
    return sum(s.size for s in self.segments)

  @property
  def missing(self) -> int:
    """How many segments between the first and the last one aren't stored anymore."""
    return self.segments[-1].number - self.first + 1 - len(self.segments)

  @property
  def bookmarks(self) -> int:
    return sum(s.bookmarked for s in self.segments)

  def camera_size(self, camera: str) -> int:
    return sum(s.camera_size(camera) for s in self.segments)

  def time_of(self, segment: Segment) -> float:
    return (segment.number - self.first) * SEGMENT_SECONDS


def _subdirs(path: Path) -> list[Path]:
  try:
    with os.scandir(path) as entries:
      return [Path(e.path) for e in entries if not e.name.startswith(".") and e.is_dir()]
  except OSError:
    return []


def _file_sizes(path: Path) -> dict[str, int]:
  sizes = {}
  with os.scandir(path) as entries:
    for entry in entries:
      try:
        sizes[entry.name] = entry.stat().st_size
      except OSError:
        pass  # deleted or renamed since
  return sizes


def _is_bookmarked(path: Path) -> bool:
  try:
    return getxattr(str(path), PRESERVE_ATTR_NAME) == PRESERVE_ATTR_VALUE
  except OSError:
    return False  # not every file system of external storage has attributes


def _read_segment(path: Path, number: int, external: bool) -> Segment | None:
  try:
    sizes = _file_sizes(path)
    files = sizes.keys()
    mtime = path.stat().st_mtime
  except OSError:
    return None
  cameras = frozenset(c for c, f in CAMERA_FILES.items() if f in files)
  if not cameras and not files & LOG_FILES:
    return None
  recording = LOCK_FILE in files
  # the attribute gets cached, so don't look while it can still change
  return Segment(number, path, cameras, mtime, recording=recording, external=external, sizes=sizes,
                 bookmarked=not recording and _is_bookmarked(path))


def _find_segments(root: Path, external: bool) -> Iterator[tuple[str, Segment]]:
  for folder in _subdirs(root):
    if folder.name in IGNORED_DIRS:
      continue
    if match := FLAT_SEGMENT.fullmatch(folder.name):  # {route}--{segment}/
      candidates = [(match["route"], int(match["segment"]), folder)]
    else:  # {route}/{segment}/
      candidates = [(folder.name, int(d.name), d) for d in _subdirs(folder) if NESTED_SEGMENT.fullmatch(d.name)]
    for route_name, number, path in candidates:
      if segment := _read_segment(path, number, external):
        yield route_name, segment


def default_roots() -> list[tuple[Path, bool]]:
  """The folders to search, and whether each is external storage."""
  roots = [(Path(Paths.log_root()), False)]
  if external := Paths.log_root_external():
    roots.append((Path(external), True))
  return roots


def find_routes(roots: Iterable[tuple[Path, bool]] | None = None) -> list[Route]:
  """All stored routes, newest first."""
  found: dict[str, dict[int, Segment]] = {}
  for root, external in default_roots() if roots is None else roots:
    for route_name, segment in _find_segments(root, external):
      # a segment that's being moved to external storage can be in both, use the first
      found.setdefault(route_name, {}).setdefault(segment.number, segment)

  routes = [Route(name, sorted(segments.values(), key=lambda s: s.number)) for name, segments in found.items()]
  return sorted(routes, key=lambda r: (r.start_time, r.name), reverse=True)


def segment_at_time(route: Route, seconds: float) -> Segment | None:
  """The segment at a time on the route's timeline, None in a gap or outside of the route."""
  number = route.first + int(seconds // SEGMENT_SECONDS)
  return next((s for s in route.segments if s.number == number), None)


def camera_file(segment: Segment, camera: str) -> Path | None:
  return segment.path / CAMERA_FILES[camera] if camera in segment.cameras else None


def next_playable(route: Route, number: int, camera: str) -> Segment | None:
  """The first segment from number on that has the camera and isn't being recorded."""
  return next((s for s in route.segments if s.number >= number and not s.recording and camera in s.cameras), None)


def format_clock(seconds: float) -> str:
  minutes, secs = divmod(max(0, int(seconds)), 60)
  hours, minutes = divmod(minutes, 60)
  return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def format_size(size: float) -> str:
  for unit in ("B", "KB", "MB"):
    if size < 1000:
      return f"{size:.0f} {unit}"
    size /= 1000
  return f"{size:.1f} GB"
