"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from typing import BinaryIO

from openpilot.common.hardware import COMMA_HARDWARE
from openpilot.common.realtime import drop_realtime, set_core_affinity
from openpilot.common.swaglog import cloudlog

CAMERA_FPS = 20
MAX_WIDTH = 1344
SMALL_WIDTH = 640  # the UI draws frames without smoothing, so make smaller ones twice as big here
PIPE_SIZE = 1 << 20  # bytes, with the default of 64 KB this thread would wake up over 20 times for each frame
FALLBACK_SIZE = (960, 540)
PROBE_TIMEOUT = 10  # seconds

WORKER_NICENESS = 5
WORKER_CORES = [0, 1, 2, 3, 4, 6, 7]  # the UI renders on core 5

START_CODE = b"\x00\x00\x01"
SCAN_CHUNK = 1 << 20


class PlayerState(Enum):
  IDLE = auto()
  LOADING = auto()
  PLAYING = auto()
  PAUSED = auto()
  ENDED = auto()
  ERROR = auto()


class PlayerError(Enum):
  NO_FFMPEG = auto()
  DECODE_FAILED = auto()


@dataclass(frozen=True)
class Snapshot:
  state: PlayerState = PlayerState.IDLE
  position: float = 0.0  # seconds into the file
  frame: bytes | None = None  # NV12, the UI draws it much faster than RGBA, and ffmpeg has less to convert
  frame_id: int = 0  # changes with every new frame
  size: tuple[int, int] = (0, 0)
  error: PlayerError | None = None


def leave_ui_core() -> None:
  """Applies to this thread and the processes it starts. The UI can move its threads back to its core, so repeat it for each process."""
  if not COMMA_HARDWARE:
    return
  try:
    drop_realtime()
    os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), WORKER_NICENESS)
    set_core_affinity(WORKER_CORES)
  except OSError:
    cloudlog.exception("failed to move a worker off the UI core")


def output_size(source: tuple[int, int] | None) -> tuple[int, int]:
  if source is None:
    return FALLBACK_SIZE
  width, height = source
  scale = 2.0 if width <= SMALL_WIDTH else min(1.0, MAX_WIDTH / width)
  return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


def video_filter(source: tuple[int, int] | None) -> str:
  width, height = output_size(source)
  if source is not None:
    return "null" if source == (width, height) else f"scale={width}:{height}:flags=fast_bilinear"
  # every frame has to be exactly this big to find where the next one starts
  return f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"


def probe_command(path: Path) -> list[str]:
  return ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)]


def ffmpeg_command(path: Path, start: float, source: tuple[int, int] | None, single_frame: bool = False, from_stdin: bool = False) -> list[str]:
  raw = path.suffix == ".hevc"
  cmd = ["ffmpeg", "-v", "error", "-threads", "2" if raw else "1"]
  if not from_stdin:
    cmd.append("-nostdin")
  if not single_frame:
    cmd.append("-re")
  if raw:
    cmd += ["-f", "hevc", "-framerate", str(CAMERA_FPS)]  # raw video has no timestamps
  if start > 0 and not from_stdin:
    cmd += ["-ss", f"{start:.3f}"]
  cmd += ["-i", "pipe:0" if from_stdin else str(path), "-map", "0:v:0", "-an"]
  if single_frame:
    cmd += ["-frames:v", "1"]
  # passthrough, or a seek in a .ts repeats its first frame for over a second
  return cmd + ["-fps_mode", "passthrough", "-vf", video_filter(source), "-pix_fmt", "nv12", "-f", "rawvideo", "pipe:1"]


