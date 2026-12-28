"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.cereal import log
from openpilot.common.params import Params

AudibleAlert = log.SelfdriveState.AudibleAlert

LEVELS = (0.0, 0.25, 0.5, 1.0)  # off, low, medium and full, of the volume that follows the cabin noise

ENGAGEMENT = "AlertVolumeEngagement"
# Only what's in here can be turned down, every other alert always plays at full volume
EVENT_PARAMS = {
  "speedLimitActive": "AlertVolumeSpeedLimit",
  "speedLimitChanged": "AlertVolumeSpeedLimit",
  "speedLimitPreActive": "AlertVolumeSpeedLimit",
  "speedLimitPending": "AlertVolumeSpeedLimit",
  "speedCameraAhead": "AlertVolumeTrafficCamera",
  "redLightCameraAhead": "AlertVolumeTrafficCamera",
  "e2eChime": "AlertVolumeDepart",  # green light and lead departure
}
ENGAGEMENT_SOUNDS = {"enable": AudibleAlert.engage, "userDisable": AudibleAlert.disengage}
VOLUME_PARAMS = (ENGAGEMENT, *dict.fromkeys(EVENT_PARAMS.values()))


def volume_param(alert_type: str, sound: int) -> str | None:
  """The setting for an alert type like "speedCameraAhead/permanent", None if it can't be turned down."""
  event, _, event_type = alert_type.partition("/")
  if event_type in ENGAGEMENT_SOUNDS:
    # some of these are warnings, like shifting into reverse while engaged
    return ENGAGEMENT if sound == ENGAGEMENT_SOUNDS[event_type] else None
  return EVENT_PARAMS.get(event)


class AlertVolume:
  def __init__(self, params: Params):
    self._params = params
    self._gains: dict[str, float] = {}
    self.load()

  def load(self) -> None:
    self._gains = {param: self._read(param) for param in VOLUME_PARAMS}

  def _read(self, param: str) -> float:
    level = self._params.get(param, return_default=True)
    return LEVELS[level] if isinstance(level, int) and 0 <= level < len(LEVELS) else 1.0

  def gain(self, alert_type: str, sound: int) -> float:
    param = volume_param(alert_type, sound)
    return 1.0 if param is None else self._gains[param]
