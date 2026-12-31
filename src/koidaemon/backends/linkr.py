# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Backend for the Radxa Linkr.

The keyboard, mouse and screen go through the Linkr's public API
(https://docs.radxa.com/en/linkr/linkr/develop-guide): two requests,
authenticated with an access token in an "Authorization: token ..."
header, GET /api/public/snapshot for a JPEG of the screen and POST
/api/public/control with a list of keyboard, mouse and text events.

The public API has nothing for the Linkr's virtual media, so disk images
go through the API its web interface uses (koidaemon.backends.
linkr_storage), which needs the Linkr's own user and password.  Without
password_file there is no USB storage.  Watching the video goes through
that API too (koidaemon.backends.linkr_video), so it needs password_file
as well.  While someone watches, keys and the absolute mouse go along with
the video, as the public API takes too few requests a second to keep up.

From firmware 1.8.0 a Linkr presents .iso files as a CD and .img files as
a USB stick, so koid stores an image under a name that gives the drive
asked for.  Earlier firmware presents everything as a stick.

koid keeps an image on the Linkr once it is taken out, to insert it again
without uploading it, but a target can write to any stick a Linkr
presents, whatever was asked.  So koid deletes its copy of an image that
was presented as a stick and uploads it afresh next time; keep_images
keeps those too, at the risk of presenting what a target wrote.

Configuration:

    [targets.linkr-a]
    backend = "linkr"
    url = "https://linkr.lab"
    token_file = "/run/secrets/linkr"   # an access token, radxa_linkr_...
    user = "admin"                      # optional; for USB storage
    password_file = "/run/secrets/linkr-password"   # optional; ditto
    keep_images = false                 # optional; reuse sticks too
    ca_file = "linkr.pem"               # optional; trust this certificate
    verify_tls = true                   # optional; false skips the check
    timeout = 30                        # optional; seconds per request
    mouse = "absolute"                  # optional; or "relative"
    mouse_step = 16                     # optional; pixels per relative event, 1 to 127
"""

from __future__ import annotations

import collections
import http.client
import json
import logging
import threading
import time
import urllib.parse

from koidaemon import commands, keys, tls
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.backends.linkr_storage import INCOMPLETE, LinkrStorage
from koidaemon.backends.linkr_video import LinkrView, key_message, mouse_message
from koidaemon.errors import BackendError, ConfigError, InvalidRequest, Unsupported
from koidaemon.images import jpeg_size
from koidaemon.uploads import IMAGE_PREFIX, DiskImage, image_name

LOG = logging.getLogger(__name__)

# The Linkr types text given as these characters only.
TEXT_CHARACTERS = frozenset("\t\n" + "".join(chr(code) for code in range(32, 127)))
# Radxa advise a pause of about a second after every 30 or so characters
# typed, which the Linkr needs to keep up.
TEXT_CHUNK = 30
TEXT_PAUSE_MS = 1000

# Wheel steps go from -this to this.
MAX_WHEEL_STEP = 20
# A target sees each wheel step as this many notches of a wheel, whatever
# the Linkr's own wheel settings say.
NOTCHES_PER_WHEEL_STEP = 5
# The Linkr's mouse has back and forward buttons too: a target sees bits
# 0x08 and 0x10 as BTN_SIDE and BTN_EXTRA.
MOUSE_BUTTONS = {"left": 0x01, "right": 0x02, "middle": 0x04, "back": 0x08, "forward": 0x10}
MOUSE_MODES = ("absolute", "relative")
# A relative event moves the pointer by at most this on each axis: the
# Linkr cuts a longer move short.
MAX_MOUSE_STEP = 127
# How far each relative event moves by default.  Small steps keep a
# target's pointer acceleration from scaling them much.
MOUSE_STEP = 16
# The Linkr loses key and mouse events sent closer together than about
# 10 ms, so in a request of several each is followed by a delay of this,
# in milliseconds.
EVENT_DELAY_MS = 20
# A Linkr (firmware 1.6.0) takes at most this many requests to its public
# API in this many seconds, and answers more with HTTP 429, "Too many
# requests".
RATE_REQUESTS = 5
RATE_WINDOW = 1.0
# How long a mouse command waits for a picture, to learn the screen's size,
# and how long it leaves between tries.  Once a target's screen has woken
# up, its picture took up to 15 seconds to come.
SCREEN_WAIT = 20.0
SCREEN_RETRY = 1.0
# An absolute move this many seconds or less after the last one is part of
# a movement, so the pointer glides there in this many steps instead of
# jumping.  The steps go in one request and take as long as the rate leaves
# between requests.
GLIDE_WITHIN = 0.5
GLIDE_STEPS = round(RATE_WINDOW / RATE_REQUESTS * 1000 / EVENT_DELAY_MS)
# How many times a request refused for coming too fast is sent again.
RATE_RETRIES = 3

# The most events, delays included, a Linkr (firmware 1.6.0) takes in one
# request; it answers more with "control failed".
MAX_EVENTS = 128

# The media and system keys a Linkr can press.  It has no consumer or
# system control device, but these are on the keyboard's own page, and it
# takes them by the same names as koid; it accepts other codes, such as
# MediaPlayPause, and sends nothing.
MEDIA_KEYS = ("AudioVolumeUp", "AudioVolumeDown", "AudioVolumeMute", "Power")

# Pause between the clicks of a double click.
CLICK_INTERVAL = 0.05


def to_fraction(position: int, size: int) -> float:
    """A pixel position on a screen of this size as the Linkr takes it,
    0 at the top or left edge to 1 at the bottom or right.

    Positions off the screen are pulled back onto its edge.
    """
    if size <= 1:
        return 0.0
    position = min(max(position, 0), size - 1)
    return round(position / (size - 1), 6)


def text_events(text: str) -> list[list]:
    """Events that type text, in chunks with pauses between them."""
    events: list[list] = []
    for start in range(0, len(text), TEXT_CHUNK):
        if events:
            events.append(["delay", TEXT_PAUSE_MS])
        events.append(["text", text[start:start + TEXT_CHUNK]])
    return events


class LinkrBackend(Backend):
    name = "linkr"
    capabilities = frozenset((commands.SNAPSHOT, commands.KEYBOARD, commands.KEYBOARD_MEDIA,
                              commands.MOUSE))
    mouse_buttons = tuple(MOUSE_BUTTONS)

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.url = settings.get_str("url").rstrip("/")
        if not self.url.startswith(("https://", "http://")):
            raise ConfigError("target %r: url must start with https:// or http://" % target)
        self.token = settings.get_password("token_file")
        self.timeout = settings.get_float("timeout", 30.0)
        user = settings.get_str("user", "admin")
        password = settings.get_password("password_file", None)
        self.keep_images = settings.get_bool("keep_images", False)
        ca_file = settings.get_path("ca_file", None)
        verify_tls = settings.get_bool("verify_tls", True)
        self.mouse_mode = settings.get_str("mouse", "absolute")
        self.mouse_step = settings.get_int("mouse_step", MOUSE_STEP)
        settings.finish()
        if self.mouse_mode not in MOUSE_MODES:
            raise ConfigError("target %r: mouse must be %s"
                              % (target, " or ".join(MOUSE_MODES)))
        if not 1 <= self.mouse_step <= MAX_MOUSE_STEP:
            raise ConfigError("target %r: mouse_step must be from 1 to %d"
                              % (target, MAX_MOUSE_STEP))
        if self.url.startswith("http://"):
            secrets = ("access token and password hash go" if password is not None
                       else "access token goes")
            LOG.warning("%s: %s is plain http, so the Linkr's %s in clear",
                        target, self.url, secrets)
        self._tls = tls.client_context(ca_file, verify_tls)
        # One connection to the public API, kept open: a TLS handshake with
        # a Linkr takes about 0.7 seconds (its key is 4096-bit RSA), which
        # between a key's press and release is long enough for the target
        # to repeat the key.
        self._http: http.client.HTTPConnection | None = None
        self._http_lock = threading.Lock()
        # When the latest requests went, to keep under RATE_REQUESTS.
        self._sent: collections.deque[float] = collections.deque()
        # Disk images need the Linkr's own login, so only with a password.
        self.storage: LinkrStorage | None = None
        if password is not None:
            self.storage = LinkrStorage(self.url, user, password, self._tls, self.timeout)
            # Both the storage and the video use the Linkr's own login.
            # Whether it can present a CD depends on its firmware, which
            # takes a login to find out, so storage_insert() checks.
            self.capabilities = self.capabilities | {commands.STORAGE_STICK,
                                                     commands.STORAGE_CDROM,
                                                     commands.VIDEO_VIEW}
        # The viewers' video, while anyone watches.  Viewers come and go
        # alongside commands, and the video mode they need breaks the
        # public snapshot, so the lock keeps the two apart.
        self._view: LinkrView | None = None
        self._view_lock = threading.Lock()
        # Set by close(), after which no viewer may start the video again.
        self._closed = False
        # Whether a viewer has left the Linkr in MJPEG, where the public
        # snapshot fails.
        self._mjpeg = False
        # When the video last failed to start, and why.
        self._view_failure: tuple[float, str] | None = None
        # The Linkr's model, serial number and firmware, read once with the
        # login the images take, so that status needs no login.
        self._device: dict | None = None
        # The image koid mounted, while it is mounted.
        self._inserted: str | None = None
        # The last screen size seen in a snapshot, to place the pointer.
        self._screen: tuple[int, int] | None = None
        # Every mouse event says the buttons held and, when absolute,
        # where the pointer is, as fractions of the screen.
        self._buttons = 0
        self._position = (0.0, 0.0)
        # When the last absolute move ended.
        self._moved: float | None = None
        # Where a relative mouse last left the pointer, in pixels.
        self._pixels = (0, 0)
        # Keys held down with keyboard.down, as browser key codes.
        self._held_keys: list[str] = []
        # Whether the mouse can go with the viewers' video.
        self._view_mouse = False
        # When the next event may go to the viewers' video.
        self._next_event = 0.0

    @property
    def resource(self) -> str:
        return "linkr:%s" % self.url

    def describe(self) -> dict:
        description = super().describe()
        description["url"] = self.url
        return description

    @property
    def holding(self) -> bool:
        return bool(self._held_keys or self._buttons or self._inserted)

    def release(self) -> None:
        if self._held_keys:
            self._play([["keyboard", code, False] for code in reversed(self._held_keys)])
            self._held_keys.clear()
        if self._buttons:
            self._buttons = 0
            self._play([self._mouse_event()])
        if self._inserted:
            self.storage_eject()

    def close(self) -> None:
        # Waits for a viewer whose video is starting, which would otherwise
        # be left running.
        with self._view_lock:
            self._closed = True
            if self._view is not None:
                # Leaves the Linkr in MJPEG, as ever.
                self._view.shutdown()
                self._view = None
        with self._http_lock:
            self._drop_connection()
        if self.storage is not None:
            self.storage.close()

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _connection(self) -> http.client.HTTPConnection:
        if self._http is None:
            parts = urllib.parse.urlsplit(self.url)
            if parts.scheme == "https":
                self._http = http.client.HTTPSConnection(
                    parts.hostname, parts.port, timeout=self.timeout, context=self._tls)
            else:
                self._http = http.client.HTTPConnection(parts.hostname, parts.port,
                                                        timeout=self.timeout)
        return self._http

    def _drop_connection(self) -> None:
        connection, self._http = self._http, None
        if connection is not None:
            connection.close()

    def _keep_to_rate(self) -> None:
        """Wait until another request is within the Linkr's rate.  The
        caller holds _http_lock."""
        now = time.monotonic()
        while self._sent and now - self._sent[0] >= RATE_WINDOW:
            self._sent.popleft()
        if len(self._sent) >= RATE_REQUESTS:
            time.sleep(RATE_WINDOW - (now - self._sent.popleft()))
        self._sent.append(time.monotonic())

    def _call(self, method: str, path: str, body: bytes | None = None,
              headers: dict | None = None) -> bytes:
        with self._http_lock:
            for retry in range(RATE_RETRIES + 1):
                if retry:
                    # Refused, so not done: the Linkr says to wait a second.
                    LOG.debug("%s: too many requests; trying again", self.target)
                    time.sleep(RATE_WINDOW)
                self._keep_to_rate()
                status, answer = self._request(method, path, body, headers)
                if status != 429:
                    break
        if status in (401, 403):
            raise BackendError("%s refused the access token" % self.url)
        if status >= 400:
            detail = None
            try:
                detail = json.loads(answer).get("message")
            except (ValueError, AttributeError):
                pass
            raise BackendError("%s: %s" % (self.url, detail or "HTTP %d" % status))
        return answer

    def _request(self, method: str, path: str, body: bytes | None,
                 headers: dict | None) -> tuple[int, bytes]:
        """Send one request on the kept connection; its status and body.
        The caller holds _http_lock."""
        target = "%s/api/public/%s" % (urllib.parse.urlsplit(self.url).path, path)
        headers = dict(headers or {}, Authorization="token %s" % self.token)
        while True:
            reused = self._http is not None
            connection = self._connection()
            try:
                connection.request(method, target, body, headers)
                response = connection.getresponse()
                return response.status, response.read()
            except (http.client.RemoteDisconnected, ConnectionResetError,
                    BrokenPipeError) as error:
                # The Linkr closed the connection while it was idle and
                # answered nothing, so it did nothing either: try once on
                # a new one.  Closing it reaches koid as one of these,
                # depending on how far the request had gone.
                self._drop_connection()
                if reused:
                    continue
                raise BackendError("cannot reach %s: %s" % (self.url, error)) from error
            except (http.client.HTTPException, OSError) as error:
                self._drop_connection()
                raise BackendError("cannot reach %s: %s" % (self.url, error)) from error

    def _control(self, events: list[list]) -> None:
        body = json.dumps({"events": events}).encode("utf-8")
        answer = self._call("POST", "control", body, {"Content-Type": "application/json"})
        try:
            result = json.loads(answer)
        except ValueError as error:
            raise BackendError("%s sent something that is not JSON" % self.url) from error
        if not isinstance(result, dict) or result.get("code") != 0:
            message = result.get("message") if isinstance(result, dict) else None
            raise BackendError("%s: %s" % (self.url, message or "the command failed"))

    def _paced_control(self, events: list[list]) -> None:
        """Send key or mouse events, spaced out.

        The Linkr loses events sent too close together, so when there are
        several each is followed by a delay.  The Linkr answers before it
        has played them, so wait them out too, or a snapshot straight
        after a move would catch the pointer on its way.  That also keeps
        the requests in order when there are too many events for one, as
        for a relative move across the screen.
        """
        if not events:
            # Nothing to do, and the Linkr refuses an empty list.
            return
        if len(events) == 1:
            self._control(events)
            return
        per_request = MAX_EVENTS // 2
        for start in range(0, len(events), per_request):
            chunk = events[start:start + per_request]
            paced: list[list] = []
            for event in chunk:
                paced += [event, ["delay", EVENT_DELAY_MS]]
            self._control(paced)
            time.sleep(len(chunk) * EVENT_DELAY_MS / 1000)

    def _play(self, events: list[list]) -> None:
        """Send key or mouse events with the viewers' video while anyone
        watches, or else through the public API.

        The public API takes five requests a second.  Someone typing makes
        more, and a key's release held back for long enough has the target
        repeat the key.  The web interface sends its input on the video's
        WebSocket, which has no such limit.
        """
        for index, event in enumerate(events):
            message = self._view_message(event)
            if message is None or not self._send_to_view(message):
                self._paced_control(events[index:])
                return

    def _view_message(self, event: list) -> bytes | None:
        """A public API event as the video's WebSocket takes it, or None if
        it has to go through the public API."""
        if event[0] == "keyboard":
            return key_message(event[1], event[2])
        if event[0] == "mouse_abs" and self._view_mouse:
            _kind, buttons, x, y, wheel, _wheel_h = event
            # The Linkr's own wheel settings change what a wheel sent with
            # the video does, but not one sent through the public API.
            if not wheel:
                return mouse_message(buttons, x, y)
        return None

    def _send_to_view(self, message: bytes) -> bool:
        # Without _view_lock, which is held for as long as a video takes to
        # start: a key press must not wait for that.
        view = self._view
        if view is None:
            return False
        wait = self._next_event - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        if not view.send(message):
            return False
        self._next_event = time.monotonic() + EVENT_DELAY_MS / 1000
        return True

    # ------------------------------------------------------------------
    # Status and screen
    # ------------------------------------------------------------------

    def status(self) -> dict:
        # A delay of nothing checks the Linkr answers and takes the token,
        # without the cost of a snapshot. An empty list of events would be
        # cheaper still, but a Linkr answers it "control failed".
        self._control([["delay", 0]])
        # The size of the last snapshot may be out of date, and the Linkr
        # cannot say what it captures without taking another.
        status = {"online": True, "video": None}
        if self._device is not None:
            status["device"] = self._device
        return status

    def snapshot(self) -> Snapshot:
        return self._picture()

    def _picture(self, limit: float | None = None) -> Snapshot:
        """A snapshot, given up after about limit seconds, if any."""
        # In the MJPEG mode the viewers need, the public snapshot fails, so
        # snapshots then come from the video.  Hold the viewers' lock while
        # deciding which snapshot to take, and taking it: a viewer starting
        # meanwhile would switch the video mode under the public snapshot.
        asked = time.monotonic()
        if not self._view_lock.acquire(timeout=-1 if limit is None else limit):
            raise BackendError("the Linkr sent no picture within %g seconds (is the target "
                               "sending video?)" % limit)
        try:
            if limit is not None:
                limit = max(asked + limit - time.monotonic(), SCREEN_RETRY)
            view = self._live_view()
            if view is not None:
                data = view.latest(self.timeout)
            elif self._mjpeg:
                data = self._fresh_frame(asked, limit)
            else:
                try:
                    return self._snapshot()
                except BackendError:
                    if not self._in_mjpeg():
                        raise
                data = self._fresh_frame(asked, limit)
        finally:
            self._view_lock.release()
        self._screen = jpeg_size(data)
        return Snapshot("jpeg", data, *self._screen)

    def _in_mjpeg(self) -> bool:
        """Whether the public snapshot failed because the Linkr is not in
        WebRTC, as when koid left it in MJPEG before it restarted.  The
        caller holds _view_lock."""
        if self.storage is None:
            # Without the private API, koid never changes the mode.
            return False
        self._mjpeg = self.storage.video_codec() != 0
        return self._mjpeg

    def _fresh_frame(self, asked: float, limit: float | None) -> bytes:
        """A frame from the video while nobody watches.  The caller holds
        _view_lock, asked for it at asked and can wait limit seconds, or
        as long as a viewer."""
        view = self._start_view(asked, limit)
        try:
            frames = view.frames(limit)
            # The first may be an old picture the Linkr had.
            next(frames, None)
            data = next(frames, None)
        finally:
            view.release()
        if data is None:
            raise BackendError("no picture from the video of %s within %g seconds"
                               % (self.target, view.frame_timeout if limit is None else limit))
        return data

    def _snapshot(self) -> Snapshot:
        """snapshot() while nobody watches."""
        data = self._call("GET", "snapshot")
        size = jpeg_size(data)
        if size is None:
            # With no picture, for one when the target sends no video, a
            # Linkr answers {"code": 1, "message": "snapshot failed"}.
            message = None
            try:
                message = json.loads(data).get("message")
            except (ValueError, AttributeError):
                pass
            raise BackendError("%s: %s" % (self.url, message or "sent a snapshot that is not a JPEG"))
        self._screen = size
        return Snapshot("jpeg", data, size[0], size[1])

    def _screen_size(self) -> tuple[int, int]:
        if self._screen is None:
            # There is no picture while the target's screen is asleep, so
            # move the pointer by a pixel and back to wake it.  The other
            # commands for the target wait for this one, so do not wait as
            # long as a snapshot: they may be key presses.
            self._paced_control([["mouse_rel", self._buttons, 1, 0, 0, 0],
                                 ["mouse_rel", self._buttons, -1, 0, 0, 0]])
            deadline = time.monotonic() + SCREEN_WAIT
            while self._screen is None:
                try:
                    self._picture(max(deadline - time.monotonic(), SCREEN_RETRY))
                except BackendError:
                    # The public snapshot fails at once.
                    if time.monotonic() + SCREEN_RETRY >= deadline:
                        raise
                    time.sleep(SCREEN_RETRY)
        return self._screen

    def _live_view(self) -> LinkrView | None:
        """The viewers' source while anyone watches.  The caller holds
        _view_lock."""
        if self._view is not None and not self._view.running:
            self._view = None
        return self._view

    def view_open(self, fps: int | None = None) -> LinkrView:
        # A viewer who comes while another's video is starting, which takes
        # a few seconds, waits here and then joins it.  fps is not passed
        # on: the Linkr's MJPEG has no frame rate setting that koid knows
        # of, so each viewer is only sent fewer frames.
        asked = time.monotonic()
        with self._view_lock:
            if self._closed:
                raise BackendError("%s is closed: koid is stopping" % self.target)
            if self._view is not None and self._view.join():
                return self._view
            self._view = None
            view = self._start_view(asked)
            self._view_mouse = self.mouse_mode == "absolute" and self._mouse_is_absolute()
            self._view = view
            return view

    def _mouse_is_absolute(self) -> bool:
        try:
            absolute = self.storage.mouse_is_absolute()
        except BackendError as error:
            LOG.warning("%s: cannot tell the Linkr's mouse mode: %s", self.target, error)
            return False
        if not absolute:
            LOG.info("%s: the mouse would follow better with the mouse mode in the Linkr's "
                     "web interface set to absolute", self.target)
        return absolute

    def _start_view(self, asked: float, limit: float | None = None) -> LinkrView:
        """The video for one viewer.  The caller holds _view_lock, asked
        for it at asked and can wait limit seconds, if not the timeout."""
        if self._view_failure is not None and self._view_failure[0] >= asked:
            # It failed for someone else while this caller waited for the
            # lock.  With no picture that takes the whole timeout, so if
            # everyone waiting tried in turn, a snapshot could keep the
            # target's other commands waiting for minutes, and with them
            # the key press that would wake its screen.
            raise BackendError(self._view_failure[1])
        view = LinkrView(self.storage, self.url, self._tls,
                         self.timeout if limit is None else min(limit, self.timeout),
                         self.target)
        try:
            view.start()
        except BackendError as error:
            if limit is None:
                # A shorter try says nothing to those who can wait longer.
                self._view_failure = (time.monotonic(), str(error))
            raise
        finally:
            # Starting may switch the Linkr to MJPEG and then fail.
            self._mjpeg = self._mjpeg or view.in_mjpeg
        return view

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def type_text(self, text: str) -> None:
        for character in text:
            if character not in TEXT_CHARACTERS:
                raise InvalidRequest("the Linkr cannot type %r" % character)
        for start in range(0, len(text), TEXT_CHUNK * 8):
            events = text_events(text[start:start + TEXT_CHUNK * 8])
            self._control(events)
            # The Linkr answers before it has typed the text, so wait for
            # it: the pauses between the chunks, and one more for the last
            # chunk.  Otherwise a snapshot straight after would catch the
            # text half typed, and the next request would come too soon.
            chunks = sum(1 for event in events if event[0] == "text")
            time.sleep(chunks * TEXT_PAUSE_MS / 1000)

    def press(self, combinations: list[list[int]]) -> None:
        events = []
        for usages in combinations:
            codes = [_web_code(usage) for usage in usages]
            events += [["keyboard", code, True] for code in codes]
            events += [["keyboard", code, False] for code in reversed(codes)]
        self._play(events)

    def key_down(self, usage: int) -> None:
        code = _web_code(usage)
        self._play([["keyboard", code, True]])
        if code not in self._held_keys:
            self._held_keys.append(code)

    def key_up(self, usage: int) -> None:
        code = _web_code(usage)
        self._play([["keyboard", code, False]])
        if code in self._held_keys:
            self._held_keys.remove(code)

    def media_press(self, names: list[str]) -> None:
        lacking = [name for name in names if name not in MEDIA_KEYS]
        if lacking:
            raise Unsupported("a Linkr cannot press %s; only %s"
                              % (", ".join(lacking), ", ".join(MEDIA_KEYS)))
        events = []
        for name in names:
            events += [["keyboard", name, True], ["keyboard", name, False]]
        self._paced_control(events)

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------

    def _mouse_event(self, wheel: int = 0) -> list:
        if self.mouse_mode == "relative":
            return ["mouse_rel", self._buttons, 0, 0, wheel, 0]
        x, y = self._position
        return ["mouse_abs", self._buttons, x, y, wheel, 0]

    def _relative_moves(self, dx: int, dy: int, step: int) -> list[list]:
        """Relative events that move by (dx, dy), at most step at a time."""
        events = []
        while dx or dy:
            x = max(-step, min(step, dx))
            y = max(-step, min(step, dy))
            events.append(["mouse_rel", self._buttons, x, y, 0, 0])
            dx -= x
            dy -= y
        return events

    def mouse_move(self, x: int, y: int) -> None:
        width, height = self._screen_size()
        if self.mouse_mode == "absolute":
            self._absolute_move(to_fraction(x, width), to_fraction(y, height))
            return
        x = min(max(x, 0), width - 1)
        y = min(max(y, 0), height - 1)
        if self._buttons:
            # Dragging: going by the corner would drag there too, so move
            # on from where the last move left the pointer.
            events = self._relative_moves(x - self._pixels[0], y - self._pixels[1],
                                          self.mouse_step)
        else:
            # A relative mouse cannot tell where the pointer is, so push
            # it into the top-left corner first, by more than the whole
            # screen, and count from there.
            events = self._relative_moves(-width, -height, MAX_MOUSE_STEP) \
                + self._relative_moves(x, y, self.mouse_step)
        self._paced_control(events)
        self._pixels = (x, y)

    def _absolute_move(self, x: float, y: float) -> None:
        from_x, from_y = self._position
        self._position = (x, y)
        message = self._view_message(self._mouse_event())
        if message is not None and self._send_to_view(message):
            # Often enough to follow the pointer as it is.
            self._moved = time.monotonic()
            return
        steps = 1
        if self._moved is not None and time.monotonic() - self._moved <= GLIDE_WITHIN \
                and (x, y) != (from_x, from_y):
            steps = GLIDE_STEPS
        events = []
        for step in range(1, steps):
            self._position = (from_x + (x - from_x) * step / steps,
                              from_y + (y - from_y) * step / steps)
            events.append(self._mouse_event())
        self._position = (x, y)
        events.append(self._mouse_event())
        self._paced_control(events)
        self._moved = time.monotonic()

    def mouse_click(self, button: str, count: int, x: int | None, y: int | None) -> None:
        if x is not None:
            self.mouse_move(x, y)
        bit = MOUSE_BUTTONS[button]
        for click in range(count):
            if click:
                time.sleep(CLICK_INTERVAL)
            self._buttons |= bit
            down = self._mouse_event()
            self._buttons &= ~bit
            self._play([down, self._mouse_event()])

    def mouse_down(self, button: str) -> None:
        self._buttons |= MOUSE_BUTTONS[button]
        self._play([self._mouse_event()])

    def mouse_up(self, button: str) -> None:
        self._buttons &= ~MOUSE_BUTTONS[button]
        self._play([self._mouse_event()])

    def mouse_scroll(self, notches: int) -> None:
        # koid's positive notches scroll up, as with a USB wheel; the
        # Linkr's wheelV scrolls down when positive, as Radxa's own client
        # (radxa-linkr/linkr-skills) documents it.  A step is five
        # notches, so the nearest number of steps, but never none.
        steps = round(notches / NOTCHES_PER_WHEEL_STEP)
        if notches and not steps:
            steps = 1 if notches > 0 else -1
        events = []
        remaining = steps
        while remaining:
            step = max(-MAX_WHEEL_STEP, min(MAX_WHEEL_STEP, remaining))
            events.append(self._mouse_event(-step))
            remaining -= step
        self._paced_control(events)

    # ------------------------------------------------------------------
    # USB storage
    # ------------------------------------------------------------------

    def _storage(self) -> LinkrStorage:
        if self.storage is None:
            raise Unsupported("USB storage on a Linkr needs its password_file")
        storage = self.storage
        if self._device is None:
            # Read once, with the login the images take anyway, so that
            # status can say what the Linkr is without a login of its own.
            # Only reported: not worth failing a command over.
            try:
                self._device = storage.device()
            except BackendError as error:
                LOG.warning("%s: cannot tell what the Linkr is: %s", self.target, error)
        return storage

    def _replugged(self) -> None:
        """Mounting or unmounting re-plugs the Linkr's whole USB device, so
        the target lets go of any key or button held.  Not from firmware
        1.8.0, which always has its drives plugged in."""
        if self._storage().drives():
            return
        self._held_keys.clear()
        self._buttons = 0

    def _drive(self, mounted: str) -> dict:
        """What the Linkr says of the drive presenting an image; nothing
        on firmware before 1.8.0, whose one drive is a writable stick."""
        return next((drive for drive in self._storage().drives()
                     if drive.get("file") == mounted), {})

    def _is_spent(self, mounted: str) -> bool:
        """Whether to delete the image presented once it is taken out: one
        of koid's own that the target could write to, so that it may not
        be what its name says any more."""
        return (mounted.startswith(IMAGE_PREFIX) and not self.keep_images
                and not self._drive(mounted).get("read_only"))

    def _take_out(self, mounted: str) -> None:
        """Unmount the image presented, and delete it if it is spent."""
        storage = self._storage()
        # Once it is unmounted the Linkr no longer says.
        spent = self._is_spent(mounted)
        storage.unmount()
        self._replugged()
        self._inserted = None
        if spent:
            storage.delete(mounted)

    def storage_insert(self, image: DiskImage, mode: str, writable: bool) -> dict:
        storage = self._storage()
        # The target can always write to a stick a Linkr presents, whatever
        # writable asks.  That does no harm to an insert that did not ask
        # for it, as each stick starts from a fresh copy, and
        # storage_status() says it is writable.
        if storage.mass_storage() is False:
            # The Linkr would only refuse to mount it once it is uploaded.
            raise BackendError("%s has mass storage turned off: turn on \"Virtual CD-ROM "
                               "and disk\" in its web interface, under Advanced settings, "
                               "USB gadget, then save and apply" % self.url)

        name = image_name(image.name, image.digest())
        if any(drive.get("cdrom") for drive in storage.drives()):
            name = _name_for(name, mode)
        elif mode != "stick":
            raise Unsupported("%s presents images only as a USB stick: a Linkr has a CD "
                              "drive from firmware 1.8.0" % self.url)
        stored, mounted = storage.images()
        sizes = {entry.get("name"): entry.get("size") for entry in stored}
        presented = mounted == name and self._inserted == name
        if (mode == "stick" and sizes.get(name) == image.size and not self.keep_images
                and not presented):
            # Any stick is writable, so a whole copy left from before, by a
            # koid that stopped before it took it out, may hold what a
            # target wrote to it: start clean.  An upload that stopped
            # part way was never presented, so it is carried on from, and
            # one koid presents now is left alone, as the target holding
            # it is the one that wrote to it.
            LOG.info("%s: deleting %s, left from before, to upload it afresh",
                     self.target, name)
            if mounted == name:
                storage.unmount()
                mounted = ""
                self._replugged()
            storage.delete(name)
            sizes.pop(name)
        if sizes.get(name) != image.size:
            # An upload that stopped part way is listed under a name of its
            # own, and the Linkr carries on from it, so what it takes up
            # counts as free.
            free = storage.free_space() + (sizes.get(name + INCOMPLETE) or 0)
            replaced = mounted if mounted != name else ""
            if replaced and self._is_spent(replaced):
                # Deleted before the upload, below.
                free += sizes.get(replaced) or 0
            if image.size > free:
                raise BackendError("the Linkr has %d bytes free, not enough for %s (%d bytes)"
                                   % (free, image.name, image.size))
            if replaced:
                # Before the upload, which can take many minutes, as the
                # target may have the drive locked.
                self._take_out(replaced)
            storage.upload(image, name)
            stored, mounted = storage.images()
            if not any(entry.get("name") == name and entry.get("size") == image.size
                       for entry in stored):
                raise BackendError("the Linkr did not list %s after it was uploaded" % name)

        if mounted != name:
            if mounted:
                self._take_out(mounted)
            storage.mount(name)
            self._replugged()
        self._inserted = name
        status = self.storage_status()
        if status["image"] != name:
            raise BackendError("the Linkr did not mount %s" % name)
        if status["mode"] != mode:
            raise BackendError("the Linkr presents %s as a %s, not a %s"
                               % (name, status["mode"], mode))
        return status

    def storage_eject(self) -> None:
        storage = self._storage()
        _stored, mounted = storage.images()
        if mounted:
            self._take_out(mounted)
        self._inserted = None

    def storage_status(self) -> dict:
        storage = self._storage()
        _stored, mounted = storage.images()
        if self._inserted and mounted != self._inserted:
            # Someone unmounted it, on the Linkr's own web page.
            self._inserted = None
        drive = self._drive(mounted) if mounted else {}
        # Without a word from the Linkr, what earlier firmware always does.
        return {
            "inserted": bool(mounted),
            "image": mounted or None,
            "mode": "cdrom" if drive.get("cdrom") else "stick",
            "writable": not drive.get("read_only"),
        }


def _name_for(name: str, mode: str) -> str:
    """The name that has a Linkr with a CD drive present an image as mode
    asks: it goes by the extension, .iso for the CD drive."""
    is_iso = name.lower().endswith(".iso")
    if mode == "cdrom":
        return name if is_iso else name + ".iso"
    return name + ".img" if is_iso else name


def _web_code(usage: int) -> str:
    """The Linkr's name for a key: the browser's KeyboardEvent.code."""
    try:
        return keys.web_code(usage)
    except ValueError as error:
        raise Unsupported(str(error)) from error