def _hevc_frames(file: BinaryIO) -> Iterator[tuple[int, bool]]:
  """The offset of each frame in raw HEVC, and whether it's a keyframe."""
  base, data = 0, b""
  while chunk := file.read(SCAN_CHUNK):
    data += chunk
    pos = data.find(START_CODE)
    while pos != -1 and pos + 6 <= len(data):
      nal_type = (data[pos + 3] >> 1) & 0x3F
      if nal_type < 32 and data[pos + 5] & 0x80:  # a frame's first slice
        yield base + pos, 16 <= nal_type <= 21
      pos = data.find(START_CODE, pos + 3)
    # go on from the last start code if it's cut off. without one, the end can still be part of one
    done = pos if pos != -1 else max(0, len(data) - 2)
    base += done
    data = data[done:]


def find_keyframe(file: BinaryIO, start: float) -> tuple[int, int, float] | None:
  """
  ffmpeg can't seek in raw HEVC, so find where to start reading: the last keyframe up to start.
  Returns the size of the stream headers at the start of the file, the keyframe's offset and its time.
  """
  header_size = None
  keyframe = None
  for frame, (offset, is_keyframe) in enumerate(_hevc_frames(file)):
    if header_size is None:
      header_size = offset
    if frame > start * CAMERA_FPS:
      break
    if is_keyframe:
      keyframe = (header_size, offset, frame / CAMERA_FPS)
  return keyframe


