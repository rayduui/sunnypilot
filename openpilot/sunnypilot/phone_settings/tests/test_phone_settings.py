"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import socket
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from openpilot.common.params import Params
from openpilot.sunnypilot.phone_settings import settings as phone_settings
from openpilot.sunnypilot.phone_settings.link import get_token
from openpilot.sunnypilot.phone_settings.phone_settingsd import MAX_BODY, SettingsServer
from openpilot.sunnypilot.phone_settings.settings import EXCLUDED_KEYS, PhoneSettings, SettingsError
from openpilot.sunnypilot.sunnylink.capabilities import generate_capabilities

TOKEN = "secret"


class PhoneSettingsTestCase(unittest.TestCase):
  def setUp(self):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.root = Path(folder.name)
    self.params = Params(str(self.root / "params"))
    self.params.put_bool("IsOffroad", True, block=True)
    self.capabilities = {"brand": "tesla", "tesla_has_vehicle_bus": True}
    patch = mock.patch.object(phone_settings, "generate_capabilities", lambda p: generate_capabilities(p) | self.capabilities)
    patch.start()
    self.addCleanup(patch.stop)
    self.settings = PhoneSettings(self.params)

  def items(self) -> dict[str, dict]:
    return {i["key"]: i for p in self.settings.state()["panels"] for g in p["groups"] for i in g["items"]}


class TestPhoneSettings(PhoneSettingsTestCase):
  def test_toggle(self):
    for value in (True, False):
      self.settings.change("Mads", value)
      self.assertIs(self.params.get("Mads"), value)
      self.assertIs(self.items()["Mads"]["value"], value)

  def test_every_shown_setting_accepts_its_own_values(self):
    for all_capabilities in ({}, dict.fromkeys(("has_longitudinal_control", "has_icbm", "torque_allowed", "is_development", "has_bsm"), True)):
      self.capabilities |= all_capabilities
      items = self.items()
      self.assertGreater(len(items), 30)
      for key in items:
        item = self.items().get(key)
        if item is None or not item["enabled"]:
          continue  # because of an earlier change
        values = [not item["value"]] if item["widget"] == "toggle" else \
                 [o["value"] for o in item["options"]] if "options" in item else [item["min"], item["max"], item["min"] + item["step"]]
        for value in values:
          with self.subTest(key=key, value=value):
            if not self.items().get(key, {}).get("enabled"):
              break
            self.settings.change(key, json.loads(json.dumps(value)))
            if value == "" and item["value"] != value:
              self.assertIsNone(self.params.get(key))
            elif isinstance(value, float):
              self.assertAlmostEqual(self.params.get(key), value)
            else:
              self.assertEqual(self.items()[key]["value"], value)

  def test_nothing_changes_while_driving(self):
    self.params.put_bool("Mads", True, block=True)
    self.params.put_bool("IsOffroad", False, block=True)
    self.assertFalse(any(i["enabled"] for i in self.items().values()))
    with self.assertRaises(SettingsError):
      self.settings.change("Mads", False)
    self.assertTrue(self.params.get_bool("Mads"))

  def test_protected_settings(self):
    self.capabilities |= {"is_development": True, "has_longitudinal_control": True, "brand": "toyota"}
    items = self.items()
    protected = {"SshEnabled", "AdbEnabled", "GithubSshKeys", "GithubUsername", "LongitudinalManeuverMode", "LateralManeuverMode",
                 "IsOffroad", "DongleId", "NotAParam"} | EXCLUDED_KEYS
    for key in (*protected, None, 1, [], {}):
      with self.subTest(key=key):
        self.assertNotIn(str(key), items)
        with self.assertRaises(SettingsError):
          self.settings.change(key, True)

  def test_no_overlap_with_what_sunnylink_blocks(self):
    from openpilot.sunnypilot.sunnylink.athena.sunnylinkd import BLOCKED_PARAMS
    self.assertFalse(BLOCKED_PARAMS & self.items().keys())

  def test_invalid_values(self):
    self.params.put_bool("BlinkerPauseLateralControl", True, block=True)
    for key, values in {"Mads": (1, "1", None, []), "BlinkerMinLateralControlSpeed": (-5, 3, 260, "5", True, float("nan"), float("inf"), None),
                        "AutoLaneChangeTimer": (99, "0", True, None)}.items():
      before = self.params.get(key)
      for value in values:
        with self.subTest(key=key, value=value):
          with self.assertRaises(SettingsError):
            self.settings.change(key, value)
          self.assertEqual(self.params.get(key), before)

  def test_rules(self):
    self.params.put_bool("BlinkerPauseLateralControl", False, block=True)
    self.assertFalse(self.items()["BlinkerMinLateralControlSpeed"]["enabled"])
    with self.assertRaises(SettingsError):
      self.settings.change("BlinkerMinLateralControlSpeed", 10)
    self.settings.change("BlinkerPauseLateralControl", True)
    self.settings.change("BlinkerMinLateralControlSpeed", 10)
    self.assertEqual(self.params.get("BlinkerMinLateralControlSpeed"), 10)
    self.assertIn("TeslaMadsScreenButton", self.items())
    self.capabilities["tesla_has_vehicle_bus"] = False
    self.assertNotIn("TeslaMadsScreenButton", self.items())
    self.capabilities["brand"] = "toyota"
    self.assertNotIn("TeslaCoopSteering", self.items())

  def test_default_torque_tune_is_not_stored(self):
    self.capabilities["torque_allowed"] = True
    self.settings.change("EnforceTorqueControl", True)
    self.assertEqual(self.items()["TorqueControlTune"]["value"], "")
    self.settings.change("TorqueControlTune", 0)
    self.assertEqual((self.params.get("TorqueControlTune"), self.items()["TorqueControlTune"]["value"]), (0.0, 0.0))
    self.settings.change("TorqueControlTune", "")
    self.assertIsNone(self.params.get("TorqueControlTune"))

  def test_every_setting_can_be_shown(self):
    with mock.patch.object(self.settings, "_check", return_value=True), mock.patch.object(phone_settings.cloudlog, "exception") as log:
      self.items()
      log.assert_not_called()

  def test_unknown_rule_locks(self):
    self.assertFalse(self.settings._check({"type": "new_rule"}, {}))

  def test_units(self):
    for metric, unit in ((True, "km/h"), (False, "mph")):
      self.params.put_bool("IsMetric", metric, block=True)
      self.assertEqual(self.items()["BlinkerMinLateralControlSpeed"]["unit"], unit)

  def test_sunnylink_sees_the_change(self):
    self.settings.change("Mads", True)
    before = int(self.params.get("ParamsVersion"))
    self.settings.change("Mads", False)
    self.assertEqual(int(self.params.get("ParamsVersion")), before + 1)


