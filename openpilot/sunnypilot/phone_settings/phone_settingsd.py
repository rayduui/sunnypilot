#!/usr/bin/env python3
"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.phone_settings.information import PhoneInformation
from openpilot.sunnypilot.phone_settings.link import PORT, get_token, lan_address
from openpilot.sunnypilot.phone_settings.settings import PhoneSettings, SettingsError

PAGE_FILE = Path(__file__).with_name("page.html")
MAX_BODY = 1000  # bytes
MAX_CONNECTIONS = 16
SOCKET_TIMEOUT = 10  # seconds
ADDRESS_INTERVAL = 2  # seconds


class SettingsHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  timeout = SOCKET_TIMEOUT

  @property
  def _server(self) -> "SettingsServer":
    assert isinstance(self.server, SettingsServer)
    return self.server

  def do_GET(self) -> None:
    path = self._path()
    if path == "":
      self._send(200, "text/html; charset=utf-8", PAGE_FILE.read_bytes())
    elif path == "state":
      self._send_json(200, self._server.settings.state())
    elif path == "information":
      self._send_json(200, self._server.information.state())
    elif path == "drives":
      self._send_json(200, self._server.information.drives())
    elif path is not None and path.startswith("drive/"):
      drive = self._server.information.drive(path.removeprefix("drive/"))
      self._send_json(*((404, {"error": "This drive isn't stored anymore"}) if drive is None else (200, drive)))
    else:
      self._send_json(404, {"error": "Not found"})

  def do_POST(self) -> None:
    self.close_connection = True  # the body might not be read
    if self._path() != "change":
      self._send_json(404, {"error": "Not found"})
      return
    try:
      length = int(self.headers.get("Content-Length", 0))
      data = json.loads(self.rfile.read(length)) if 0 < length <= MAX_BODY else None
    except ValueError:
      data = None
    if not isinstance(data, dict):
      self._send_json(400, {"error": "Bad request"})
      return
    try:
      self._server.settings.change(data.get("key"), data.get("value"))
    except SettingsError as e:
      self._send_json(409, {"error": str(e)})
    else:
      self._send_json(200, self._server.settings.state())

  def _path(self) -> str | None:
    """The path after the token, None if the token is wrong."""
    parts = self.path.split("?", maxsplit=1)[0].split("/", 2)
    if len(parts) != 3 or not secrets.compare_digest(parts[1].encode(), self._server.token.encode()):
      return None
    return parts[2]

  def _send_json(self, status: int, data: dict) -> None:
    self._send(status, "application/json", json.dumps(data).encode())

  def _send(self, status: int, content_type: str, body: bytes) -> None:
    self.send_response(status)
    for name, value in {"Content-Type": content_type, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}.items():
      self.send_header(name, value)
    self.end_headers()
    self.wfile.write(body)

  def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # overrides the stdlib
    pass


class SettingsServer(ThreadingHTTPServer):
  daemon_threads = True

  def __init__(self, address: tuple[str, int], token: str, settings: PhoneSettings, information: PhoneInformation):
    self.token = token
    self.settings = settings
    self.information = information
    self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    super().__init__(address, SettingsHandler)

  def server_bind(self) -> None:
    # HTTPServer looks up its own host name here, which can take seconds
    TCPServer.server_bind(self)
    self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]

  def process_request(self, request, client_address) -> None:
    if not self._slots.acquire(blocking=False):
      self.shutdown_request(request)
      return
    try:
      super().process_request(request, client_address)
    except Exception:
      self._slots.release()
      raise

  def process_request_thread(self, request, client_address) -> None:
    try:
      super().process_request_thread(request, client_address)
    finally:
      self._slots.release()

  def handle_error(self, request, client_address) -> None:
    cloudlog.exception("phone settings: request failed")

  def start(self) -> None:
    threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()

  def stop(self) -> None:
    self.shutdown()
    self.server_close()


def main() -> None:
  token = get_token()
  settings = PhoneSettings()
  information = PhoneInformation()
  server: SettingsServer | None = None
  current: str | None = None
  try:
    while True:
      # only listens on this address, so it's never reachable over cellular
      address = lan_address()
      if address != current:
        if server is not None:
          server.stop()
          server = None
        current = None
        if address is not None:
          try:
            server = SettingsServer((address, PORT), token, settings, information)
            server.start()
            current = address
          except OSError:
            cloudlog.exception("phone settings: failed to start, trying again")
      time.sleep(ADDRESS_INTERVAL)
  finally:
    information.stop()
    if server is not None:
      server.stop()


if __name__ == "__main__":
  main()
