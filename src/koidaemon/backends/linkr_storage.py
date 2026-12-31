# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""The Radxa Linkr's disk images and video mode, through the API its web
interface uses.

None of this is documented by Radxa; it was read from the web interface a
Linkr running firmware 1.6.0 serves, and tried on one.  See docs/linkr.md.

The API needs a login with the Linkr's own user and password, not the
access token the public API takes.  Images are listed, mounted, unmounted
and deleted over HTTP, and uploaded in chunks as protobuf messages over
the Linkr's WebSocket.  The same login switches the Linkr's video mode
and hands out tokens for its media WebSocket (see
koidaemon.backends.linkr_video).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import tempfile
import threading
import time
import urllib.parse
from typing import BinaryIO, Callable

from koidaemon.errors import BackendError
from koidaemon.uploads import MEGABYTE, READ_CHUNK, DiskImage, LocalImage, UploadError
from koidaemon.websocket import WebSocket, WebSocketError

LOG = logging.getLogger(__name__)

# The Linkr hashes the password with this in front before it is sent.
PASSWORD_SALT = "RADXA_FIXED_SALT_v1"

# Images go up in chunks of this size, as the web interface sends them.
CHUNK_SIZE = 2 * 1024 * 1024

# What the Linkr adds to the name of an image whose upload stopped part way.
INCOMPLETE = ".incomplete"

# How long the Linkr may take to answer a chunk.  A Linkr running
# firmware 1.6.0 sometimes says nothing for more than 30 seconds part way
# through a big upload, at a different chunk each time, then carries on.
CHUNK_WAIT = 120.0

# How long the Linkr may take to check a whole image's MD5 once it has
# every chunk.
END_WAIT = 600.0

# How many times in a row to connect again when an upload's connection
# drops, without getting any further, and how long to wait before each.
RETRIES = 5
RETRY_WAIT = 5.0

# What the Linkr says when it cannot finish an upload.  A 1.8.0 Linkr does
# about one time in twelve, and can when asked again a second later.  How
# many times to ask, and how long to wait in between.
END_FAILED = "upload file end failed"
END_TRIES = 5
END_INTERVAL = 2.0

# What the Linkr says when it is doing something else with its USB device.
# A 1.8.0 Linkr refuses about one mount, unmount or delete in twelve so,
# for about a second.  And how long to keep asking.
BUSY = "another USB operation is in progress"
BUSY_WAIT = 30.0
BUSY_INTERVAL = 2.0
# A 1.8.0 Linkr takes at most five requests a second to its private API,
# and refuses more with HTTP 429, saying to try again in a second.  How
# many times to send a refused one again, and how long to wait first.
RATE_RETRIES = 3
RATE_WAIT = 1.0
# What it says when the target has locked the drive, as Linux does with
# any CD drive.  The Linkr has no way to force it.
LOCKED = "prevents medium removal"

# WsMessage's MessageType values, and the fields holding each request and
# its answer.
UPLOAD_START, UPLOAD_CHUNK, UPLOAD_END, UPLOAD_CANCEL = 8, 9, 10, 11
FIELDS = {
    UPLOAD_START: (20, 21),
    UPLOAD_CHUNK: (22, 23),
    UPLOAD_END: (24, 25),
    UPLOAD_CANCEL: (26, 27),
}
# WsMessage fields.
MESSAGE_TYPE, TOKEN, MESSAGE_CODE, MESSAGE = 1, 2, 3, 4
# The Linkr's Ping and the answer it wants, and the WsMessage field each
# is in.  Both hold a short text in field 1.
PING, PONG = 0, 888
PING_FIELD, PONG_FIELD = 5, 6
# FileUploadType: a virtual disk image (rather than a firmware update).
VIRTUAL_DISK = 0
# An answer's MessageCode when the token has expired.  It comes without a
# MessageType, so it does not say which message was refused.
CODE_EXPIRED = 403


