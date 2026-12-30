# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""The daemon: one Unix socket, many clients, one queue per KVM device.

Several targets can share a KVM device, such as the ports of a switch.  Its
commands run one at a time, in the order they arrive.  A target that holds
the device (see Backend.holding) keeps it: the other targets' commands wait
until it lets go, or fail as busy after queue_timeout.  A hold older than
hold_timeout is taken away when another target is waiting, in case whoever
held it has gone.

The protocol is a JSON object per line in each direction.  A request:

    {"command": "keyboard.type", "target": "board-a", "args": {"text": "root\\n"}}

and its reply, either

    {"ok": true, "result": {...}}
    {"ok": false, "error": {"code": "unsupported", "message": "..."}}

A client may send several requests on one connection, one after another.
docs/protocol.md lists the commands.

storage.insert with "upload" instead of "image" has the client send the
image's contents: if the KVM needs them, koid answers {"ok": true,
"send": SIZE} first, the client sends exactly SIZE bytes, and koid then
sends the reply.

A request with "progress": true also hears how an upload to the KVM is
going, as {"ok": true, "progress": {"done": BYTES, "total": BYTES}} lines
before the reply.

video.view hands the connection over to the target's video: for each
frame koid sends {"ok": true, "frame": SIZE} and then SIZE bytes of
JPEG.  The client stops watching by hanging up; if the video ends
first, the reply follows the last frame.
"""

from __future__ import annotations

import base64
import grp
import json
import logging
import os
import pathlib
import socket
import socketserver
import threading
import time
from contextlib import contextmanager

from koidaemon import __version__, commands, images, mjpeg
from koidaemon.backends.base import Backend
from koidaemon.errors import (BackendError, Busy, InvalidRequest, KoiError, UnknownTarget,
                              Unsupported)
from koidaemon.uploads import MEGABYTE, LocalImage, PushedImage, SendImage

LOG = logging.getLogger(__name__)

# Requests are small (a pushed image's contents come after the request,
# not in it), so refuse anything larger than this.
MAX_REQUEST = 64 * 1024

# How long a client sending an image may go quiet before koid gives up on
# it.  The KVM stays locked while an image arrives.
UPLOAD_IDLE_TIMEOUT = 60.0

# How long a client watching the video may stop reading before koid drops
# it: the capture runs for as long as anyone watches.
VIEWER_TIMEOUT = 30.0

# How long a command waits for its KVM device, and how long a target may
# hold the device while another is waiting.
DEFAULT_QUEUE_TIMEOUT = 600.0
DEFAULT_HOLD_TIMEOUT = 7200.0

# Commands that do not need the device to serve their target: they neither
# wait for a holder nor switch ports.
UNSELECTED = ("status",)


def _ask_for_another_request(size: int):
    raise SendImage(size)


class _Device:
    """One KVM device's queue: one command at a time, and while a target
    holds the device, only that target's commands."""

    def __init__(self, resource: str, queue_timeout: float, hold_timeout: float) -> None:
        self.resource = resource
        self.queue_timeout = queue_timeout
        self.hold_timeout = hold_timeout
        self._condition = threading.Condition()
        self._busy = False
        self._holder: Backend | None = None
        self._held_since = 0.0
        self._waiting = 0

    def state(self) -> dict:
        with self._condition:
            holder = self._holder
            return {
                "held_by": holder.target if holder else None,
                "held_for": round(time.monotonic() - self._held_since) if holder else None,
                "waiting": self._waiting,
            }

    def _may_run(self, backend: Backend, selects: bool) -> bool:
        if self._busy:
            return False
        return not selects or self._holder is None or self._holder is backend

    def _expired(self, backend: Backend) -> Backend | None:
        """The holder, if its hold has run out and backend wants the device."""
        holder = self._holder
        if (not self._busy and holder is not None and holder is not backend
                and time.monotonic() - self._held_since >= self.hold_timeout):
            return holder
        return None

    @contextmanager
    def turn(self, backend: Backend, selects: bool = True):
        """Wait for backend's turn on the device, and keep it for the block.

        With selects false (status), only another command running is waited
        for, not another target's hold.
        """
        deadline = time.monotonic() + self.queue_timeout
        expired = None
        with self._condition:
            self._waiting += 1
            try:
                while not self._may_run(backend, selects):
                    expired = selects and self._expired(backend)
                    if expired:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Busy(self._why_busy(backend))
                    if selects and self._holder is not None and self._holder is not backend:
                        # Wake when the hold runs out, too.
                        ends = self._held_since + self.hold_timeout - time.monotonic()
                        remaining = min(remaining, max(ends, 0.01))
                    self._condition.wait(remaining)
                self._busy = True
            finally:
                self._waiting -= 1

        try:
            if expired:
                self._take_away(expired)
            yield
        finally:
            with self._condition:
                self._update_holder(backend)
                self._busy = False
                self._condition.notify_all()

    def _why_busy(self, backend: Backend) -> str:
        if self._holder is not None and self._holder is not backend:
            return ("%s: the KVM is held by %s (for %d s); gave up after waiting %d s"
                    % (backend.target, self._holder.target,
                       time.monotonic() - self._held_since, self.queue_timeout))
        return "%s: the KVM was busy for %d s" % (backend.target, self.queue_timeout)

    def _take_away(self, holder: Backend) -> None:
        LOG.warning("%s: held the KVM for over %d s while others waited; releasing it",
                    holder.target, self.hold_timeout)
        try:
            holder.select()
            holder.release()
        except KoiError as error:
            LOG.warning("%s: could not release it: %s", holder.target, error)
        with self._condition:
            if self._holder is holder:
                self._holder = None

    def _update_holder(self, backend: Backend) -> None:
        try:
            holding = backend.holding
        except Exception:
            LOG.exception("%s: cannot tell whether it holds the KVM", backend.target)
            holding = False
        if holding and self._holder is not backend:
            if self._holder is not None:
                # Only possible if a command ran without selecting.
                LOG.warning("%s: took the KVM from %s", backend.target, self._holder.target)
            LOG.info("%s: holds the KVM", backend.target)
            self._holder = backend
            self._held_since = time.monotonic()
        elif not holding and self._holder is backend:
            LOG.info("%s: let go of the KVM", backend.target)
            self._holder = None


