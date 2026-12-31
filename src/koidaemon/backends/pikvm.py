# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""Backend for PiKVM, and other devices running its kvmd daemon.

Everything goes through kvmd's HTTP API (https://docs.pikvm.org/api/),
authenticated with the X-KVMD-User and X-KVMD-Passwd headers.  Tested with
a PiKVM V4 Mini running kvmd 4.61.

Configuration:

    [targets.pikvm-a]
    backend = "pikvm"
    url = "https://pikvm-07.lab"
    user = "admin"                      # optional; default admin
    password_file = "/run/secrets/pikvm-07"
    ca_file = "pikvm-07.pem"            # optional; trust this certificate
    verify_tls = true                   # optional; false skips the check
    keymap = "en-us"                    # optional; kvmd's default otherwise
    timeout = 30                        # optional; seconds per request
    port = "1.2"                        # optional; the target's port on a switch
    switch_settle = 1.0                 # optional; seconds to wait after switching

A PiKVM's certificate is self-signed out of the box: either give its
certificate as ca_file (better) or set verify_tls = false.

A PiKVM Switch, or a kvmd KVM with its own ports such as a GL.iNet one,
serves several targets: give each its port, as kvmd names it (unit.channel,
from 1.1).  The keyboard, mouse, video and USB storage follow the active
port, so koid switches to a target's port before each command, and the
targets share one queue.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from koidaemon import commands, keys, tls
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.errors import BackendError, ConfigError, InvalidRequest, Unsupported
from koidaemon.images import jpeg_size
from koidaemon.uploads import (IMAGE_PREFIX, MIN_CD_SIZE, DiskImage, UploadError, image_name,
                               stored_image)
from koidaemon.websocket import WebSocket, WebSocketError

LOG = logging.getLogger(__name__)

# kvmd takes absolute mouse positions scaled to this range, whatever the
# screen size, and wheel steps of at most this size.
MOUSE_MIN = -32768
MOUSE_MAX = 32767
MAX_WHEEL_STEP = 127

# Pause between the clicks of a double click.
CLICK_INTERVAL = 0.05

# kvmd releases held keys and buttons as it sees a WebSocket client leave,
# just after answering its close; wait this long before pressing them again.
RELEASE_SETTLE = 0.25

# How long to wait for video once kvmd's streamer is running, and how
# often to look.
VIDEO_WAIT = 10.0
VIDEO_POLL_INTERVAL = 0.25

# How long kvmd may take to notice an uploaded or deleted image, and how
# often to look.
IMAGE_WAIT = 10.0
IMAGE_POLL_INTERVAL = 0.25

# How often to look whether a switch has changed port.
SWITCH_POLL_INTERVAL = 0.1

# A port as kvmd's switch names it: unit 1-5, channel 1-4.
PORT_PATTERN = re.compile(r"^[1-5]\.[1-4]$")


class _Unavailable(BackendError):
    """kvmd answered 503: what was asked for is not ready, such as video."""


def to_mouse_range(position: int, size: int) -> int:
    """Scale a pixel position on a screen of this size to kvmd's range.

    Positions off the screen are pulled back onto its edge.
    """
    if size <= 1:
        return MOUSE_MIN
    position = min(max(position, 0), size - 1)
    return MOUSE_MIN + round(position * (MOUSE_MAX - MOUSE_MIN) / (size - 1))