def hash_password(password: str) -> str:
    """The password as the Linkr's login takes it."""
    return hashlib.sha256((PASSWORD_SALT + password).encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# Just enough protobuf: varints, strings and bytes.
# ----------------------------------------------------------------------

def _varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative varints are not needed here")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def encode(fields: list[tuple[int, int | str | bytes]]) -> bytes:
    """A protobuf message from (field number, value) pairs.  Zeros and
    empty values are left out, as protobuf does with defaults."""
    out = bytearray()
    for number, value in fields:
        if isinstance(value, bool):
            value = int(value)
        if isinstance(value, int):
            if value:
                out += _varint(number << 3) + _varint(value)
            continue
        if isinstance(value, str):
            value = value.encode("utf-8")
        if value:
            out += _varint(number << 3 | 2) + _varint(len(value)) + value
    return bytes(out)


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("the message ends inside a number")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, offset


def decode(data: bytes) -> dict[int, int | bytes]:
    """A protobuf message's fields by number: varints as ints, everything
    length-delimited as bytes.  Other wire types are skipped."""
    fields: dict[int, int | bytes] = {}
    offset = 0
    while offset < len(data):
        key, offset = _read_varint(data, offset)
        number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            fields[number], offset = _read_varint(data, offset)
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            if offset + length > len(data):
                raise ValueError("the message ends inside a field")
            fields[number] = data[offset:offset + length]
            offset += length
        elif wire_type == 5:
            offset += 4
        elif wire_type == 1:
            offset += 8
        else:
            raise ValueError("unknown wire type %d" % wire_type)
    return fields


# ----------------------------------------------------------------------

class LinkrStorage:
    """The Linkr's disk images, for one Linkr and one user."""

    def __init__(self, url: str, user: str, password: str, tls, timeout: float) -> None:
        self.url = url
        self.user = user
        self._password = password
        self._tls = tls
        self.timeout = timeout
        self._jwt: str | None = None
        # Held to log in: a Linkr forgets a user's last token when the user
        # logs in again, so two threads doing so at once would undo each
        # other's.
        self._login_lock = threading.Lock()
        # Connections with no request on them, kept open: a TLS handshake
        # with a Linkr takes over half a second.  Commands and viewers make
        # requests at the same time, and a mount takes seconds, so each
        # request has a connection to itself rather than wait for another.
        self._idle: list[http.client.HTTPConnection] = []
        self._idle_lock = threading.Lock()

    def close(self) -> None:
        """Close the connections kept open."""
        with self._idle_lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()

    # -- HTTP ------------------------------------------------------------

    def _new_connection(self) -> http.client.HTTPConnection:
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme == "https":
            return http.client.HTTPSConnection(parts.hostname, parts.port,
                                               timeout=self.timeout, context=self._tls)
        return http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout)

    def _send_request(self, method: str, path: str, data: bytes | None,
                      headers: dict) -> tuple[int, bytes]:
        """Send one request, on a connection kept from an earlier one if
        any is idle; its status and body."""
        target = urllib.parse.urlsplit(self.url).path + path
        while True:
            with self._idle_lock:
                kept = self._idle.pop() if self._idle else None
            connection = kept or self._new_connection()
            try:
                connection.request(method, target, data, headers)
                response = connection.getresponse()
                status, raw = response.status, response.read()
            except (http.client.HTTPException, OSError) as error:
                connection.close()
                # The Linkr closed the connection while it was idle and
                # answered nothing, so it did nothing either: try another.
                if kept is not None and isinstance(
                        error, (http.client.RemoteDisconnected, ConnectionResetError,
                                BrokenPipeError)):
                    continue
                raise BackendError("cannot reach %s: %s" % (self.url, error)) from error
            if connection.sock is not None:
                # Not one the Linkr said it would close.
                with self._idle_lock:
                    self._idle.append(connection)
            return status, raw

    def _request(self, method: str, path: str, body: dict | None = None,
                 jwt: str | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if jwt:
            headers["Authorization"] = "Bearer %s" % jwt
        for retry in range(RATE_RETRIES + 1):
            if retry:
                # Refused, so not done.
                LOG.debug("%s: too many requests; trying again", self.url)
                time.sleep(RATE_WAIT)
            status, raw = self._send_request(method, path, data, headers)
            if status != 429:
                break
        if status in (401, 403):
            raise _Refused()
        if status >= 400:
            raise BackendError("%s: HTTP %d for %s" % (self.url, status, path))
        try:
            answer = json.loads(raw)
        except ValueError as error:
            raise BackendError("%s sent something that is not JSON for %s"
                               % (self.url, path)) from error
        if not isinstance(answer, dict):
            raise BackendError("%s sent an odd answer for %s" % (self.url, path))
        if answer.get("code") == 403:
            raise _Refused()
        if answer.get("code") != 0:
            raise BackendError("%s: %s" % (self.url, answer.get("message") or answer.get("msg")
                                           or "%s failed" % path))
        return answer.get("data") or {}

    def login(self) -> str:
        try:
            data = self._request("POST", "/api/account/login",
                                 {"username": self.user, "passwd": hash_password(self._password)})
        except _Refused as error:
            raise BackendError("%s refused the login for %s" % (self.url, self.user)) from error
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise BackendError("%s accepted the login for %s but sent no token"
                               % (self.url, self.user))
        self._jwt = token
        return token

    def _jwt_or_login(self, refused: str | None = None) -> str:
        """The login token, from a new login if there is none, or if the
        Linkr refused this one and no other thread has logged in since."""
        with self._login_lock:
            if self._jwt is None or self._jwt == refused:
                self._jwt = None
                self.login()
            return self._jwt

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        """A request with the login token, logging in again once if the
        Linkr has forgotten it."""
        jwt = self._jwt_or_login()
        try:
            return self._request(method, path, body, jwt)
        except _Refused:
            jwt = self._jwt_or_login(refused=jwt)
        try:
            return self._request(method, path, body, jwt)
        except _Refused as error:
            raise BackendError("%s refused the login for %s" % (self.url, self.user)) from error

    def images(self) -> tuple[list[dict], str]:
        """The stored images and the name of the mounted one ("" if none)."""
        data = self._call("GET", "/api/storage/list")
        listed = data.get("list") if isinstance(data, dict) else None
        mounted = data.get("mounted") if isinstance(data, dict) else ""
        return [image for image in (listed or []) if isinstance(image, dict)], mounted or ""

    def _usb_status(self) -> dict:
        """What firmware 1.8.0 says about the Linkr's USB device; nothing
        on earlier firmware, which does not have the request."""
        try:
            data = self._call("GET", "/api/usb/status")
        except BackendError:
            return {}
        return data if isinstance(data, dict) else {}

    def drives(self) -> list[dict]:
        """The drives the target sees, as {"cdrom", "read_only", "file"}
        and more: from firmware 1.8.0 a CD drive for .iso files and a disk
        for .img files.  Empty if the Linkr cannot say: earlier firmware
        has one disk, for both."""
        observed = self._usb_status().get("observed")
        drives = observed.get("luns") if isinstance(observed, dict) else None
        return [drive for drive in (drives or []) if isinstance(drive, dict)]

    def mass_storage(self) -> bool | None:
        """Whether the Linkr's USB device has its mass storage function,
        without which it mounts no image; None if the Linkr cannot say.
        Firmware 1.8.0 lets it be turned off; earlier firmware has no such
        setting."""
        applied = self._usb_status().get("applied")
        functions = applied.get("functions") if isinstance(applied, dict) else None
        value = functions.get("mass_storage") if isinstance(functions, dict) else None
        return value if isinstance(value, bool) else None

    def free_space(self) -> int:
        return int(self._call("GET", "/api/storage/space").get("free", 0))

    def _call_when_idle(self, method: str, path: str, body: dict | None = None) -> None:
        """A request the Linkr refuses while it is busy with its USB
        device, sent again until it is not."""
        deadline = time.monotonic() + BUSY_WAIT
        while True:
            try:
                self._call(method, path, body)
                return
            except BackendError as error:
                if BUSY not in str(error) or time.monotonic() >= deadline:
                    raise
            time.sleep(BUSY_INTERVAL)

    def mount(self, name: str) -> None:
        self._call_when_idle("POST", "/api/storage/mount", {"filename": name})

    def unmount(self) -> None:
        try:
            self._call_when_idle("POST", "/api/storage/unmount")
        except BackendError as error:
            if LOCKED not in str(error):
                raise
            raise BackendError(
                "%s cannot take the image out, as the target has locked the drive: unmount "
                "it on the target and, if it is a CD, unlock the drive there (on Linux, "
                "\"eject -i off /dev/sr0\"), then try again" % self.url) from error

    def delete(self, name: str) -> None:
        # The web interface sends the MD5 the list gives, which is empty.
        self._call_when_idle("DELETE", "/api/storage/file", {"filename": name, "md5": ""})

    def device(self) -> dict:
        """The Linkr's model, serial number and firmware version, which
        take the same login as its images."""
        info = self._call("GET", "/api/device/info")
        version = self._call("GET", "/api/device/version")
        return {
            "model": info.get("model"),
            "serial": info.get("sn"),
            "firmware": version.get("version"),
        }

    # -- Video, which takes the same login --------------------------------

    def video_codec(self) -> int:
        """The Linkr's video mode: 0 WebRTC, 1 MJPEG, 2 H.264, 3 H.265."""
        codec = self._call("GET", "/api/video/codec").get("video_codec")
        if not isinstance(codec, int):
            raise BackendError("%s did not say what video mode it is in" % self.url)
        return codec

    def mouse_is_absolute(self) -> bool:
        """Whether the web interface's mouse mode is absolute.  If not, the
        Linkr ignores positions sent the way the web interface does."""
        return self._call("GET", "/api/mouse").get("coordinate_mode") == 0

    def set_video_codec(self, codec: int) -> None:
        """Change the video mode, which is the Linkr's, not one viewer's."""
        self._call("POST", "/api/video/codec", {"video_codec": codec})

    def media_token(self, offer: str) -> str:
        """A short-lived token for the media WebSocket, for this offer."""
        answer = self._call("POST", "/api/rtc/whep", {"offer": offer}).get("answer")
        if not isinstance(answer, str) or not answer:
            raise BackendError("%s sent no token for its video" % self.url)
        return answer

    # -- Upload ----------------------------------------------------------

    def upload(self, image: DiskImage, name: str) -> None:
        """Upload an image under name.

        The Linkr wants the image's MD5 before any of it, so a file koid
        can read is read twice; an image a client sends is kept in a
        temporary file while its MD5 is worked out.
        """
        if isinstance(image, LocalImage):
            md5 = _file_md5(image)
            contents = image.open()
        else:
            contents, md5 = _spool(image)
        progress = _Progress(image.size)
        LOG.info("uploading %s (%d bytes) to %s", name, image.size, self.url)
        try:
            self._send_all(contents, name, md5, progress, image.report)
        finally:
            contents.close()

    def _send_all(self, contents: BinaryIO, name: str, md5: str, progress: _Progress,
                  report: Callable[[int], None]) -> None:
        """Send an image, carrying on where the Linkr says it stopped after
        the connection drops or the login token expires.  Only so many
        failures in a row are put up with; getting further than ever
        before starts the count again."""
        drops = 0
        refused = False
        while True:
            furthest = progress.furthest
            jwt = self._jwt_or_login()
            try:
                self._send(contents, name, md5, progress, report, jwt)
                return
            except _Expired as error:
                if progress.furthest > furthest:
                    refused = False
                if refused:
                    raise BackendError("%s keeps refusing the login token during the upload"
                                       % self.url) from error
                refused = True
                self._jwt_or_login(refused=jwt)
            except WebSocketError as error:
                if progress.furthest > furthest:
                    drops = 0
                drops += 1
                # A Linkr that never took the upload, or that has gone
                # quiet for as long as koid waits, is given up on at once.
                if progress.first is None or isinstance(error, _NoAnswer) or drops > RETRIES:
                    raise BackendError("%s: the upload of %s broke off %s: %s; %s"
                                       % (self.url, name, progress.where(), error,
                                          self._space_left())) from error
                LOG.warning("%s: the upload of %s broke off %s: %s; reconnecting (%d of %d)",
                            self.url, name, progress.where(), error, drops, RETRIES)
                time.sleep(RETRY_WAIT)
                if progress.index >= progress.chunks and self._has(name, progress.size):
                    # It finished checking the image after the drop.
                    return

    def _has(self, name: str, size: int) -> bool:
        """Whether the Linkr lists a whole image of this name and size."""
        try:
            stored, _mounted = self.images()
        except BackendError:
            # It may not be back yet; connecting again finds out.
            return False
        return any(entry.get("name") == name and entry.get("size") == size
                   for entry in stored)

    def _send(self, contents: BinaryIO, name: str, md5: str, progress: _Progress,
              report: Callable[[int], None], jwt: str) -> None:
        """Send as much of an image as one connection takes."""
        chunks = progress.chunks
        with _Upload(self.url, jwt, self._tls, self.timeout) as upload:
            start = upload.ask(UPLOAD_START, [(1, VIRTUAL_DISK), (2, name), (3, md5),
                                              (4, progress.size), (5, chunks)])
            index = int(start.get(3, 0))
            progress.begin(index)
            report(index * CHUNK_SIZE)
            if index:
                LOG.info("the Linkr already has %d of the %d chunks of %s; carrying on",
                         index, chunks, name)
            while index < chunks:
                contents.seek(index * CHUNK_SIZE)
                data = contents.read(CHUNK_SIZE)
                if not data:
                    raise BackendError("%s ended before chunk %d" % (name, index))
                answer = upload.ask(UPLOAD_CHUNK, [(1, VIRTUAL_DISK), (2, name), (3, md5),
                                                   (4, index), (5, data)],
                                    timeout=max(self.timeout, CHUNK_WAIT))
                following = int(answer.get(2, 0))
                if following <= index:
                    raise BackendError("the Linkr asked for chunk %d again" % following)
                index = following
                progress.advance(index)
                report(index * CHUNK_SIZE)
            self._finish(upload, name, md5)

    def _finish(self, upload: _Upload, name: str, md5: str) -> None:
        """Have the Linkr check an image it has every chunk of, and list
        it under its own name."""
        for tries_left in reversed(range(END_TRIES)):
            try:
                upload.ask(UPLOAD_END, [(1, VIRTUAL_DISK), (2, name), (3, md5)],
                           timeout=max(self.timeout, END_WAIT))
                return
            except BackendError as error:
                if END_FAILED not in str(error) or not tries_left:
                    raise
            LOG.info("%s: could not finish the upload of %s; asking again", self.url, name)
            time.sleep(END_INTERVAL)

    def _space_left(self) -> str:
        """How much space the Linkr says it has, for an error message."""
        try:
            return "the Linkr has %s free" % _megabytes(self.free_space())
        except BackendError as error:
            return "and the Linkr did not say how much space it has: %s" % error


class _Progress:
    """How far an upload got, for when it breaks off."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.chunks = max(1, -(-size // CHUNK_SIZE))
        # The chunk the Linkr asked to start from, and the next to send.
        self.first: int | None = None
        self.index = 0
        # The most chunks the Linkr has had, over every connection.
        self.furthest = 0
        self._started = 0.0

    def begin(self, index: int) -> None:
        """The Linkr said where to start, on a new connection."""
        self.first = index
        self._started = time.monotonic()
        self.advance(index)

    def advance(self, index: int) -> None:
        self.index = index
        self.furthest = max(self.furthest, index)

    def where(self) -> str:
        if self.first is None:
            return "before the Linkr said where to start"
        if self.index >= self.chunks:
            return ("with all %d chunks sent, while the Linkr checked the image"
                    % self.chunks)
        text = "at chunk %d of %d (%s of %s)" % (
            self.index, self.chunks, _megabytes(self.index * CHUNK_SIZE),
            _megabytes(self.size))
        if self.first:
            text += ", having carried on from chunk %d" % self.first
        elapsed = time.monotonic() - self._started
        sent = (self.index - self.first) * CHUNK_SIZE
        if sent and elapsed > 0:
            text += ", after %s in %d s (%.1f MB/s)" % (
                _megabytes(sent), elapsed, sent / elapsed / MEGABYTE)
        return text


def _megabytes(count: int) -> str:
    return "%d MB" % (count // MEGABYTE)


class _Refused(Exception):
    """The Linkr refused the login token."""


class _Expired(Exception):
    """The Linkr said the login token had expired, part way through."""


class _NoAnswer(WebSocketError):
    """The Linkr did not answer in time, though the connection held."""


class _Upload:
    """Requests and answers over the Linkr's WebSocket, open inside a with
    block."""

    def __init__(self, url: str, jwt: str, tls, timeout: float) -> None:
        self.url = url
        self.jwt = jwt
        self.timeout = timeout
        self.socket = WebSocket(url.replace("http", "ws", 1) + "/ws", tls=tls, timeout=timeout,
                                on_message=self._answer_ping, keep_messages=True)

    def __enter__(self) -> "_Upload":
        try:
            self.socket.open()
        except OSError as error:
            # Cut off during the handshake.
            raise WebSocketError("cannot connect: %s" % error) from error
        return self

    def __exit__(self, *exc_info) -> None:
        self.socket.close()

    def _answer_ping(self, message: str | bytes) -> None:
        """Answer the Linkr's Ping, which it sends once a minute, closing
        the connection at the next one if there was no answer.  Called from
        the WebSocket's reader thread, so whatever the upload is waiting
        for."""
        if isinstance(message, str):
            return
        try:
            fields = decode(message)
            ping = fields.get(PING_FIELD)
            if fields.get(MESSAGE_TYPE, 0) != PING or not isinstance(ping, bytes):
                return
            text = decode(ping).get(1, b"")
        except ValueError:
            # ask() reports a message koid cannot read.
            return
        try:
            self.socket.send_binary(encode([(MESSAGE_TYPE, PONG), (TOKEN, self.jwt),
                                            (PONG_FIELD, encode([(1, text)]))]))
        except WebSocketError:
            # The connection has gone, which ask() finds out too.
            LOG.debug("%s: could not answer a ping", self.url)

    def ask(self, kind: int, fields: list, timeout: float | None = None) -> dict:
        """Send one request and return the fields of the Linkr's answer,
        which has to come within timeout seconds, whatever else the Linkr
        says in the meantime."""
        timeout = timeout or self.timeout
        request_field, answer_field = FIELDS[kind]
        message = encode([(MESSAGE_TYPE, kind), (TOKEN, self.jwt)])
        message += encode([(request_field, encode(fields))])
        self.socket.send_binary(message)
        deadline = time.monotonic() + timeout
        while True:
            try:
                message = self.socket.receive(timeout=max(deadline - time.monotonic(), 0))
            except WebSocketError:
                if time.monotonic() < deadline:
                    raise
                raise _NoAnswer("the server sent no answer for %g seconds"
                                % timeout) from None
            if isinstance(message, str):
                # The Linkr's answers are binary; text is something else.
                continue
            try:
                answer = decode(message)
            except ValueError as error:
                raise BackendError("%s sent a message koid cannot read" % self.url) from error
            code = answer.get(MESSAGE_CODE, 0)
            if code == CODE_EXPIRED:
                raise _Expired()
            if answer.get(MESSAGE_TYPE, 0) != kind:
                # Something else the Linkr says, such as Wi-Fi news, a ping
                # or its answer to a pong.
                continue
            text = answer.get(MESSAGE, b"")
            text = text.decode("utf-8", "replace") if isinstance(text, bytes) else ""
            if code:
                if text == "no_space":
                    raise BackendError("the Linkr has no space left for the image")
                raise BackendError("the Linkr refused the upload: %s" % (text or "code %d" % code))
            reply = answer.get(answer_field, b"")
            return decode(reply) if isinstance(reply, bytes) else {}


def _file_md5(image: LocalImage) -> str:
    digest = hashlib.md5()
    with image.open() as contents:
        while True:
            data = contents.read(READ_CHUNK)
            if not data:
                break
            digest.update(data)
    return digest.hexdigest()


def _spool(image: DiskImage) -> tuple[BinaryIO, str]:
    """Copy an image a client sends into a temporary file: (file, MD5)."""
    # Opening may raise SendImage, for a client that sends the contents in
    # a request of its own; nothing is made until then.
    contents = image.open()
    spooled = tempfile.TemporaryFile(prefix="koid-linkr-")
    digest = hashlib.md5()
    try:
        while True:
            data = contents.read(READ_CHUNK)
            if not data:
                break
            digest.update(data)
            spooled.write(data)
    except (UploadError, OSError):
        spooled.close()
        raise
    finally:
        close = getattr(contents, "close", None)
        if close is not None:
            close()
    if spooled.tell() != image.size:
        spooled.close()
        raise UploadError("%s is %d bytes, not %d" % (image.name, spooled.tell(), image.size))
    spooled.seek(0)
    return spooled, digest.hexdigest()

