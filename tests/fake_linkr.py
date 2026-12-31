# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""A stand-in for the Radxa Linkr: its public API, and the private API
its web interface uses for disk images and video, answering as a Linkr
running firmware 1.6.0 did."""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
import threading
import urllib.parse

from koidaemon import websocket
from koidaemon.backends import linkr_storage as proto

from fake_kvmd import make_jpeg


class FakeLinkr:
    def __init__(self, token: str = "radxa_linkr_secret", user: str = "admin",
                 password: str = "hunter2", keep_alive: bool = False) -> None:
        self.token = token
        # How many connections it has taken; with keep_alive, a connection
        # can carry many requests, as a real Linkr's can.
        self.connections = 0
        # Set to close each connection after one request without saying
        # so, as a Linkr may close one left idle.
        self.close_quietly = False
        # Do not answer requests for this path until let_go is set; held
        # is set once one has come.
        self.hold_path: str | None = None
        self.held = threading.Event()
        self.let_go = threading.Event()
        # How many control requests to refuse for coming too fast, as a
        # real Linkr does past five a second.
        self.too_many = 0
        # And how many private requests about images, likewise.
        self.storage_too_many = 0
        self.user = user
        self.password = password
        self.screen = (1920, 1080)
        # Each list of events posted to /api/public/control, in order.
        self.controls: list[list] = []
        self.snapshots = 0
        self.headers: list = []
        # Set to make the control request answer this, e.g. {"code": 1, ...}.
        self.control_answer: dict | None = None
        # Served instead of a JPEG of the screen's size, when set.
        self.snapshot_data: bytes | None = None

        # The private API.
        self.logins = 0
        self.jwts: set[str] = set()
        # Stored images by name, and what each upload in progress has.
        self.images: dict[str, bytes] = {}
        self.partial: dict[str, dict[int, bytes]] = {}
        self.mounted = ""
        self.space = 10 * 1024 * 1024 * 1024
        # Requests to /api/storage, as (method, path, body).
        self.storage_calls: list[tuple] = []
        # Every WsMessage the client sent, decoded.
        self.ws_messages: list[dict] = []
        # Misbehaviour: expire the token after this many chunks, say there
        # is no space at the start of an upload, stop answering when sent
        # this chunk, or once every chunk is in.
        self.expire_after_chunks: int | None = None
        self.no_space = False
        self.stall_at_chunk: int | None = None
        # While it does not answer that chunk, keep saying other things.
        self.chatty = False
        # Seconds to wait before answering each chunk.
        self.chunk_delay = 0.0
        self.stall_at_end = False
        # Ping the client before answering this chunk, or once every chunk
        # is in, and answer only once it has answered.  As a real Linkr
        # does at its next ping, drop a client that did not, here after
        # ping_wait seconds.
        self.ping_at_chunk: int | None = None
        self.ping_at_end = False
        self.ping_wait = 1.0
        # Expire the token just before the ping.
        self.expire_at_ping = False
        # Drop the connection, without a close frame, instead of answering
        # these chunks: each entry does it once.  The chunk is not kept.
        self.drop_at_chunks: list[int] = []
        # Drop it once every chunk is in, before or after storing the image.
        self.drop_before_end = False
        self.drop_after_end = False
        # The pongs that came with a good token, decoded.
        self.pongs: list[dict] = []
        # How many times to fail to finish an upload that has every chunk.
        self.fail_end = 0
        # Whether the USB device has mass storage, as firmware 1.8.0 says
        # in /api/usb/status; None for earlier firmware, which does not
        # have it.  With it, .iso files go in a CD drive of their own.
        self.mass_storage: bool | None = None
        # Whether the target locks the CD drive, as Linux does.
        self.cd_locked = False
        # How many mounts, unmounts and deletes to refuse for being busy.
        self.busy = 0

        # Video: the device-wide mode (0 WebRTC, 1 MJPEG), every mode
        # written, the media tokens handed out, and the JPEGs the media
        # WebSocket sends in turn, the last one again and again.
        self.codec = 0
        self.codec_writes: list[int] = []
        self.media_tokens: set[str] = set()
        self.media_frames: list[bytes] = [make_jpeg(1920, 1080)]
        self.media_subprotocols: list[str] = []
        # Set to close the media WebSocket once every frame has gone.
        self.media_close_after_frames = False
        # How many media WebSockets, the first ones opened, send one frame
        # and then nothing, as a real Linkr's sometimes do; and how many
        # have been opened.
        self.media_stalls = 0
        # How many, the first ones opened, send nothing at all, as when the
        # target sent no video when they were opened.
        self.media_silent = 0
        # Whether the target's screen is asleep, until a key or the mouse
        # wakes it: no snapshot, and nothing on a media WebSocket opened
        # meanwhile.
        self.asleep = False
        self.media_sockets = 0
        # The web interface's mouse mode: 0 absolute, 1 relative.
        self.coordinate_mode = 0
        # The input messages that came on media WebSockets.
        self.media_input: list[bytes] = []

        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1" if keep_alive else "HTTP/1.0"

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.connections += 1

            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == fake.hold_path:
                    fake.held.set()
                    fake.let_go.wait(10)
                fake._handle(self, "GET")
                self.close_connection = self.close_connection or fake.close_quietly

            def do_POST(self) -> None:
                if self.path == fake.hold_path:
                    fake.held.set()
                    fake.let_go.wait(10)
                fake._handle(self, "POST")
                self.close_connection = self.close_connection or fake.close_quietly

            def do_DELETE(self) -> None:
                fake._handle(self, "DELETE")
                self.close_connection = self.close_connection or fake.close_quietly

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,),
                                        daemon=True)
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self._server.server_address[1]

    def __enter__(self) -> "FakeLinkr":
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._server.shutdown()
        self._server.server_close()

    def expire_tokens(self) -> None:
        self.jwts.clear()

    def _send(self, handler, status: int, body: bytes, content_type: str) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _json(self, handler, status: int, answer: dict) -> None:
        self._send(handler, status, json.dumps(answer).encode(), "application/json")

    def _ok(self, handler, data=None) -> None:
        self._json(handler, 200, {"code": 0, "data": {} if data is None else data})

    def _handle(self, handler, method: str) -> None:
        if handler.path == "/ws" and handler.headers.get("Upgrade", "").lower() == "websocket":
            self._websocket(handler)
            return
        if (handler.path.startswith("/ws/media?")
                and handler.headers.get("Upgrade", "").lower() == "websocket"):
            self._media(handler)
            return
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        self.headers.append(handler.headers)

        if handler.path.startswith("/api/public/"):
            self._public(handler, method, body)
        elif handler.path == "/api/account/login" and method == "POST":
            self._login(handler, body)
        elif handler.path in ("/api/video/codec", "/api/rtc/whep", "/api/mouse"):
            if handler.headers.get("Authorization", "")[7:] not in self.jwts:
                self._json(handler, 403, {"code": 403, "message": "No Permisson"})
                return
            self._video(handler, method, json.loads(body) if body else None)
        elif handler.path.startswith(("/api/storage/", "/api/usb/")):
            if handler.headers.get("Authorization", "")[7:] not in self.jwts:
                self._json(handler, 403, {"code": 403, "message": "No Permisson"})
                return
            if self.storage_too_many:
                self.storage_too_many -= 1
                self._json(handler, 429, {"code": 429, "message":
                                          "Too many requests. Try again in 999.9ms"})
                return
            self._storage(handler, method, handler.path, json.loads(body) if body else None)
        elif method == "GET" and handler.path in ("/api/device/info", "/api/device/version"):
            if handler.headers.get("Authorization", "")[7:] not in self.jwts:
                self._json(handler, 403, {"code": 403, "message": "No Permisson"})
            elif handler.path == "/api/device/info":
                self._ok(handler, {"model": "Radxa Linkr", "sn": "5980169cce5397d5",
                                   "eth0_mac": "06:41:99:83:8c:6a", "domain_name": ""})
            else:
                self._ok(handler, {"version": "1.0.0"})
        else:
            self._json(handler, 404, {"code": 404, "data": None, "message": "Not Found"})

    # Public API.

    def _public(self, handler, method: str, body: bytes) -> None:
        if handler.headers.get("Authorization") != "token %s" % self.token:
            self._json(handler, 403, {"code": 403, "data": None, "message": "No Permission"})
            return
        if method == "GET" and handler.path == "/api/public/snapshot":
            self.snapshots += 1
            if self.codec != 0 or self.asleep:
                # As a real Linkr answers outside the WebRTC mode.
                self._json(handler, 200, {"code": 1, "message": "snapshot failed"})
                return
            data = self.snapshot_data or make_jpeg(*self.screen)
            self._send(handler, 200, data, "image/jpeg")
        elif method == "POST" and handler.path == "/api/public/control":
            if self.too_many:
                self.too_many -= 1
                self._json(handler, 429, {"code": 429, "message":
                                          "Too many requests. Try again in 999.9ms"})
                return
            events = json.loads(body)["events"]
            self.controls.append(events)
            if any(event[0] != "delay" for event in events):
                self.asleep = False
            if not events or len(events) > 128:
                # What a real Linkr (firmware 1.6.0) answers.
                self._json(handler, 200, {"code": 1, "message": "control failed"})
                return
            self._json(handler, 200, self.control_answer
                       or {"code": 0, "data": None, "message": "success"})
        else:
            self._json(handler, 404, {"code": 404, "data": None, "message": "Not Found"})

    # Private API.

    def _login(self, handler, body: bytes) -> None:
        request = json.loads(body)
        expected = hashlib.sha256(("RADXA_FIXED_SALT_v1" + self.password).encode()).hexdigest()
        if request.get("username") != self.user or request.get("passwd") != expected:
            self._json(handler, 200, {"code": 1, "message": "password incorrect"})
            return
        self.logins += 1
        jwt = "jwt-%d" % self.logins
        # A user's last token stops working when the user logs in again.
        self.jwts = {jwt}
        self._ok(handler, {"token": jwt})

    def _storage(self, handler, method: str, path: str, body) -> None:
        self.storage_calls.append((method, path, body))
        if method == "GET" and path == "/api/storage/list":
            listed = [{"name": name, "md5": "", "size": len(data),
                       "mod_time": "2021-01-01T12:00:00Z"}
                      for name, data in self.images.items()]
            listed += [{"name": name + proto.INCOMPLETE, "md5": "",
                        "size": sum(map(len, parts.values())),
                        "mod_time": "2021-01-01T12:00:00Z"}
                       for name, parts in self.partial.items() if name not in self.images]
            self._ok(handler, {"list": listed, "mounted": self.mounted})
        elif method == "GET" and path == "/api/storage/space":
            used = sum(map(len, self.images.values()))
            used += sum(len(part) for parts in self.partial.values()
                        for part in parts.values())
            self._ok(handler, {"total": self.space, "used": used, "free": self.space - used})
        elif method == "GET" and path == "/api/usb/status" and self.mass_storage is not None:
            self._ok(handler, {"phase": "ready", "pending": False, "applied": {
                "functions": {"keyboard": True, "absolute_mouse": True,
                              "relative_mouse": True, "mass_storage": self.mass_storage}},
                "observed": {"luns": self._luns() if self.mass_storage else []}})
        elif method != "GET" and self.busy:
            self.busy -= 1
            self._json(handler, 200, {"code": 1, "message":
                                      "another USB operation is in progress"})
        elif method == "POST" and path == "/api/storage/mount":
            if self.mass_storage is False:
                self._json(handler, 200, {"code": 1, "message":
                                          "enable and apply mass storage before inserting media"})
                return
            if body["filename"] not in self.images:
                self._json(handler, 200, {"code": 1, "msg": "no such file"})
                return
            self.mounted = body["filename"]
            self._ok(handler)
        elif (method == "POST" and path == "/api/storage/unmount" and self.cd_locked
              and self.mass_storage and self.mounted.endswith(".iso")):
            self._json(handler, 200, {"code": 1, "message":
                                      "host prevents medium removal: write functions/"
                                      "mass_storage.usb0/lun.0/file: device or resource busy"})
        elif method == "POST" and path == "/api/storage/unmount":
            self.mounted = ""
            self._ok(handler)
        elif method == "DELETE" and path == "/api/storage/file":
            name = body["filename"]
            if name == self.mounted:
                self._json(handler, 200, {"code": 1, "msg": "file is mounted"})
                return
            self.images.pop(name, None)
            self.partial.pop(name.removesuffix(proto.INCOMPLETE), None)
            self._ok(handler)
        else:
            self._json(handler, 404, {"code": 404, "message": "Not Found"})

    def _luns(self) -> list[dict]:
        luns = []
        for index, cdrom in enumerate((True, False)):
            file = self.mounted if self.mounted.endswith(".iso") == cdrom else ""
            luns.append({"index": index, "file": file, "read_only": cdrom, "cdrom": cdrom,
                         "removable": True, "media_present": bool(file)})
        return luns

    def _video(self, handler, method: str, body) -> None:
        if handler.path == "/api/video/codec" and method == "GET":
            self._ok(handler, {"video_codec": self.codec})
        elif handler.path == "/api/video/codec" and method == "POST":
            self.codec = body["video_codec"]
            self.codec_writes.append(self.codec)
            self._ok(handler)
        elif handler.path == "/api/mouse" and method == "GET":
            self._ok(handler, {"enable_mouse": 1, "coordinate_mode": self.coordinate_mode})
        elif handler.path == "/api/rtc/whep" and method == "POST":
            if body.get("offer") != "ws_mjpeg" or self.codec != 1:
                self._json(handler, 200, {"code": 1, "message": "called Whep with error"})
                return
            token = "media-%d" % len(self.media_tokens)
            self.media_tokens.add(token)
            self._ok(handler, {"answer": token, "stream_id": 1})
        else:
            self._json(handler, 404, {"code": 404, "message": "Not Found"})

    # The media WebSocket, for video.

    def _media(self, handler) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
        token = (query.get("authorization") or [""])[0]
        if token not in self.media_tokens:
            self._json(handler, 403, {"code": 403, "message": "No Permisson"})
            return
        self.media_tokens.discard(token)
        self.media_subprotocols.append(handler.headers.get("Sec-WebSocket-Protocol", ""))
        handler.send_response(101)
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Protocol", "ws-media")
        handler.send_header("Sec-WebSocket-Accept",
                            websocket.accept_key(handler.headers["Sec-WebSocket-Key"]))
        handler.end_headers()
        handler.close_connection = True
        closed = threading.Event()

        def read() -> None:
            try:
                while True:
                    opcode, payload = websocket.read_frame(handler.rfile)
                    if opcode == websocket.OPCODE_CLOSE:
                        with self._lock:
                            handler.wfile.write(websocket.encode_frame(websocket.OPCODE_CLOSE,
                                                                       payload))
                        return
                    if opcode == websocket.OPCODE_BINARY:
                        self.media_input.append(payload)
            except (OSError, websocket.WebSocketError):
                return
            finally:
                closed.set()

        threading.Thread(target=read, daemon=True).start()
        with self._lock:
            self.media_sockets += 1
            stalls = self.media_sockets <= self.media_stalls
            silent = self.asleep or self.media_sockets <= self.media_silent
        sent = 0
        while not closed.is_set():
            if silent or stalls and sent:
                closed.wait(0.01)
                continue
            frames = self.media_frames
            if sent >= len(frames) and self.media_close_after_frames:
                # The reader thread's file keeps the socket open, so shut
                # it down for the client to see the end.
                handler.connection.shutdown(socket.SHUT_RDWR)
                return
            frame = frames[min(sent, len(frames) - 1)]
            sent += 1
            try:
                with self._lock:
                    handler.wfile.write(websocket.encode_frame(websocket.OPCODE_BINARY, frame))
                    handler.wfile.flush()
            except OSError:
                return
            closed.wait(0.01)

    # The WebSocket, for uploads.

    def _websocket(self, handler) -> None:
        handler.send_response(101)
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept",
                            websocket.accept_key(handler.headers["Sec-WebSocket-Key"]))
        handler.end_headers()
        handler.close_connection = True
        # Like a Linkr, say something unasked first.
        self._reply(handler, {proto.MESSAGE_TYPE: 7, proto.MESSAGE: "wifi"})
        chunks_seen = 0
        while True:
            try:
                opcode, payload = websocket.read_frame(handler.rfile)
            except (OSError, websocket.WebSocketError):
                return
            if opcode == websocket.OPCODE_CLOSE:
                handler.wfile.write(websocket.encode_frame(websocket.OPCODE_CLOSE, payload))
                return
            if opcode != websocket.OPCODE_BINARY:
                continue
            message = proto.decode(payload)
            kind = message.get(proto.MESSAGE_TYPE, 0)
            request_field, answer_field = proto.FIELDS.get(kind, (None, None))
            request = proto.decode(message.get(request_field, b"")) if request_field else {}
            self.ws_messages.append({"type": kind, "token": message.get(proto.TOKEN, b"").decode(),
                                     "request": request})
            if message.get(proto.TOKEN, b"").decode() not in self.jwts:
                self._no_permission(handler)
                continue
            name = request.get(2, b"").decode()
            md5 = request.get(3, b"").decode()
            if kind == proto.UPLOAD_START:
                if self.no_space:
                    self._reply(handler, {proto.MESSAGE_TYPE: kind, proto.MESSAGE_CODE: 1,
                                          proto.MESSAGE: "no_space"})
                    continue
                parts = self.partial.setdefault(name, {})
                self._answer(handler, kind, answer_field,
                             [(2, md5), (3, len(parts))])
            elif kind == proto.UPLOAD_CHUNK:
                index = request.get(4, 0)
                if index == self.stall_at_chunk:
                    if self.chatty:
                        self._chatter(handler)
                    continue
                if index in self.drop_at_chunks:
                    self.drop_at_chunks.remove(index)
                    return
                if index == self.ping_at_chunk:
                    self.ping_at_chunk = None
                    if not self._ping(handler):
                        return
                # Not time.sleep(), which the tests replace.
                threading.Event().wait(self.chunk_delay)
                self.partial[name][index] = request.get(5, b"")
                chunks_seen += 1
                if self.expire_after_chunks is not None and chunks_seen >= self.expire_after_chunks:
                    self.expire_after_chunks = None
                    self.expire_tokens()
                self._answer(handler, kind, answer_field, [(1, md5), (2, index + 1)])
            elif kind == proto.UPLOAD_END:
                if self.stall_at_end:
                    continue
                if self.ping_at_end:
                    self.ping_at_end = False
                    if not self._ping(handler):
                        return
                if self.fail_end:
                    self.fail_end -= 1
                    self._reply(handler, {proto.MESSAGE_TYPE: kind, proto.MESSAGE_CODE: 1,
                                          proto.MESSAGE: "upload file end failed"})
                    continue
                if self.drop_before_end:
                    self.drop_before_end = False
                    return
                parts = self.partial.pop(name)
                data = b"".join(parts[index] for index in sorted(parts))
                if hashlib.md5(data).hexdigest() != md5:
                    self._reply(handler, {proto.MESSAGE_TYPE: kind, proto.MESSAGE_CODE: 1,
                                          proto.MESSAGE: "md5 mismatch"})
                    continue
                self.images[name] = data
                if self.drop_after_end:
                    self.drop_after_end = False
                    return
                self._answer(handler, kind, answer_field, [(2, md5)])

    def _ping(self, handler) -> bool:
        """Ping the client and wait for its pong: whether one came."""
        if self.expire_at_ping:
            self.expire_at_ping = False
            self.expire_tokens()
        self._reply(handler, {proto.PING_FIELD: proto.encode([(1, "ping")])})
        handler.connection.settimeout(self.ping_wait)
        try:
            _opcode, payload = websocket.read_frame(handler.rfile)
        except (OSError, websocket.WebSocketError):
            return False
        handler.connection.settimeout(None)
        message = proto.decode(payload)
        if message.get(proto.TOKEN, b"").decode() not in self.jwts:
            self._no_permission(handler)
            return False
        if message.get(proto.MESSAGE_TYPE) != proto.PONG:
            return False
        self.pongs.append(message)
        # A 1.8.0 Linkr says nothing here, but koid must cope if one does.
        self._reply(handler, {proto.MESSAGE_TYPE: proto.PONG, proto.MESSAGE: "success"})
        return True

    def _no_permission(self, handler) -> None:
        # A real Linkr leaves out the MessageType.
        self._reply(handler, {proto.MESSAGE_CODE: 403, proto.MESSAGE: "no permission"})

    def _chatter(self, handler) -> None:
        try:
            for _ in range(100):
                self._reply(handler, {proto.MESSAGE_TYPE: 7, proto.MESSAGE: "wifi"})
                # Not time.sleep(), which the tests replace.
                threading.Event().wait(0.05)
        except OSError:
            # The client gave up.
            pass

    def _answer(self, handler, kind: int, field: int, fields: list) -> None:
        self._reply(handler, {proto.MESSAGE_TYPE: kind, proto.MESSAGE: "success",
                              field: proto.encode(fields)})

    def _reply(self, handler, fields: dict) -> None:
        message = proto.encode(sorted(fields.items()))
        handler.wfile.write(websocket.encode_frame(websocket.OPCODE_BINARY, message))
        handler.wfile.flush()
