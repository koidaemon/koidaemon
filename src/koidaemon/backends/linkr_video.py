# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""A Linkr's video, for video.view, through the API its web interface
uses.

None of this is documented by Radxa; it was read from the web interface
and from radxa-linkr/harness-linkr, and tried on a Linkr running firmware
1.6.0.  See docs/linkr.md.

In its MJPEG video mode a Linkr sends every frame as one JPEG in a binary
message on its media WebSocket, so LinkrView hands them to the viewers
as they are, with nothing to decode or encode.

The video mode is the Linkr's own, shared by everyone watching it.  It
is left in MJPEG once a viewer has switched it: on firmware 1.6.0 and
1.7.0, switching a Linkr back to WebRTC after it has sent MJPEG can hang
its web server until it is power cycled (see docs/linkr.md).  The public
API's snapshot fails outside the WebRTC mode, so snapshots then come
from the video.

A Linkr's media WebSocket sometimes stops sending: it sends one picture,
or a few, and then nothing more while the connection stays open.  Its own
web interface just tells the user to reload the page when this happens.
LinkrView opens another WebSocket instead, which usually gets the frames
going again within a few tries.

The web interface also sends its keys and mouse on the media WebSocket, so
LinkrView takes them too, with send().
"""

from __future__ import annotations

import logging
import struct
import threading
import time
import urllib.parse

from koidaemon.backends.linkr_storage import LinkrStorage, encode
from koidaemon.errors import BackendError
from koidaemon.images import jpeg_size
from koidaemon.mjpeg import FrameSource
from koidaemon.websocket import WebSocket, WebSocketError, WebSocketTimeout

LOG = logging.getLogger(__name__)

# The Linkr's video mode that sends JPEGs over its media WebSocket, and
# what to offer for them.
MJPEG = 1
OFFER = "ws_mjpeg"
# The media WebSocket's subprotocol.
SUBPROTOCOL = "ws-media"
# How long the Linkr takes to settle after its video mode changes.
MODE_SETTLE = 0.8
# How often the reader looks up from waiting for a frame, to see if the
# video is stopping, or has stalled.
READ_POLL = 0.25
# A Linkr sends 25 to 60 frames a second, even of a still screen, so once
# they flow, a pause this long (in seconds) means they have stalled.
STALL = 2.0
# A new WebSocket can wait this long for its frames to start flowing.  The
# Linkr may send the last picture it has straight away, but then the new
# frames took up to 6 seconds to come.  When tried, one opened while the
# target sent no video got none once the target did, and neither did others
# opened beside it.
START = 7.0
# How long viewers wait for a frame, which allows for a few new
# WebSockets.
FRAME_TIMEOUT = 30.0
# What an input message on the media WebSocket is, in its first byte.
INPUT_KEY = 1
INPUT_MOUSE = 2
# The kind of mouse message that has the pointer's position and buttons.
MOUSE_MOVE = 1


def key_message(code: str, down: bool) -> bytes:
    """A key going down or up, as the web interface sends it: a byte for
    the kind of message, then protobuf with the state (field 1) and the
    browser's KeyboardEvent.code (field 3)."""
    # The web interface sends the state even when it is 0, which encode()
    # leaves out.
    return bytes((INPUT_KEY, 1 << 3, down)) + encode([(3, code)])


def mouse_message(buttons: int, x: float, y: float) -> bytes:
    """The buttons held and where the pointer is, as fractions of the
    screen: doubles in fields 3 and 4."""
    return bytes((INPUT_MOUSE,)) + encode([(1, MOUSE_MOVE), (2, buttons)]) \
        + struct.pack("<BdBd", 3 << 3 | 1, x, 4 << 3 | 1, y)


