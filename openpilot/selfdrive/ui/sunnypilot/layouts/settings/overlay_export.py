"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Draws the info of a drive onto its video. Runs as its own process, with raylib's headless backend: the frames are
drawn like the UI draws them, just not onto the screen.
"""
import json
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta, timezone
from pathlib import Path

from openpilot.selfdrive.ui.sunnypilot.layouts.settings.route_info import RouteInfo, SegmentInfo
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.video_player import CAMERA_FPS, PIPE_SIZE, find_keyframe

QCAMERA_SCALE = 2  # its frames are too small for readable text
SMALL_WIDTH = 1280
ENCODER_THREADS = 5
CRF = 24


@dataclass
class OverlayJob:
  files: list[str]  # one for each part
  parts: list[tuple[int, float, float]]  # the segment, where to start in it and for how long, in seconds
  segments: dict[str, dict]  # the SegmentInfo by number
  output: str
  playlist: str  # for the files of the qcamera, empty for raw HEVC
  items: list[str]
  is_metric: bool
  car: str = ""
  small: bool = False
  sound: bool = False
  utc_offset: int = 0  # minutes
  metadata: list[str] = field(default_factory=list)  # ffmpeg arguments

  def to_json(self) -> str:
    return json.dumps(asdict(self))


def output_size(width: int, height: int, is_qcamera: bool, small: bool) -> tuple[int, int]:
  scale = QCAMERA_SCALE if is_qcamera else min(1.0, SMALL_WIDTH / width) if small else 1.0
  return round(width * scale) // 2 * 2, round(height * scale) // 2 * 2


def playlist_input(playlist: str, start: float) -> list[str]:
  # seeking to the very start would skip the frames before the second keyframe
  return [*(["-ss", f"{start:.3f}"] if start > 0 else []), "-f", "concat", "-safe", "0", "-i", playlist]


def probe_size(path: str) -> tuple[int, int]:
  output = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", path])
  stream = json.loads(output)["streams"][0]
  return stream["width"], stream["height"]


def feed_hevc(files: list[str], start: float, stdin) -> None:
  """Joins raw HEVC files, starting at the last keyframe before start."""
  try:
    with stdin:
      for i, path in enumerate(files):
        with open(path, "rb") as f:
          keyframe = find_keyframe(f, start) if i == 0 and start > 0 else None
          f.seek(0)
          if keyframe is not None:
            stdin.write(f.read(keyframe[0]))
            f.seek(keyframe[1])
          while chunk := f.read(1 << 20):
            stdin.write(chunk)
  except (OSError, ValueError):
    pass  # the decoder has all the frames it needs


def frame_times(parts: list[tuple[int, float, float]]) -> list[tuple[int, float]]:
  """The segment and the time in it of each frame."""
  return [(segment, start + i / CAMERA_FPS) for segment, start, duration in parts for i in range(round(duration * CAMERA_FPS))]


def run(job: OverlayJob) -> None:
  import raylib_nb as rl
  from openpilot.selfdrive.ui.sunnypilot.layouts.settings.drive_hud import DriveHud, HudItem, draw_frame
  from openpilot.system.ui.lib.application import gui_app

  width, height = probe_size(job.files[0])
  out_width, out_height = output_size(width, height, bool(job.playlist), job.small)
  start = job.parts[0][1]
  times = frame_times(job.parts)

  decoder_cmd = ["ffmpeg", "-v", "error", "-threads", "3"]
  skip = 0
  if job.playlist:
    playlist = playlist_input(job.playlist, start)
    decoder_cmd += ["-nostdin", *playlist]
  else:
    with open(job.files[0], "rb") as f:
      keyframe = find_keyframe(f, start) if start > 0 else None
    skip = round((start - (keyframe[2] if keyframe is not None else 0.0)) * CAMERA_FPS)
    decoder_cmd += ["-f", "hevc", "-framerate", str(CAMERA_FPS), "-i", "pipe:0"]
  # drawing doesn't smooth, so it gets frames of the final size
  resize = f"scale={out_width}:{out_height}:flags=bilinear" if (out_width, out_height) != (width, height) else "null"
  decoder_cmd += ["-map", "0:v:0", "-fps_mode", "passthrough", "-vf", resize, "-pix_fmt", "nv12", "-f", "rawvideo", "pipe:1"]

  # raylib's rows are bottom up
  encoder_cmd = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{out_width}x{out_height}",
                 "-framerate", str(CAMERA_FPS), "-i", "pipe:0"]
  if job.playlist and job.sound:
    encoder_cmd += [*playlist, "-map", "0:v:0", "-map", "1:a:0?", "-c:a", "copy"]
  encoder_cmd += ["-t", f"{len(times) / CAMERA_FPS:.3f}", "-vf", "vflip,format=yuv420p", "-c:v", "libx264", "-preset", "superfast", "-crf", str(CRF),
                  "-threads", str(ENCODER_THREADS), *job.metadata, "-f", "mp4", job.output]

  rl.set_config_flags(rl.ConfigFlags.FLAG_WINDOW_HIDDEN)
  gui_app.__init__(out_width, out_height)  # it's sized for the screen otherwise
  gui_app.init_window("export")
  rl.set_target_fps(0)  # as fast as possible
  hud = DriveHud()
  info = RouteInfo({int(number): SegmentInfo(**segment) for number, segment in job.segments.items()})
  items = frozenset(HudItem(item) for item in job.items)
  time_zone = timezone(timedelta(minutes=job.utc_offset))
  rect = rl.Rectangle(0, 0, out_width, out_height)

  decoder = subprocess.Popen(decoder_cmd, stdin=subprocess.DEVNULL if job.playlist else subprocess.PIPE, stdout=subprocess.PIPE, pipesize=PIPE_SIZE)
  encoder = subprocess.Popen(encoder_cmd, stdin=subprocess.PIPE, pipesize=PIPE_SIZE)
  assert decoder.stdout is not None and encoder.stdin is not None
  if decoder.stdin is not None:
    threading.Thread(target=feed_hevc, args=(job.files, start, decoder.stdin), daemon=True).start()

  frame_bytes = out_width * out_height * 3 // 2
  done = 0
  try:
    for _ in range(skip):
      decoder.stdout.read(frame_bytes)
    for segment, seconds in times:
      frame = decoder.stdout.read(frame_bytes)
      if len(frame) < frame_bytes:
        break  # the last segment is usually shorter
      rl.begin_drawing()
      draw_frame(frame, (out_width, out_height), rect, new=True)
      sample = info.at(segment, seconds)
      if sample is not None:
        if sample.time is not None:
          sample = replace(sample, time=sample.time.astimezone(time_zone))
        hud.render(rect, sample, seconds, job.is_metric, job.car, items)
      rl.end_drawing()
      encoder.stdin.write(memoryview(rl.cpu.screen()).cast("B"))
      done += 1
      if done % CAMERA_FPS == 0:
        print(round(100 * done / len(times)), flush=True)
    encoder.stdin.close()
    returncode = encoder.wait()
  finally:
    decoder.kill()
    encoder.kill()
  if returncode != 0 or done == 0:
    sys.exit(1)


if __name__ == "__main__":
  run(OverlayJob(**json.loads(Path(sys.argv[1]).read_text())))