class Daemon:
    """Runs commands on targets.  handle() works without a socket."""

    def __init__(self, targets: dict[str, Backend],
                 queue_timeout: float = DEFAULT_QUEUE_TIMEOUT,
                 hold_timeout: float = DEFAULT_HOLD_TIMEOUT) -> None:
        self.targets = targets
        # One queue per KVM device, so its commands never overlap.
        self._devices = {}
        for backend in targets.values():
            if backend.resource not in self._devices:
                self._devices[backend.resource] = _Device(backend.resource, queue_timeout,
                                                          hold_timeout)
        self._server: socketserver.UnixStreamServer | None = None
        self._serving = threading.Event()

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    def handle(self, request, receive=None) -> dict:
        """Run one request and return the reply.

        receive(size) is how a pushed image's contents are asked for: it
        returns the stream they arrive on.  Without it, a request that
        needs them is answered {"ok": true, "send": SIZE}, for the client
        to send them in a request of their own.  On the socket it also
        sends video.view's frames; elsewhere video.view is refused.
        """
        try:
            result = self._run(request, receive or _ask_for_another_request)
        except SendImage as send:
            return {"ok": True, "send": send.size}
        except KoiError as error:
            return {"ok": False, "error": {"code": error.code, "message": str(error)}}
        except Exception as error:
            LOG.exception("request %r failed", request)
            message = "internal error: %s" % error
            return {"ok": False, "error": {"code": "failed", "message": message}}
        return {"ok": True, "result": result}

    def _run(self, request, receive) -> dict:
        if not isinstance(request, dict) or not isinstance(request.get("command"), str):
            raise InvalidRequest("a request is an object with a command")
        name = request["command"]
        if name == "targets":
            return self._list_targets()
        if name == "info":
            return {"version": __version__}

        target = request.get("target")
        if not isinstance(target, str):
            raise InvalidRequest("%s needs a target" % name)
        if target not in self.targets:
            raise UnknownTarget("no target called %r" % target)
        backend = self.targets[target]

        if not isinstance(request.get("args", {}), dict):
            raise InvalidRequest("args must be an object")
        args = commands.validate(name, request.get("args"))
        needed = commands.required_capability(name, args)
        if not commands.has_capability(backend.capabilities, needed):
            raise Unsupported("%s (%s) cannot do %s" % (target, backend.name, name))
        if args.get("button") is not None and args["button"] not in backend.mouse_buttons:
            raise Unsupported("%s (%s) has no %s mouse button"
                              % (target, backend.name, args["button"]))

        if name == "video.view":
            # Not in the device's queue, which would hold every other
            # command back for as long as anyone watched.
            if commands.VIDEO_VIEW not in self._capabilities(backend):
                raise Unsupported("%s (%s) cannot do %s: other targets share its KVM"
                                  % (target, backend.name, name))
            return self._watch(target, backend, receive, args["fps"])

        LOG.info("%s: %s", target, name)
        device = self._devices[backend.resource]
        if name == "release" and not backend.holding:
            # Nothing to let go of: no need to wait for the device.
            return {}
        selects = name not in UNSELECTED
        with device.turn(backend, selects):
            if selects:
                backend.select()
            result = self._dispatch(backend, name, args, receive)
        if name == "status" and len(self._sharing(backend)) > 1:
            result["kvm"] = device.state()
        return result

    def _watch(self, target: str, backend: Backend, receive, fps: int | None) -> dict:
        """Send a target's video to a socket client, frame by frame, at
        most fps a second, until it hangs up or the video ends."""
        send_frame = getattr(receive, "send_frame", None)
        if send_frame is None:
            raise InvalidRequest("video.view works only on koid's socket")
        source = backend.view_open(fps)
        LOG.info("%s: watching over the socket%s (%d watching)", target,
                 "" if fps is None else " at up to %d fps" % fps, source.viewers)
        started = time.monotonic()
        problem = None
        try:
            # frames() gives the newest frame each time, so a client that
            # reads slowly misses frames rather than falling behind.
            for frame in source.frames(mjpeg.FRAME_TIMEOUT, fps):
                send_frame(frame)
            if source.running:
                how = "no frame for %g seconds" % mjpeg.FRAME_TIMEOUT
                problem = ("no video frame from %s for %g seconds"
                           % (target, mjpeg.FRAME_TIMEOUT))
            else:
                how = "the video ended"
                problem = "the video of %s ended" % target
        except TimeoutError:
            how = "dropped: it read nothing for %g seconds" % VIEWER_TIMEOUT
        except OSError:
            how = "it went away"
        finally:
            source.release()
        LOG.info("%s: stopped watching over the socket after %s: %s", target,
                 duration(time.monotonic() - started), how)
        if problem is None:
            receive.gone = True
            return {}
        raise BackendError(problem)

    def _sharing(self, backend: Backend) -> list[str]:
        """The targets on backend's KVM device."""
        return [name for name, other in self.targets.items()
                if other.resource == backend.resource]

    def _capabilities(self, backend: Backend) -> frozenset:
        """What a target can do: what its backend can, but for watching
        the video of a KVM that other targets share.  Watching neither
        selects the target nor holds the KVM, so a viewer would be shown
        whichever target the KVM serves at the time."""
        if len(self._sharing(backend)) > 1:
            return backend.capabilities - {commands.VIDEO_VIEW}
        return backend.capabilities

    def _list_targets(self) -> dict:
        targets = {}
        for name, backend in sorted(self.targets.items()):
            targets[name] = backend.describe()
            targets[name]["capabilities"] = sorted(self._capabilities(backend))
        return {"targets": targets}

    def _dispatch(self, backend: Backend, name: str, args: dict, receive=None) -> dict:
        """Call the backend method for a validated command."""
        if name == "status":
            status = backend.status()
            status["capabilities"] = sorted(self._capabilities(backend))
            if commands.MOUSE in backend.capabilities:
                status["mouse_buttons"] = list(backend.mouse_buttons)
            return status
        if name == "release":
            backend.release()
            return {}
        if name == "snapshot":
            snapshot = images.convert(backend.snapshot(), args["format"])
            return {
                "format": snapshot.format,
                "width": snapshot.width,
                "height": snapshot.height,
                "data": base64.b64encode(snapshot.data).decode("ascii"),
            }

        if name == "keyboard.type":
            backend.type_text(args["text"])
        elif name == "keyboard.press":
            backend.press(args["combinations"])
        elif name == "keyboard.down":
            backend.key_down(args["usage"])
        elif name == "keyboard.up":
            backend.key_up(args["usage"])
        elif name == "keyboard.media":
            backend.media_press(args["keys"])
        elif name == "mouse.move":
            backend.mouse_move(args["x"], args["y"])
        elif name == "mouse.click":
            backend.mouse_click(args["button"], args["count"], args["x"], args["y"])
        elif name == "mouse.down":
            backend.mouse_down(args["button"])
        elif name == "mouse.up":
            backend.mouse_up(args["button"])
        elif name == "mouse.scroll":
            backend.mouse_scroll(args["notches"])
        elif name == "storage.insert":
            return self._insert(backend, args, receive or _ask_for_another_request)
        elif name == "storage.eject":
            backend.storage_eject()
        elif name == "storage.status":
            return backend.storage_status()
        elif name == "kvm.reset":
            backend.kvm_reset()
        else:
            # commands.validate() only lets known commands through.
            raise InvalidRequest("unknown command %r" % name)
        return {}

    def _insert(self, backend: Backend, args: dict, receive) -> dict:
        send = getattr(receive, "send_progress", None)
        if args["upload"] is None:
            image = LocalImage(pathlib.Path(args["image"]))
            image.progress = _Progress(backend.target, image.name, send)
            return backend.storage_insert(image, args["mode"], args["writable"])

        upload = args["upload"]
        image = PushedImage(upload["name"], upload["size"], upload["sha256"], receive)
        image.progress = _Progress(backend.target, image.name, send)
        try:
            return backend.storage_insert(image, args["mode"], args["writable"])
        finally:
            # If the backend stopped reading part way, take the rest of what
            # the client sends so that the reply is not lost in it.
            if image.reader is not None:
                image.reader.drain()
                if not image.reader.finished:
                    _connection_lost(receive)

    # ------------------------------------------------------------------
    # Socket
    # ------------------------------------------------------------------

    def listen(self, path: pathlib.Path, mode: int = 0o660, group: str | None = None) -> None:
        """Create the socket.  Fails if another koid is already using it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        _remove_stale_socket(path)

        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                daemon._serve_connection(self.rfile, self.wfile, self.connection)

        self._server = _Server(str(path), Handler)
        os.chmod(path, mode)
        if group is not None:
            os.chown(path, -1, grp.getgrnam(group).gr_gid)
        LOG.info("listening on %s", path)

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        """Serve until shutdown(), which takes up to poll_interval to notice."""
        self._serving.set()
        self._server.serve_forever(poll_interval)

    def shutdown(self) -> None:
        """Stop serving; safe to call from another thread."""
        # shutdown() waits for serve_forever() to return, so only call it
        # once serving has started.
        if self._serving.is_set():
            self._server.shutdown()

    def close(self) -> None:
        if self._server is not None:
            path = self._server.server_address
            self._server.server_close()
            try:
                os.unlink(path)
            except OSError:
                pass
        for backend in self.targets.values():
            backend.close()

    def _serve_connection(self, rfile, wfile, connection=None) -> None:
        while True:
            line = rfile.readline(MAX_REQUEST + 1)
            if not line:
                return
            if len(line) > MAX_REQUEST:
                reply = {"ok": False, "error": {"code": "invalid", "message": "request too large"}}
                wfile.write(json.dumps(reply).encode() + b"\n")
                return
            channel = _SocketChannel(rfile, wfile, connection)
            try:
                request = json.loads(line)
            except ValueError:
                reply = {"ok": False, "error": {"code": "invalid", "message": "not JSON"}}
            else:
                channel.wants_progress = isinstance(request, dict) and \
                    request.get("progress") is True
                reply = self.handle(request, channel)
            if channel.gone:
                # A client watching the video has hung up.
                return
            if connection is not None:
                connection.settimeout(None)
            try:
                wfile.write(json.dumps(reply).encode() + b"\n")
                wfile.flush()
            except OSError:
                # The command has run all the same.  Or it was a viewer that
                # gave up waiting for the first frame.
                LOG.info("the client went away before it got a reply")
                return
            if channel.lost:
                # Part of an image is still unread; nothing more on this
                # connection can be understood.
                return


class _SocketChannel:
    """Asks a socket client for a pushed image, and sends it the video's
    frames, on the same connection."""

    def __init__(self, rfile, wfile, connection) -> None:
        self._rfile = rfile
        self._wfile = wfile
        self._connection = connection
        self.lost = False
        self.wants_progress = False
        # The client hung up while watching: there is no one to reply to.
        self.gone = False

    def __call__(self, size: int):
        self._wfile.write(json.dumps({"ok": True, "send": size}).encode() + b"\n")
        self._wfile.flush()
        if self._connection is not None:
            self._connection.settimeout(UPLOAD_IDLE_TIMEOUT)
        return self._rfile

    def send_progress(self, done: int, total: int) -> None:
        if self.wants_progress:
            message = {"ok": True, "progress": {"done": done, "total": total}}
            try:
                self._wfile.write(json.dumps(message).encode() + b"\n")
                self._wfile.flush()
            except OSError:
                # The client has gone.  This runs inside the upload to the
                # KVM, which would take the error for one of its own: let
                # it finish.
                self.wants_progress = False

    def send_frame(self, frame: bytes) -> None:
        if self._connection is not None:
            self._connection.settimeout(VIEWER_TIMEOUT)
        self._wfile.write(json.dumps({"ok": True, "frame": len(frame)}).encode() + b"\n")
        self._wfile.write(frame)
        self._wfile.flush()


class _Progress:
    """Passes on how an upload is going, at most once a percent, to a
    client that asked, and logs it every ten percent."""

    def __init__(self, target: str, name: str, send) -> None:
        self._target = target
        self._name = name
        self._send = send
        self._percent: int | None = None

    def __call__(self, done: int, total: int) -> None:
        percent = done * 100 // total if total else 100
        if percent == self._percent:
            return
        if self._percent is None or percent // 10 != self._percent // 10:
            LOG.info("%s: %s %d%% uploaded (%d of %d MB)", self._target, self._name,
                     percent, done // MEGABYTE, total // MEGABYTE)
        self._percent = percent
        if self._send is not None:
            self._send(done, total)


def duration(seconds: float) -> str:
    """Like 1h02m03s, 2m03s or 3s."""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return "%dh%02dm%02ds" % (hours, minutes, seconds)
    if minutes:
        return "%dm%02ds" % (minutes, seconds)
    return "%ds" % seconds


def _connection_lost(receive) -> None:
    if isinstance(receive, _SocketChannel):
        receive.lost = True


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _remove_stale_socket(path: pathlib.Path) -> None:
    """Remove a socket left behind by a koid that died, but not a live one."""
    if not path.exists():
        return
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except OSError:
        os.unlink(path)
        return
    finally:
        probe.close()
    raise KoiError("%s is in use: is koid already running?" % path)