class PiKVMBackend(Backend):
    name = "pikvm"
    # Listed, not ALL_CAPABILITIES, so that a new capability is not claimed
    # before this backend has it.
    capabilities = frozenset((commands.SNAPSHOT, commands.KEYBOARD, commands.MOUSE,
                              commands.STORAGE_STICK, commands.STORAGE_CDROM))

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.url = settings.get_str("url").rstrip("/")
        if not self.url.startswith(("https://", "http://")):
            raise ConfigError("target %r: url must start with https:// or http://" % target)
        self.user = settings.get_str("user", "admin")
        self.password = settings.get_password()
        self.keymap = settings.get_str("keymap", None)
        self.timeout = settings.get_float("timeout", 30.0)
        ca_file = settings.get_path("ca_file", None)
        verify_tls = settings.get_bool("verify_tls", True)
        self.port = settings.get_str("port", None)
        self.switch_settle = settings.get_float("switch_settle", 1.0)
        settings.finish()
        if self.port is not None and not PORT_PATTERN.match(self.port):
            raise ConfigError('target %r: port must be a switch port such as "1.2"' % target)
        if self.switch_settle < 0:
            raise ConfigError("target %r: switch_settle cannot be negative" % target)
        self._tls = tls.client_context(ca_file, verify_tls)
        # The last screen size seen, so that placing the pointer does not
        # need kvmd's streamer started for every move.
        self._screen: tuple[int, int] | None = None
        # Keys (kvmd's names) and mouse buttons held down with key_down and
        # mouse_down, in the order they were pressed.  kvmd releases
        # everything held when a WebSocket client leaves, so after koid's
        # own WebSocket closes they are pressed again.
        self._held_keys: list[str] = []
        self._held_buttons: list[str] = []
        # Whether koid inserted an image for this target and has not
        # ejected it.
        self._inserted = False

    @property
    def resource(self) -> str:
        return "pikvm:%s" % self.url

    def describe(self) -> dict:
        description = super().describe()
        description["url"] = self.url
        if self.port is not None:
            description["port"] = self.port
        return description

    # ------------------------------------------------------------------
    # Switch ports
    # ------------------------------------------------------------------

    def _active_port(self) -> str | None:
        summary = self._json("GET", "switch").get("summary") or {}
        return summary.get("active_id")

    def select(self) -> None:
        if self.port is None or self._active_port() == self.port:
            return
        LOG.info("%s: switching %s to port %s", self.target, self.url, self.port)
        self._json("POST", "switch/set_active", {"port": self.port})
        deadline = time.monotonic() + self.timeout
        while self._active_port() != self.port:
            if time.monotonic() >= deadline:
                raise BackendError("%s did not switch to port %s" % (self.url, self.port))
            time.sleep(SWITCH_POLL_INTERVAL)
        # The target sees a new keyboard and drive, and the video a new
        # signal; keys sent at once can be lost.
        self._screen = None
        time.sleep(self.switch_settle)

    @property
    def holding(self) -> bool:
        return bool(self._held_keys or self._held_buttons or self._inserted)

    def release(self) -> None:
        for key in reversed(self._held_keys):
            self._json("POST", "hid/events/send_key", {"key": key, "state": "0"})
        self._held_keys.clear()
        for button in reversed(self._held_buttons):
            self._json("POST", "hid/events/send_mouse_button", {"button": button, "state": "0"})
        self._held_buttons.clear()
        if self._inserted:
            self.storage_eject()

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _call(self, method: str, path: str, query: dict | None = None,
              body=None, headers: dict | None = None, timeout: float | None = None):
        """Make one API request and return the raw response body."""
        url = "%s/api/%s" % (self.url, path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("X-KVMD-User", self.user)
        request.add_header("X-KVMD-Passwd", self.password)
        for name, value in (headers or {}).items():
            request.add_header(name, value)

        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout,
                                        context=self._tls) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code == 503:
                raise _Unavailable(self._describe_http_error(error)) from error
            raise BackendError(self._describe_http_error(error)) from error
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise BackendError("cannot reach %s: %s" % (self.url, reason)) from error

    def _describe_http_error(self, error: urllib.error.HTTPError) -> str:
        if error.code in (401, 403):
            return "%s refused the login for %s" % (self.url, self.user)
        # kvmd explains failures in a JSON body: {"ok": false, "result":
        # {"error": "...", "error_msg": "..."}}.
        try:
            result = json.loads(error.read())["result"]
            detail = result.get("error_msg") or result.get("error")
        except (ValueError, KeyError, TypeError, AttributeError):
            detail = None
        if detail:
            return "%s: %s" % (self.url, detail)
        return "%s answered HTTP %d" % (self.url, error.code)

    def _json(self, method: str, path: str, query: dict | None = None, **kwargs) -> dict:
        """Make an API request and return the "result" of its JSON answer."""
        body = self._call(method, path, query, **kwargs)
        try:
            answer = json.loads(body)
        except ValueError as error:
            raise BackendError("%s sent something that is not JSON" % self.url) from error
        if not answer.get("ok"):
            result = answer.get("result") or {}
            raise BackendError("%s: %s" % (self.url, result.get("error_msg", "request failed")))
        return answer.get("result") or {}

    # ------------------------------------------------------------------
    # Status and screen
    # ------------------------------------------------------------------

    def _source(self) -> dict | None:
        """The video source's state, or None while the streamer is stopped."""
        streamer = self._json("GET", "streamer").get("streamer")
        if not streamer:
            return None
        return streamer.get("source")

    def _remember_screen(self, source: dict | None) -> tuple[int, int] | None:
        """The screen size from a video source that has a signal, if it
        says one, remembered for placing the pointer."""
        if not _has_signal(source):
            return None
        resolution = source.get("resolution") or {}
        width = resolution.get("width")
        height = resolution.get("height")
        if not width or not height:
            return None
        self._screen = (width, height)
        return self._screen

    def status(self) -> dict:
        # status does not switch ports: on another port, the video is
        # another target's.
        if self.port is not None and self._active_port() != self.port:
            return {"online": True, "video": None, "port": self.port, "active": False}
        # Only reports video while kvmd's streamer happens to be running:
        # starting it just to look would make status slow.
        size = self._remember_screen(self._source())
        video = None
        if size is not None:
            video = {"width": size[0], "height": size[1]}
        status = {"online": True, "video": video, "hid": self._hid()}
        if self.port is not None:
            status.update(port=self.port, active=True)
        return status

    def _hid(self) -> dict:
        """Whether the target takes keyboard and mouse reports, as kvmd
        last found when it sent one: false once one could not be sent,
        such as when the target is off or its USB cable is not plugged in.
        """
        state = self._json("GET", "hid")
        hid = {device: bool((state.get(device) or {}).get("online"))
               for device in ("keyboard", "mouse")}
        # GL.iNet's kvmd also says whether a host has enumerated its USB
        # device; PiKVM's gives null.
        if state.get("connected") is not None:
            hid["connected"] = bool(state["connected"])
        return hid

    def _watch(self) -> WebSocket:
        """A connection to kvmd's WebSocket, which keeps its streamer running."""
        url = self.url.replace("http", "ws", 1) + "/api/ws?stream=1"
        headers = {"X-KVMD-User": self.user, "X-KVMD-Passwd": self.password}
        return WebSocket(url, headers, self._tls, self.timeout)

    @contextlib.contextmanager
    def _video(self):
        """Make sure kvmd's streamer runs and has a signal; yield the source.

        kvmd only runs its streamer while someone watches, so if it is
        stopped this watches through kvmd's WebSocket until the block ends.
        """
        source = self._source()
        if _has_signal(source):
            yield source
            return

        watching = self._watch() if source is None else contextlib.nullcontext()
        try:
            with watching:
                yield self._wait_for_video()
        except WebSocketError as error:
            if error.status in (401, 403):
                raise BackendError("%s refused the login for %s" % (self.url, self.user)) from error
            raise BackendError("%s: cannot watch the video: %s" % (self.url, error)) from error
        finally:
            if source is None:
                self._press_held_again()

    def _press_held_again(self) -> None:
        """Press what koid holds down again, after kvmd released it all
        because koid's WebSocket closed."""
        if not self._held_keys and not self._held_buttons:
            return
        time.sleep(RELEASE_SETTLE)
        try:
            for key in self._held_keys:
                self._json("POST", "hid/events/send_key", {"key": key, "state": "1"})
            for button in self._held_buttons:
                self._json("POST", "hid/events/send_mouse_button",
                           {"button": button, "state": "1"})
        except BackendError as error:
            LOG.warning("%s: could not press held keys and buttons again: %s",
                        self.target, error)

    def _wait_for_video(self) -> dict:
        deadline = time.monotonic() + VIDEO_WAIT
        while True:
            source = self._source()
            if _has_signal(source):
                return source
            if time.monotonic() >= deadline:
                raise BackendError("no video signal from the target")
            time.sleep(VIDEO_POLL_INTERVAL)

    def snapshot(self) -> Snapshot:
        with self._video() as source:
            self._remember_screen(source)
            data = self._take_snapshot()
        size = jpeg_size(data)
        if size is None:
            return Snapshot("jpeg", data)
        return Snapshot("jpeg", data, size[0], size[1])

    def _take_snapshot(self) -> bytes:
        # A streamer that has just started may not have a frame yet.
        deadline = time.monotonic() + VIDEO_WAIT
        while True:
            try:
                return self._call("GET", "streamer/snapshot", {"allow_offline": "0"})
            except _Unavailable as error:
                if time.monotonic() >= deadline:
                    raise BackendError("no video signal from the target") from error
            time.sleep(VIDEO_POLL_INTERVAL)

    def _screen_size(self) -> tuple[int, int]:
        """The target's screen size, needed to place the pointer in pixels.

        The streamer's state is cheap to ask for and gives the current size
        while it runs.  Otherwise the last size seen is used, and kvmd's
        streamer is only started (by watching, which releases held keys and
        buttons) when koid has never seen one.
        """
        size = self._remember_screen(self._source())
        if size is None:
            size = self._screen
        if size is None:
            with self._video() as source:
                size = self._remember_screen(source)
        if size is None:
            raise BackendError("kvmd did not say the screen size, so pixel positions "
                               "cannot be placed")
        return size

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def type_text(self, text: str) -> None:
        # limit=0 lifts kvmd's default limit of 1024 characters.
        query = {"limit": "0"}
        if self.keymap:
            query["keymap"] = self.keymap
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        self._json("POST", "hid/print", query, body=text.encode("utf-8"), headers=headers)

    def press(self, combinations: list[list[int]]) -> None:
        # One key at a time: kvmd's send_shortcut, which would do a whole
        # combination, is newer than many PiKVMs' kvmd.
        for usages in combinations:
            codes = [_web_code(usage) for usage in usages]
            for code in codes:
                self._json("POST", "hid/events/send_key", {"key": code, "state": "1"})
            for code in reversed(codes):
                self._json("POST", "hid/events/send_key", {"key": code, "state": "0"})
                # Released, even if it was held before.
                _forget(self._held_keys, code)

    def key_down(self, usage: int) -> None:
        code = _web_code(usage)
        self._json("POST", "hid/events/send_key", {"key": code, "state": "1"})
        _remember(self._held_keys, code)

    def key_up(self, usage: int) -> None:
        code = _web_code(usage)
        self._json("POST", "hid/events/send_key", {"key": code, "state": "0"})
        _forget(self._held_keys, code)

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------

    def mouse_move(self, x: int, y: int) -> None:
        width, height = self._screen_size()
        query = {
            "to_x": str(to_mouse_range(x, width)),
            "to_y": str(to_mouse_range(y, height)),
        }
        self._json("POST", "hid/events/send_mouse_move", query)

    def mouse_click(self, button: str, count: int, x: int | None, y: int | None) -> None:
        if x is not None:
            self.mouse_move(x, y)
        for click in range(count):
            if click:
                time.sleep(CLICK_INTERVAL)
            # Without a state kvmd presses and releases the button.
            self._json("POST", "hid/events/send_mouse_button", {"button": button})
        _forget(self._held_buttons, button)

    def mouse_down(self, button: str) -> None:
        self._json("POST", "hid/events/send_mouse_button", {"button": button, "state": "1"})
        _remember(self._held_buttons, button)

    def mouse_up(self, button: str) -> None:
        self._json("POST", "hid/events/send_mouse_button", {"button": button, "state": "0"})
        _forget(self._held_buttons, button)

    def mouse_scroll(self, notches: int) -> None:
        # Positive delta_y scrolls up, as with a USB wheel.  Each request
        # can move at most MAX_WHEEL_STEP.
        remaining = notches
        while remaining:
            step = max(-MAX_WHEEL_STEP, min(MAX_WHEEL_STEP, remaining))
            self._json("POST", "hid/events/send_mouse_wheel",
                       {"delta_x": "0", "delta_y": str(step)})
            remaining -= step

    # ------------------------------------------------------------------
    # USB storage
    # ------------------------------------------------------------------

    def _msd(self) -> dict:
        state = self._json("GET", "msd")
        if not state.get("enabled"):
            raise Unsupported("this PiKVM has no mass storage drive enabled")
        return state

    def _online_msd(self) -> dict:
        state = self._msd()
        if not state.get("online"):
            # kvmd would take the image, but the target would see no drive.
            raise BackendError("%s has no mass storage drive on its USB gadget (on a "
                               "GL.iNet, turn on virtual media)" % self.url)
        return state

    def _disconnect(self, state: dict) -> None:
        drive = state.get("drive") or {}
        if drive.get("connected"):
            self._json("POST", "msd/set_connected", {"connected": "0"})

    def _upload(self, image: DiskImage, name: str) -> None:
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(image.size),
        }
        # kvmd deletes an image whose upload stops short.
        query = {"image": name, "remove_incomplete": "1"}
        # A client pushing the image over HTTP is only asked for it here,
        # and sends it in a second request that comes back to this point.
        contents = image.open()
        LOG.info("%s: uploading %s (%d bytes) as %s", self.target, image.name, image.size, name)
        try:
            self._json("POST", "msd/write", query, body=contents, headers=headers)
        except UploadError:
            # Cut short on purpose; make sure nothing half-written stays.
            self._remove(name)
            raise
        finally:
            close = getattr(contents, "close", None)
            if close is not None:
                close()

    def _remove(self, name: str) -> None:
        try:
            self._json("POST", "msd/remove", {"image": name})
        except BackendError:
            pass

    def storage_insert(self, image: DiskImage, mode: str, writable: bool) -> dict:
        _check_cd_size(image.name, image.size, mode)
        digest = image.digest()

        state = self._online_msd()
        self._disconnect(state)
        self._drop_written(state)

        name = image_name(image.name, digest)
        # Asked again: the copy just deleted may have been of this image.
        stored = _stored(self._msd())
        if name not in stored or not stored[name].get("complete", True):
            self._upload(image, name)
            self._wait_for_image(name)
        return self._present(name, image.name, mode, writable)

    def storage_insert_stored(self, name: str, mode: str, writable: bool) -> dict:
        state = self._online_msd()
        image = stored_image(_listed(state), name)
        _check_cd_size(name, image["size"], mode)
        if name == _written(state):
            raise BackendError("the target could write to %s, so koid deletes it rather than "
                               "present it again: insert the image itself" % name)
        self._disconnect(state)
        self._drop_written(state)
        return self._present(name, name, mode, writable)

    def _present(self, name: str, shown: str, mode: str, writable: bool) -> dict:
        """Connect the drive with a stored image; errors call it shown."""
        cdrom = mode == "cdrom"
        params = {
            "image": name,
            "cdrom": "1" if cdrom else "0",
            "rw": "1" if writable else "0",
        }
        self._json("POST", "msd/set_params", params)
        self._json("POST", "msd/set_connected", {"connected": "1"})
        self._inserted = True

        # kvmd quietly drops flags it cannot honour, such as cdrom for an
        # image too big to be a CD, so check what it actually did.
        status = self.storage_status()
        if status["image"] != name or not status["inserted"]:
            raise BackendError("the PiKVM did not connect %s" % name)
        if status["mode"] != mode:
            raise BackendError("the PiKVM would not present %s as a %s"
                               " (too big for a CD?)" % (shown, mode))
        if status["writable"] != writable:
            raise BackendError("the PiKVM would not make %s %s"
                               % (shown, "writable" if writable else "read-only"))
        return status

    def _wait_for_image(self, name: str) -> None:
        """Wait for kvmd to notice an uploaded image.

        kvmd finds images by watching its storage directory, so for a
        moment after an upload it does not know the image and refuses to
        select it.
        """
        deadline = time.monotonic() + IMAGE_WAIT
        while True:
            if _stored(self._msd()).get(name, {}).get("complete", False):
                return
            if time.monotonic() >= deadline:
                raise BackendError("the PiKVM did not list %s after it was uploaded" % name)
            time.sleep(IMAGE_POLL_INTERVAL)

    def _delete(self, name: str) -> None:
        """Delete a stored image, while the drive is disconnected.

        Until kvmd notices that the image is gone, it still lists it and
        refuses to upload another under its name, so wait for that.
        """
        self._json("POST", "msd/remove", {"image": name})
        deadline = time.monotonic() + IMAGE_WAIT
        while name in _stored(self._msd()):
            if time.monotonic() >= deadline:
                raise BackendError("the PiKVM still lists %s after it was deleted" % name)
            time.sleep(IMAGE_POLL_INTERVAL)

    def _drop_written(self, state: dict) -> None:
        """Delete the image the drive had, now disconnected, if the target
        could write to it: it may no longer be what its name says, and
        would be used for the next insert of the image it was."""
        name = _written(state)
        if name is not None:
            LOG.info("%s: deleting %s, which the target could write to", self.target, name)
            self._delete(name)

    def storage_eject(self) -> None:
        state = self._msd()
        self._disconnect(state)
        self._inserted = False
        self._drop_written(state)

    def storage_list(self) -> list[dict]:
        return _listed(self._msd())

    def storage_delete(self, image: DiskImage) -> dict:
        # kvmd lists a partial upload under the image's own name.
        return self.storage_delete_stored(image_name(image.name, image.digest()))

    def storage_delete_stored(self, name: str) -> dict:
        state = self._msd()
        if name not in _stored(state):
            return {"deleted": False}
        # kvmd removes no image at all while the drive is connected.
        presented = _presented(state)
        if presented not in (None, name):
            raise BackendError("the PiKVM cannot delete an image while it presents another "
                               "(%s): eject that first" % presented)
        if presented == name:
            self._disconnect(state)
            self._inserted = False
        self._delete(name)
        return {"deleted": True}

    def storage_status(self) -> dict:
        drive = self._msd().get("drive") or {}
        image = drive.get("image") or {}
        return {
            "inserted": bool(drive.get("connected")),
            "image": image.get("name"),
            "mode": "cdrom" if drive.get("cdrom") else "stick",
            "writable": bool(drive.get("rw")),
        }


