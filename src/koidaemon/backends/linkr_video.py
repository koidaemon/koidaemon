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

The video mode is the Linkr's own, shared by everyone watching it, and
the public API's snapshot fails outside the WebRTC mode, so the mode is
put back when the last viewer leaves, and snapshots come from the
viewers' frames while anyone watches.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.parse

from koidaemon.backends.linkr_storage import LinkrStorage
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
# video is stopping.
READ_POLL = 1.0


class LinkrMedia:
    """A Linkr's media WebSocket in its MJPEG video mode: opening it
    changes the mode, closing it puts the mode back."""

    def __init__(self, storage: LinkrStorage, url: str, tls, timeout: float) -> None:
        self.storage = storage
        self.media_url = url.replace("http", "ws", 1) + "/ws/media"
        self.tls = tls
        self.timeout = timeout
        # The video mode to put back on closing, if opening changed it.
        self._prior_codec: int | None = None
        self._socket: WebSocket | None = None

    def _open_media(self) -> bytes:
        """Switch to MJPEG, open the WebSocket and return its first picture."""
        self._use_mjpeg()
        token = self.storage.media_token(OFFER)
        self._socket = WebSocket(
            "%s?authorization=%s" % (self.media_url, urllib.parse.quote(token, safe="")),
            headers={"Sec-WebSocket-Protocol": SUBPROTOCOL}, tls=self.tls,
            timeout=self.timeout, keep_messages=True)
        try:
            self._socket.open()
        except WebSocketError as error:
            self._socket = None
            raise BackendError("cannot open the Linkr's video: %s" % error) from error
        return self._first_frame()

    def _use_mjpeg(self) -> None:
        codec = self.storage.video_codec()
        if codec == MJPEG:
            return
        LOG.info("switching the Linkr's video mode from %d to MJPEG for its viewers", codec)
        self._prior_codec = codec
        self.storage.set_video_codec(MJPEG)
        time.sleep(MODE_SETTLE)

    def _first_frame(self) -> bytes:
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                message = self._socket.receive(timeout=remaining)
            except WebSocketTimeout:
                break
            except WebSocketError as error:
                raise BackendError("the Linkr's video stopped: %s" % error) from error
            if jpeg_size(message) is not None:
                return message
        raise BackendError("the Linkr sent no picture within %g seconds (is the target "
                           "sending video?)" % self.timeout)

    def _close_socket(self) -> None:
        socket, self._socket = self._socket, None
        if socket is not None:
            socket.close()

    def _restore_mode(self) -> None:
        prior, self._prior_codec = self._prior_codec, None
        if prior is not None:
            LOG.info("putting the Linkr's video mode back to %d", prior)
            self.storage.set_video_codec(prior)


class LinkrView(LinkrMedia, FrameSource):
    """The Linkr's frames for everyone watching it."""

    def __init__(self, storage: LinkrStorage, url: str, tls, timeout: float,
                 name: str) -> None:
        LinkrMedia.__init__(self, storage, url, tls, timeout)
        FrameSource.__init__(self, name)
        self._reader: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        try:
            self.publish(self._open_media())
        except BaseException:
            self._stop()
            raise
        self._reader = threading.Thread(target=self._read, daemon=True,
                                        name="linkr-view-%s" % self._name)
        self._reader.start()

    def _read(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    message = self._socket.receive(timeout=READ_POLL)
                except WebSocketTimeout:
                    continue
                except WebSocketError as error:
                    if not self._stopping.is_set():
                        LOG.warning("%s: the Linkr's video stopped: %s", self._name, error)
                    return
                if jpeg_size(message) is not None:
                    self.publish(message)
        finally:
            self.finish()

    def _stop(self) -> None:
        self._stopping.set()
        self.finish()
        self._close_socket()
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=10)
        self._restore_mode()
