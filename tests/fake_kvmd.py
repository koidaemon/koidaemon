# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""A stand-in for PiKVM's kvmd HTTP API, enough to test the pikvm backend.

It follows kvmd where the backend depends on its behaviour: the JSON
envelope, the login headers, running the video streamer only while a
client watches through the WebSocket, releasing every held key and mouse
button when a WebSocket client leaves, refusing to change the drive while
it is connected, and quietly dropping the CD flag for images too big to be
CDs.
"""

from __future__ import annotations

import http.server
import json
import sys
import threading
import urllib.parse
from dataclasses import dataclass

from koidaemon import websocket


def make_jpeg(width: int, height: int) -> bytes:
    """A JPEG with just the headers that carry its size."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = (b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
            + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01")
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: object         # case-insensitive, as HTTP headers are
    body: bytes


class _QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        # Clients that give up on an upload leave nobody to answer.
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


class FakeKVMD:
    def __init__(self, user: str = "admin", password: str = "secret") -> None:
        self.user = user
        self.password = password
        self.requests: list[Request] = []

        # Video.  signal is what the target sends, None for nothing.  Like
        # kvmd, the streamer only runs while a WebSocket client watches,
        # unless it is set to stream forever.
        self.signal: tuple[int, int] | None = (1920, 1080)
        self.stream_forever = False
        # Snapshots answered 503 before the streamer has a frame.
        self.unready_snapshots = 0
        # Served instead of a JPEG of the signal's size, when set.
        self.snapshot_data: bytes | None = None
        self.watchers = 0
        self.watch_count = 0
        # WebSocket clients that have come and gone.
        self.watches_ended = 0
        # Keys and mouse buttons held down, as kvmd tracks them.
        self.held_keys: set[str] = set()
        self.held_buttons: set[str] = set()
        # Whether kvmd could last send reports to the target.
        self.hid_online = {"keyboard": True, "mouse": True}
        # A GL.iNet's USB link to the target; PiKVM gives None.
        self.hid_connected: bool | None = None
        self.pongs: list[bytes] = []
        self._lock = threading.Lock()

        # Mass storage.
        self.msd_enabled = True
        # Whether the drive is in the USB gadget, as a GL.iNet's is not
        # until virtual media is turned on.
        self.msd_online = True
        self.images: dict[str, dict] = {}
        self.uploads: dict[str, bytes] = {}
        self.drive = {"image": None, "connected": False, "cdrom": False, "rw": False}
        self.cdrom_limit = 10 * 1024 * 1024
        # Like kvmd, which finds images by watching its storage, an upload
        # is only listed, and can only be selected, after this many more
        # requests for the drive's state.
        self.unlisted_reads = 1
        self._unlisted: dict[str, int] = {}
        # A deleted image stays listed for as many, and until then cannot
        # be uploaded again.
        self.relisted_reads = 1
        self._deleted: dict[str, tuple[int, dict]] = {}

        # A switch: its ports, and the active one, as kvmd names them.  None
        # for a KVM without one, which has no /api/switch.
        self.ports: list[str] | None = None
        self.active_port: str | None = None
        # Requests for the switch's state that still show the old port
        # after a change, as a real switch takes a moment.
        self.switch_lag = 0
        self._lagging = 0
        self._previous_port: str | None = None

        # Report no signal as a GL.iNet KVM does.
        self.gl_no_signal = False

        # Misbehaviour, for testing how the backend copes.
        self.answer_everything_with: tuple[int, bytes] | None = None
        self.ignore_connect = False
        self.refuse_writable = False

        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                fake._handle(self, "GET")

            def do_POST(self) -> None:
                fake._handle(self, "POST")

        self._server = _QuietServer(("127.0.0.1", 0), Handler)
        # A short poll interval makes shutting down quick.
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,),
                                        daemon=True)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self._server.server_address[1]

    def __enter__(self) -> "FakeKVMD":
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def streaming(self) -> bool:
        return self.stream_forever or self.watchers > 0

    def calls(self, path: str) -> list[Request]:
        """The requests made to one API path, e.g. "hid/print"."""
        return [request for request in self.requests if request.path == "/api/" + path]

    # ------------------------------------------------------------------

    def _handle(self, handler, method: str) -> None:
        parsed = urllib.parse.urlsplit(handler.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        request = Request(method, parsed.path, query, handler.headers, body)
        self.requests.append(request)

        if self.answer_everything_with is not None:
            status, data = self.answer_everything_with
            handler.send_response(status)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return

        if (handler.headers.get("X-KVMD-User") != self.user
                or handler.headers.get("X-KVMD-Passwd") != self.password):
            self._json(handler, 401, False, {"error": "ForbiddenError", "error_msg": "Forbidden"})
            return

        route = getattr(self, "_route_" + parsed.path[len("/api/"):].replace("/", "_"), None)
        if route is None:
            self._json(handler, 404, False, {"error": "NotFound", "error_msg": "no route"})
            return
        route(handler, request)

    def _json(self, handler, status: int, ok: bool, result: dict) -> None:
        data = json.dumps({"ok": ok, "result": result}).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _ok(self, handler, result: dict | None = None) -> None:
        self._json(handler, 200, True, result or {})

    def _fail(self, handler, error: str, message: str) -> None:
        self._json(handler, 400, False, {"error": error, "error_msg": message})

    # Video.

    def _route_ws(self, handler, request) -> None:
        stream = request.query.get("stream", "1") in ("1", "true")
        # Counted before answering, so that a client sees itself watching
        # as soon as it has connected.
        with self._lock:
            self.watch_count += 1
            if stream:
                self.watchers += 1
        try:
            handler.send_response(101)
            handler.send_header("Upgrade", "websocket")
            handler.send_header("Connection", "Upgrade")
            handler.send_header("Sec-WebSocket-Accept",
                                websocket.accept_key(request.headers["Sec-WebSocket-Key"]))
            handler.end_headers()
            handler.close_connection = True
            # kvmd sends events straight away, and pings to check the
            # client is still there.
            handler.wfile.write(websocket.encode_frame(0x1, b'{"event_type": "loop"}'))
            handler.wfile.write(websocket.encode_frame(websocket.OPCODE_PING, b"still there?"))
            self._read_websocket(handler)
        except OSError:
            # The client hung up.
            pass
        finally:
            with self._lock:
                if stream:
                    self.watchers -= 1
                # Like kvmd's _on_ws_closed: release everything held.
                self.held_keys.clear()
                self.held_buttons.clear()
                self.watches_ended += 1

    def _read_websocket(self, handler) -> None:
        while True:
            try:
                opcode, payload = websocket.read_frame(handler.rfile)
            except (OSError, websocket.WebSocketError):
                return
            if opcode == websocket.OPCODE_PONG:
                self.pongs.append(payload)
            elif opcode == websocket.OPCODE_CLOSE:
                handler.wfile.write(websocket.encode_frame(websocket.OPCODE_CLOSE, payload))
                return

    def _route_streamer(self, handler, request) -> None:
        if not self.streaming:
            self._ok(handler, {"streamer": None})
            return
        # Without a signal kvmd reports its last resolution, or a default.
        width, height = self.signal or (640, 480)
        source = {"online": self.signal is not None,
                  "resolution": {"width": width, "height": height}}
        if self.gl_no_signal and self.signal is None:
            # A GL.iNet KVM says its source is online, with no signal.
            source.update(online=True, real_resolution="no_signal")
        self._ok(handler, {"streamer": {"source": source}})

    def _route_streamer_snapshot(self, handler, request) -> None:
        if self.streaming and self.signal is not None and self.unready_snapshots:
            self.unready_snapshots -= 1
            self._unavailable(handler)
            return
        if not self.streaming or self.signal is None:
            self._unavailable(handler)
            return
        if self.snapshot_data is not None:
            data = self.snapshot_data
        else:
            data = make_jpeg(*self.signal)
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _unavailable(self, handler) -> None:
        self._json(handler, 503, False, {"error": "UnavailableError",
                                         "error_msg": "Service Unavailable"})

    # Keyboard and mouse: accepted and recorded.

    def _route_hid(self, handler, request) -> None:
        self._ok(handler, {"enabled": True, "online": True, "busy": False,
                           "connected": self.hid_connected,
                           "keyboard": {"online": self.hid_online["keyboard"]},
                           "mouse": {"online": self.hid_online["mouse"]}})

    def _route_hid_print(self, handler, request) -> None:
        self._ok(handler)

    def _route_hid_events_send_key(self, handler, request) -> None:
        self._hold(self.held_keys, request.query["key"], request.query.get("state"))
        self._ok(handler)

    def _route_hid_events_send_mouse_button(self, handler, request) -> None:
        self._hold(self.held_buttons, request.query["button"], request.query.get("state"))
        self._ok(handler)

    def _hold(self, held: set, name: str, state: str | None) -> None:
        # Without a state, kvmd presses and releases.
        with self._lock:
            if state == "1":
                held.add(name)
            else:
                held.discard(name)

    _route_hid_events_send_mouse_move = _route_hid_print
    _route_hid_events_send_mouse_wheel = _route_hid_print

    # Switch.

    def _route_switch(self, handler, request) -> None:
        if self.ports is None:
            self._json(handler, 404, False, {"error": "NotFound", "error_msg": "no route"})
            return
        active = self.active_port
        if self._lagging > 0:
            self._lagging -= 1
            active = self._previous_port
        self._ok(handler, {"summary": {"active_id": active, "synced": True},
                           "model": {"ports": [{"id": port} for port in self.ports]}})

    def _route_switch_set_active(self, handler, request) -> None:
        port = request.query.get("port")
        if self.ports is None or port not in self.ports:
            self._fail(handler, "ValidatorError", "bad port %r" % port)
            return
        # Like a switch, the USB devices go with the port: kvmd's keys are
        # released, and the drive stays as it is (the target loses it).
        self._previous_port, self.active_port = self.active_port, port
        self._lagging = self.switch_lag
        with self._lock:
            self.held_keys.clear()
            self.held_buttons.clear()
        self._ok(handler)

    # Mass storage.

    def _route_msd(self, handler, request) -> None:
        for name in list(self._unlisted):
            self._unlisted[name] -= 1
            if self._unlisted[name] < 0:
                del self._unlisted[name]
        for name, (reads, image) in list(self._deleted.items()):
            if reads:
                self._deleted[name] = (reads - 1, image)
            else:
                del self._deleted[name]
        if not self.msd_enabled:
            self._ok(handler, {"enabled": False, "online": False, "drive": None,
                               "storage": None})
            return
        drive = dict(self.drive)
        if drive["image"] is not None:
            drive["image"] = {"name": drive["image"], "size": self.images[drive["image"]]["size"]}
        self._ok(handler, {"enabled": True, "online": self.msd_online, "busy": False,
                           "drive": drive,
                           "storage": {"images": self._listed_images(), "parts": {}}})

    def _listed_images(self) -> dict:
        listed = {name: image for name, image in self.images.items()
                  if name not in self._unlisted}
        listed.update((name, image) for name, (_, image) in self._deleted.items())
        return listed

    def _route_msd_write(self, handler, request) -> None:
        name = request.query["image"]
        if name in self._deleted:
            self._fail(handler, "MsdImageExistsError", "This image is already exists")
            return
        expected = int(request.headers.get("Content-Length") or 0)
        if len(request.body) < expected:
            # The upload was cut short.  Like kvmd, drop it if asked to.
            if request.query.get("remove_incomplete") != "1":
                self.images[name] = {"size": len(request.body), "complete": False}
            self._fail(handler, "MsdWriteError", "the upload stopped short")
            return
        self.images[name] = {"size": len(request.body), "complete": True}
        self.uploads[name] = request.body
        if self.unlisted_reads:
            self._unlisted[name] = self.unlisted_reads
        self._ok(handler, {"image": {"name": name, "size": len(request.body), "written": 0}})

    def _route_msd_remove(self, handler, request) -> None:
        if self.drive["connected"]:
            self._fail(handler, "MsdConnectedError", "the drive is connected")
            return
        name = request.query.get("image")
        if name not in self.images:
            self._fail(handler, "MsdUnknownImageError", "no such image")
            return
        image = self.images.pop(name)
        if self.relisted_reads:
            self._deleted[name] = (self.relisted_reads, image)
        self.uploads.pop(name, None)
        if self.drive["image"] == name:
            self.drive["image"] = None
        self._ok(handler)

    def _route_msd_set_params(self, handler, request) -> None:
        if self.drive["connected"]:
            self._fail(handler, "MsdConnectedError", "the drive is connected")
            return
        name = request.query.get("image")
        if name not in self._listed_images() or name not in self.images:
            self._fail(handler, "MsdUnknownImageError", "no such image")
            return
        self.drive["image"] = name
        size = self.images[name]["size"]
        cdrom = request.query.get("cdrom") == "1"
        # Like kvmd, quietly refuse to make an oversized image a CD, and
        # never make a CD writable.
        self.drive["cdrom"] = cdrom and size <= self.cdrom_limit
        writable = request.query.get("rw") == "1" and not self.drive["cdrom"]
        self.drive["rw"] = writable and not self.refuse_writable
        self._ok(handler)

    def _route_msd_set_connected(self, handler, request) -> None:
        connect = request.query.get("connected") == "1"
        if connect == self.drive["connected"]:
            error = "MsdConnectedError" if connect else "MsdDisconnectedError"
            self._fail(handler, error, "already in that state")
            return
        if connect and self.drive["image"] is None:
            self._fail(handler, "MsdImageNotSelected", "no image selected")
            return
        if not self.ignore_connect:
            self.drive["connected"] = connect
        self._ok(handler)