class TestServer(PhoneSettingsTestCase):
  def setUp(self):
    super().setUp()
    self.server = SettingsServer(("127.0.0.1", 0), TOKEN, self.settings)
    self.server.start()
    self.addCleanup(lambda: self.server.stop())

  def request(self, path: str, body: bytes | None = None) -> tuple[int, bytes]:
    try:
      with urllib.request.urlopen(f"http://127.0.0.1:{self.server.server_port}{path}", body, timeout=5) as r:
        return r.status, r.read()
    except urllib.error.HTTPError as e:
      return e.code, e.read()

  def test_page_and_change(self):
    status, page = self.request(f"/{TOKEN}/")
    self.assertEqual(status, 200)
    self.assertIn(b"<!DOCTYPE html>", page)
    status, data = self.request(f"/{TOKEN}/change", json.dumps({"key": "Mads", "value": False}).encode())
    self.assertEqual((status, self.params.get_bool("Mads")), (200, False))
    self.assertEqual(json.loads(data), json.loads(self.request(f"/{TOKEN}/state")[1]))

  def test_needs_the_token(self):
    self.params.put_bool("Mads", True, block=True)
    body = json.dumps({"key": "Mads", "value": False}).encode()
    for path in ("/", "/change", "/wrong/change", "//change", f"/{TOKEN[:-1]}/change", f"/{TOKEN}x/change", f"/{TOKEN.upper()}/change"):
      with self.subTest(path=path):
        self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request(path, body)[0], 404)
    self.assertTrue(self.params.get_bool("Mads"))

  def test_restarts_right_after_a_drive(self):
    # closed by the server first, so the port stays in TIME_WAIT
    with socket.create_connection(("127.0.0.1", self.server.server_port)) as phone:
      phone.sendall(f"GET /{TOKEN}/state HTTP/1.1\r\nConnection: close\r\n\r\n".encode())
      while phone.recv(65536):
        pass
    self.server.stop()
    self.server = SettingsServer(("127.0.0.1", self.server.server_port), TOKEN, self.settings)
    self.server.start()
    self.addCleanup(self.server.server_close)
    self.assertEqual(self.request(f"/{TOKEN}/state")[0], 200)

  def test_bad_requests(self):
    for body in (b"", b"{", b"[]", b"null", b"\xff", b" " * (MAX_BODY + 1)):
      with self.subTest(body=body[:5]):
        self.assertEqual(self.request(f"/{TOKEN}/change", body)[0], 400)
    self.assertEqual(self.request(f"/{TOKEN}/change", b'{"key": "SshEnabled", "value": true}')[0], 409)
    self.assertEqual(self.request(f"/{TOKEN}/../settings.py")[0], 404)


class TestToken(unittest.TestCase):
  def test_kept_and_private(self):
    with tempfile.TemporaryDirectory() as folder:
      path = Path(folder) / "new" / "token"
      tokens: list[str] = []
      threads = [threading.Thread(target=lambda: tokens.append(get_token(path))) for _ in range(8)]
      for t in threads:
        t.start()
      for t in threads:
        t.join()
      self.assertEqual(len(tokens), 8)
      self.assertEqual(len(set(tokens)), 1)
      self.assertGreaterEqual(len(tokens[0]), 16)
      self.assertEqual(get_token(path), tokens[0])
      self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
      self.assertEqual(list(path.parent.iterdir()), [path])

  def test_empty_file(self):
    with tempfile.TemporaryDirectory() as folder:
      path = Path(folder) / "token"
      path.touch()
      self.assertTrue(get_token(path))


if __name__ == "__main__":
  unittest.main()