def _stored(state: dict) -> dict[str, dict]:
    """The images in kvmd's storage, by name, from its drive's state."""
    return (state.get("storage") or {}).get("images", {})


def _presented(state: dict) -> str | None:
    """The image the target sees, if any: kvmd also names the last one
    while the drive is disconnected."""
    drive = state.get("drive") or {}
    if not drive.get("connected"):
        return None
    return (drive.get("image") or {}).get("name")


def _written(state: dict) -> str | None:
    """The image koid uploaded that the drive has, or last had, writable.

    kvmd remembers both once its drive is disconnected, so this also finds
    one that was ejected in the PiKVM's web interface.
    """
    drive = state.get("drive") or {}
    name = (drive.get("image") or {}).get("name")
    if drive.get("rw") and name in _stored(state) and name.startswith(IMAGE_PREFIX):
        return name
    return None


def _listed(state: dict) -> list[dict]:
    """The images in kvmd's storage, as storage_list gives them."""
    presented = _presented(state)
    return [{"name": name, "size": image.get("size"),
             "partial": not image.get("complete", True), "inserted": name == presented}
            for name, image in _stored(state).items()]


def _check_cd_size(name: str, size: int, mode: str) -> None:
    # kvmd would fail with a bare HTTP 500.
    if mode == "cdrom" and size < MIN_CD_SIZE:
        raise InvalidRequest("%s is too small to be a CD: the PiKVM needs at least %d KiB"
                             % (name, MIN_CD_SIZE // 1024))


def _has_signal(source: dict | None) -> bool:
    """Whether a video source has a signal.  A GL.iNet KVM's says it is
    online with no signal, and its real_resolution says "no_signal"."""
    return (source is not None and bool(source.get("online"))
            and source.get("real_resolution") != "no_signal")


def _remember(held: list[str], name: str) -> None:
    if name not in held:
        held.append(name)


def _forget(held: list[str], name: str) -> None:
    if name in held:
        held.remove(name)


def _web_code(usage: int) -> str:
    """kvmd's name for a key."""
    try:
        return keys.web_code(usage)
    except ValueError as error:
        raise Unsupported(str(error)) from error