class LinkrMedia:
    """A Linkr's media WebSocket in its MJPEG video mode, which opening it
    switches to, and leaves."""

    def __init__(self, storage: LinkrStorage, url: str, tls, timeout: float) -> None:
        self.storage = storage
        self.media_url = url.replace("http", "ws", 1) + "/ws/media"
        self.tls = tls
        self.timeout = timeout
        # Whether the Linkr is in MJPEG, as opening leaves it.
        self.in_mjpeg = False
        self._socket: WebSocket | None = None

    def _open_media(self) -> bytes:
        """Switch to MJPEG, open the WebSocket and return its first picture.
        If none comes, open another, for as long as timeout allows: the
        target's screen may wake up meanwhile."""
        self._use_mjpeg()
        started = time.monotonic()
        while True:
            self._socket = self._connect()
            frame = self._first_frame(started)
            if frame is not None:
                return frame
            self._close_socket()
            if time.monotonic() - started >= self.timeout:
                raise BackendError("the Linkr sent no picture within %g seconds (is the "
                                   "target sending video?)" % self.timeout)

    def _connect(self) -> WebSocket:
        """A new media WebSocket, open."""
        token = self.storage.media_token(OFFER)
        socket = WebSocket(
            "%s?authorization=%s" % (self.media_url, urllib.parse.quote(token, safe="")),
            headers={"Sec-WebSocket-Protocol": SUBPROTOCOL}, tls=self.tls,
            timeout=self.timeout, keep_messages=True)
        try:
            socket.open()
        except WebSocketError as error:
            raise BackendError("cannot open the Linkr's video: %s" % error) from error
        return socket

    def _use_mjpeg(self) -> None:
        codec = self.storage.video_codec()
        if codec == MJPEG:
            self.in_mjpeg = True
            return
        LOG.info("switching the Linkr's video mode from %d to MJPEG, where it will stay",
                 codec)
        self.storage.set_video_codec(MJPEG)
        self.in_mjpeg = True
        time.sleep(MODE_SETTLE)

    def _first_frame(self, started: float) -> bytes | None:
        """The first picture on the WebSocket, or None if it is time to
        open another.  started is when the first one was opened."""
        deadline = min(time.monotonic() + START, started + self.timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                message = self._socket.receive(timeout=remaining)
            except WebSocketTimeout:
                return None
            except WebSocketError as error:
                # With no HDMI signal, a Linkr sends nothing, and may close
                # the WebSocket after 20 seconds or more.
                raise BackendError("the Linkr sent no picture, and closed its video after "
                                   "%.0f seconds (is the target sending video?)"
                                   % (time.monotonic() - started)) from error
            if jpeg_size(message) is not None:
                return message

    def _close_socket(self) -> None:
        socket, self._socket = self._socket, None
        if socket is not None:
            socket.close()


class LinkrView(LinkrMedia, FrameSource):
    """The Linkr's frames for everyone watching it."""

    frame_timeout = FRAME_TIMEOUT

    def __init__(self, storage: LinkrStorage, url: str, tls, timeout: float,
                 name: str) -> None:
        LinkrMedia.__init__(self, storage, url, tls, timeout)
        FrameSource.__init__(self, name)
        self._reader: threading.Thread | None = None
        self._stopping = threading.Event()
        # Held while the reader swaps the WebSocket, so that stopping
        # closes whichever one is open.
        self._socket_lock = threading.Lock()

    def start(self) -> None:
        try:
            self.publish(self._open_media())
        except BaseException:
            self._stop()
            raise
        self._reader = threading.Thread(target=self._read, daemon=True,
                                        name="linkr-view-%s" % self._name)
        self._reader.start()

    def send(self, message: bytes) -> bool:
        """Send an input message, or return False if it has to go another
        way, as while the WebSocket is swapped for a new one.  A Linkr
        takes input on a WebSocket whose video has stalled too."""
        if not self._socket_lock.acquire(blocking=False):
            return False
        try:
            if self._stopping.is_set() or self._socket is None:
                return False
            self._socket.send_binary(message)
            return True
        except WebSocketError:
            return False
        finally:
            self._socket_lock.release()

    def _read(self) -> None:
        # The WebSocket start() opened has sent one frame.
        socket = self._socket
        opened = last = time.monotonic()
        frames = 1
        try:
            while not self._stopping.is_set():
                message = None
                if socket is not None:
                    try:
                        message = socket.receive(timeout=READ_POLL)
                    except WebSocketTimeout:
                        pass
                    except WebSocketError as error:
                        if not self._stopping.is_set():
                            LOG.warning("%s: the Linkr's video stopped: %s", self._name, error)
                        return
                now = time.monotonic()
                if message is not None and jpeg_size(message) is not None:
                    self.publish(message)
                    frames += 1
                    last = now
                    continue
                # The first frame may be an old picture: the frames flow
                # once a second one has come.
                if socket is not None and (now - last < STALL if frames >= 2
                                           else now - opened < START):
                    continue
                if socket is not None:
                    LOG.info("%s: the Linkr's video stalled after %d frames; "
                             "opening it again", self._name, frames)
                elif self._stopping.wait(STALL):
                    return
                socket = self._reconnect()
                opened = last = time.monotonic()
                frames = 0
        finally:
            self.finish()

    def _reconnect(self) -> WebSocket | None:
        """Swap the media WebSocket for a new one, and return it, or None
        if the Linkr cannot be reached for now."""
        with self._socket_lock:
            self._close_socket()
        try:
            socket = self._connect()
        except BackendError as error:
            LOG.warning("%s: %s", self._name, error)
            return None
        with self._socket_lock:
            if self._stopping.is_set():
                socket.close()
                return None
            self._socket = socket
        return socket

    def _stop(self) -> None:
        self._stopping.set()
        self.finish()
        with self._socket_lock:
            self._close_socket()
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=10)