class VideoPlayer:
  """
  Decodes one file at a time with ffmpeg on a background thread. Doesn't touch the UI: poll snapshot() and draw its frame.
  Each request gets a new id, and workers of older requests notice that they've been replaced.
  """
  def __init__(self):
    self._lock = threading.Lock()
    self._snapshot = Snapshot()
    self._request = 0
    self._path: Path | None = None
    self._proc: subprocess.Popen | None = None
    self._threads: list[threading.Thread] = []
    self._sizes: dict[Path, tuple[int, int] | None] = {}

  def snapshot(self) -> Snapshot:
    return self._snapshot

  def source_size(self, path: Path) -> tuple[int, int] | None:
    """The resolution of a file that was played before."""
    return self._sizes.get(path)

  def start(self, path: Path, position: float = 0.0, paused: bool = False) -> None:
    """Play from position, or only show the frame there if paused. The previous frame stays until there's a new one."""
    with self._lock:
      request = self._cancel()
      self._path = path
      self._snapshot = replace(self._snapshot, state=PlayerState.LOADING, position=position, error=None)
      thread = threading.Thread(target=self._run, args=(request, path, position, paused), daemon=True)
      self._threads = [t for t in self._threads if t.is_alive()] + [thread]
      thread.start()

  def pause(self) -> None:
    # ffmpeg would rush to catch up after a break, so end it and start again on resume
    with self._lock:
      if self._snapshot.state in (PlayerState.LOADING, PlayerState.PLAYING):
        self._cancel()
        self._snapshot = replace(self._snapshot, state=PlayerState.PAUSED)

  def resume(self) -> None:
    if self._path is not None and self._snapshot.state == PlayerState.PAUSED:
      self.start(self._path, self._snapshot.position)

  def stop(self) -> None:
    with self._lock:
      self._cancel()
      self._path = None
      self._snapshot = Snapshot(frame_id=self._snapshot.frame_id)

  def close(self) -> None:
    """Stop, and wait until the ffmpeg processes are gone."""
    self.stop()
    for thread in self._threads:
      thread.join(timeout=2)
    self._threads = [t for t in self._threads if t.is_alive()]

  def _cancel(self) -> int:
    self._request += 1
    if self._proc is not None:
      self._proc.kill()  # its worker reaps it
      self._proc = None
    return self._request

  def _update(self, request: int, **changes) -> bool:
    """Returns False if the request was replaced, the worker should end then."""
    with self._lock:
      if request != self._request:
        return False
      self._snapshot = replace(self._snapshot, **changes)
      return True

  def _spawn(self, request: int, cmd: list[str], stdin: int, stderr) -> subprocess.Popen | None:
    leave_ui_core()
    proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, pipesize=PIPE_SIZE)
    with self._lock:
      if request == self._request:
        self._proc = proc
        return proc
    self._end(proc)
    return None

  def _end(self, proc: subprocess.Popen) -> None:
    with self._lock:
      if self._proc is proc:
        self._proc = None
    proc.kill()
    if proc.stdout is not None:
      proc.stdout.close()
    proc.wait()

  def _run(self, request: int, path: Path, position: float, paused: bool) -> None:
    error = PlayerError.DECODE_FAILED
    try:
      if shutil.which("ffmpeg") is None:
        error = PlayerError.NO_FFMPEG
      else:
        source = self._probe(request, path)
        if self._decode(request, path, position, source, paused):
          return
        # seeking in raw HEVC can fail
        if path.suffix == ".hevc" and position > 0 and self._decode(request, path, 0.0, source, paused):
          return
    except Exception:
      cloudlog.exception(f"video player failed on {path}")
    self._update(request, state=PlayerState.ERROR, error=error)

  def _probe(self, request: int, path: Path) -> tuple[int, int] | None:
    if path not in self._sizes and shutil.which("ffprobe") is not None:
      proc = self._spawn(request, probe_command(path), subprocess.DEVNULL, subprocess.DEVNULL)
      if proc is None:
        return None
      try:
        output = proc.communicate(timeout=PROBE_TIMEOUT)[0]
      except subprocess.TimeoutExpired:
        output = b""
      finally:
        self._end(proc)
      match = re.search(rb"([1-9]\d*),([1-9]\d*)", output)
      if match is None:
        return None
      self._sizes[path] = (int(match[1]), int(match[2]))
    return self._sizes.get(path)

  def _decode(self, request: int, path: Path, position: float, source: tuple[int, int] | None, paused: bool) -> bool:
    """Returns False if it couldn't get a single frame."""
    size = output_size(source)
    frame_bytes = size[0] * size[1] * 3 // 2

    keyframe = None
    if path.suffix == ".hevc" and position > 0:
      with path.open("rb") as f:
        keyframe = find_keyframe(f, position)
      if keyframe is not None:
        position = keyframe[2]

    with tempfile.TemporaryFile() as stderr:
      cmd = ffmpeg_command(path, position, source, single_frame=paused, from_stdin=keyframe is not None)
      proc = self._spawn(request, cmd, subprocess.PIPE if keyframe is not None else subprocess.DEVNULL, stderr)
      if proc is None:
        return True

      feeder = None
      if keyframe is not None:
        feeder = threading.Thread(target=self._feed, args=(proc, path, keyframe[0], keyframe[1]), daemon=True)
        feeder.start()

      frames = 0
      try:
        assert proc.stdout is not None
        while len(frame := proc.stdout.read(frame_bytes)) == frame_bytes:
          state = PlayerState.PAUSED if paused else PlayerState.PLAYING
          if not self._update(request, state=state, position=position + frames / CAMERA_FPS,
                              frame=frame, frame_id=self._snapshot.frame_id + 1, size=size):
            return True
          frames += 1
        returncode = proc.wait()
      finally:
        self._end(proc)
        if feeder is not None:
          feeder.join()

      if not self._update(request):  # cancelled, so ffmpeg was killed
        return True
      if returncode != 0:
        stderr.seek(0)
        cloudlog.error(f"ffmpeg exited with {returncode} after {frames} frames of {path}: {stderr.read(500)!r}")
      if frames == 0:
        # nothing left to show isn't an error: the last segment of a route is usually shorter
        if returncode != 0 or path.suffix == ".hevc" or position == 0:
          return False
      if not paused or frames == 0:
        self._update(request, state=PlayerState.ENDED)
      return True

  @staticmethod
  def _feed(proc: subprocess.Popen, path: Path, header_size: int, offset: int) -> None:
    assert proc.stdin is not None
    try:
      with proc.stdin, path.open("rb") as f:
        proc.stdin.write(f.read(header_size))
        f.seek(offset)
        shutil.copyfileobj(f, proc.stdin)
    except (OSError, ValueError):
      pass  # ffmpeg is done or was killed
