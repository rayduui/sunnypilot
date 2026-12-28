import threading
import time

from openpilot.common.test import OpenpilotTestCase
from openpilot.cereal import log, messaging
from openpilot.cereal.messaging import SubMaster, PubMaster
from openpilot.selfdrive.ui.soundd import SELFDRIVE_STATE_TIMEOUT, Soundd, check_selfdrive_timeout_alert
from openpilot.common.params import Params
from openpilot.selfdrive.selfdrived.events import EVENTS, EVENT_NAME, Alert
from openpilot.sunnypilot.selfdrive.selfdrived.events import EVENTS_SP, EVENT_NAME_SP
from openpilot.sunnypilot.selfdrive.ui.alert_volume import EVENT_PARAMS, VOLUME_PARAMS, volume_param
from openpilot.sunnypilot.selfdrive.ui.quiet_mode import ALERTS_ALWAYS_PLAY

AudibleAlert = log.SelfdriveState.AudibleAlert


class TestSoundd(OpenpilotTestCase):
  def test_check_selfdrive_timeout_alert(self, mocker):
    sm = SubMaster(['selfdriveState', 'selfdriveStateSP'])
    pm = PubMaster(['selfdriveState', 'selfdriveStateSP'])

    cs = messaging.new_message('selfdriveState')
    cs.selfdriveState.enabled = True
    threading.Timer(0.01, pm.send, args=("selfdriveState", cs)).start()
    sm.update(100)
    assert sm.updated['selfdriveState']

    sm.recv_time['selfdriveState'] = 0
    clock = mocker.patch("openpilot.selfdrive.ui.soundd.time.monotonic", return_value=SELFDRIVE_STATE_TIMEOUT)
    assert not check_selfdrive_timeout_alert(sm)

    clock.return_value = SELFDRIVE_STATE_TIMEOUT + 0.1
    assert check_selfdrive_timeout_alert(sm)

    clock.return_value = SELFDRIVE_STATE_TIMEOUT + 10
    assert not check_selfdrive_timeout_alert(sm)

  def test_check_selfdrive_timeout_alert_mads_lateral_only(self):
    sm = SubMaster(['selfdriveState', 'selfdriveStateSP'])
    pm = PubMaster(['selfdriveState', 'selfdriveStateSP'])

    for _ in range(100):
      cs = messaging.new_message('selfdriveState')
      cs.selfdriveState.enabled = False

      ss_sp = messaging.new_message('selfdriveStateSP')
      ss_sp.selfdriveStateSP.mads.enabled = True

      pm.send("selfdriveState", cs)
      pm.send("selfdriveStateSP", ss_sp)

      time.sleep(0.01)

      sm.update(0)

      assert not check_selfdrive_timeout_alert(sm)

    for _ in range(SELFDRIVE_STATE_TIMEOUT * 110):
      sm.update(0)
      time.sleep(0.01)

    assert check_selfdrive_timeout_alert(sm)

  @staticmethod
  def play(soundd: Soundd, alert_type: str, sound: int) -> float:
    """The loudest sample of the first second."""
    msg = messaging.new_message('selfdriveState')
    msg.selfdriveState.alertType = alert_type
    msg.selfdriveState.alertSound = sound

    class SM(dict):
      updated = {'selfdriveState': True}
    soundd.get_audible_alert(SM(selfdriveState=msg.selfdriveState.as_reader()))
    return float(abs(soundd.get_sound_data(48000)).max())

  def test_alert_volume(self):
    params = Params()
    for param, alert_type, sound in (("AlertVolumeEngagement", "buttonEnable/enable", AudibleAlert.engage),
                                     ("AlertVolumeEngagement", "buttonCancel/userDisable", AudibleAlert.disengage),
                                     ("AlertVolumeDepart", "e2eChime/permanent", AudibleAlert.prompt)):
      volumes = []
      for level in range(4):
        params.put(param, level, block=True)
        volumes.append(self.play(Soundd(), alert_type, sound))
      assert volumes[0] == 0
      assert abs(volumes[1] / volumes[3] - 0.25) < 0.01 and abs(volumes[2] / volumes[3] - 0.5) < 0.01

  def test_warnings_after_a_quiet_alert_are_loud(self):
    params = Params()
    normal = self.play(Soundd(), "", AudibleAlert.warningSoft)
    for level in range(4):
      for param in VOLUME_PARAMS:
        params.put(param, level, block=True)
      soundd = Soundd()
      self.play(soundd, "buttonEnable/enable", AudibleAlert.engage)
      assert self.play(soundd, "steerUnavailable/softDisable", AudibleAlert.warningSoft) == normal
      # the same sound right after one that's turned down
      soundd = Soundd()
      self.play(soundd, "e2eChime/permanent", AudibleAlert.prompt)
      assert soundd.current_gain == (1.0 if level == 0 else soundd.alert_volume.gain("e2eChime/permanent", AudibleAlert.prompt))
      self.play(soundd, "laneChangeBlocked/warning", AudibleAlert.prompt)
      assert soundd.current_gain == 1.0

  def test_warnings_cannot_be_turned_down(self):
    names = set()
    for events, event_names in ((EVENTS, EVENT_NAME), (EVENTS_SP, EVENT_NAME_SP)):
      for event, alerts in events.items():
        names.add(event_names[event])
        for event_type, alert in alerts.items():
          if isinstance(alert, Alert) and int(alert.audible_alert) in {int(a) for a in ALERTS_ALWAYS_PLAY}:
            assert volume_param(f"{event_names[event]}/{event_type}", int(alert.audible_alert)) is None
    assert volume_param("reverseGear/userDisable", AudibleAlert.warningImmediateUser) is None
    assert EVENT_PARAMS.keys() <= names

  # TODO: add test with micd for checking that soundd actually outputs sounds
