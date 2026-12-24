"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import os
import secrets
import socket
import struct
from pathlib import Path

from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths

PORT = 8088  # always the same, so a bookmark on the phone keeps working

SIOCGIFADDR = 0x8915
LAN_INTERFACES = ("wl", "en", "eth")


def lan_address() -> str | None:
  """The device's IPv4 address on Wi-Fi or ethernet, never the cellular one. Also works for its own hotspot."""
  names = sorted((name for _, name in socket.if_nameindex() if name.startswith(LAN_INTERFACES)), key=lambda n: not n.startswith("wl"))
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    if PC:
      try:
        s.connect(("192.0.2.1", 9))  # only picks the interface, UDP doesn't send anything to connect
        return s.getsockname()[0]
      except OSError:
        return None

    import fcntl
    for name in names:
      try:
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", name.encode()[:15]))[20:24])
      except OSError:
        continue  # has no address
  return None


def token_file() -> Path:
  return Path(Paths.log_root()).parent / "phone_settings_token"


def get_token(path: Path | None = None) -> str:
  """
  The secret part of the address. It's kept, so the phone only has to scan the QR code once.
  Not a param, since those can be read remotely. Delete the file and reboot to lock out all phones.
  """
  path = path or token_file()
  try:
    if token := path.read_text().strip():
      return token
  except FileNotFoundError:
    pass

  # The UI and the server can both get here first. Linking a finished file lets only one of them win.
  path.parent.mkdir(parents=True, exist_ok=True)
  temp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
  try:
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
      f.write(secrets.token_urlsafe(12))
      f.flush()
      os.fsync(f.fileno())
    if path.exists() and not path.read_text().strip():
      path.unlink()  # empty, from a power loss
    try:
      os.link(temp, path)
    except FileExistsError:
      pass
  finally:
    temp.unlink(missing_ok=True)
  return path.read_text().strip()


def settings_url(address: str, token: str) -> str:
  return f"http://{address}:{PORT}/{token}/"
