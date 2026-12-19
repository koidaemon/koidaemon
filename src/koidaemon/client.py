# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""Talking to koid from Python, over its Unix socket or its HTTP API.

    from koidaemon.client import Client

    koi = Client()      # the socket; Client(url=..., token=...) for HTTP
    koi.call("keyboard.type", "board-a", text="root\\n")
    snapshot = koi.snapshot("board-a")
    koi.storage_insert("board-a", "installer.iso", mode="cdrom", push=True)
    for jpeg in koi.view("board-a"):    # the socket only
        ...

Errors from the daemon are raised as the matching koidaemon.errors class.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import socket
import ssl
import urllib.error
import urllib.request
from typing import Callable

from koidaemon.backends.base import Snapshot
from koidaemon.config import DEFAULT_SOCKET
from koidaemon.errors import ERRORS_BY_CODE, KoiError
from koidaemon.uploads import READ_CHUNK, file_digest


def default_socket() -> pathlib.Path:
    """$KOID_SOCKET if set, else koid's default socket."""
    return pathlib.Path(os.environ.get("KOID_SOCKET", DEFAULT_SOCKET))


class Client:
    """A connection to koid.  With a url it uses the HTTP API, which needs
    the token configured in koid's [http] section."""

    def __init__(self, socket_path: pathlib.Path | None = None, url: str | None = None,
                 token: str | None = None, ca_file: pathlib.Path | None = None,
                 timeout: float | None = None) -> None:
        self.socket_path = socket_path or default_socket()
        self.url = url.rstrip("/") if url else None
        if self.url and not token:
            raise KoiError("the HTTP API needs a token")
        self.token = token
        self.ca_file = ca_file
        # No timeout by default: uploading a storage image can take minutes.
        self.timeout = timeout

    def call(self, command: str, target: str | None = None, **args) -> dict:
        """Run one command and return its result."""
        return self._result(self._send(self._request(command, target, args)))

    @staticmethod
    def _request(command: str, target: str | None, args: dict) -> dict:
        request = {"command": command, "args": args}
        if target is not None:
            request["target"] = target
        return request

    def _send(self, request: dict, image: pathlib.Path | None = None,
              progress: Callable[[int, int], None] | None = None) -> dict:
        if self.url:
            reply = self._call_http(request)
            if image is not None and "send" in reply:
                reply = self._upload_http(request, image)
            return reply
        return self._call_socket(request, image, progress)

    @staticmethod
    def _result(reply: dict) -> dict:
        if reply.get("ok"):
            return reply.get("result", {})
        error = reply.get("error", {})
        error_class = ERRORS_BY_CODE.get(error.get("code"), KoiError)
        raise error_class(error.get("message", "unknown error"))

    def storage_insert(self, target: str, image: str | os.PathLike, mode: str = "stick",
                       writable: bool = False, push: bool = False,
                       progress: Callable[[int, int], None] | None = None) -> dict:
        """Present a disk image to the target as a USB stick or CD.

        Without push, koid opens the file itself, so it must see it at the
        same path.  With push, the file's contents are sent to koid, and
        only if the KVM does not already have them.

        progress(done, total), if given, hears how the upload to the KVM
        is going, in bytes; only over the socket.
        """
        path = pathlib.Path(image).resolve()
        args = {"mode": mode, "writable": writable}
        if push:
            args["upload"] = _describe(path)
        else:
            args["image"] = str(path)
        request = self._request("storage.insert", target, args)
        if progress is not None and not self.url:
            request["progress"] = True
        return self._result(self._send(request, path if push else None, progress))

    def storage_delete(self, target: str, image: str | os.PathLike,
                       push: bool = False) -> dict:
        """Delete the KVM's stored copy of a disk image.

        Without push, koid reads the file itself to find its stored copy,
        so it must see it at the same path.  With push, the file's name,
        size and SHA-256 are sent instead; never its contents.
        """
        path = pathlib.Path(image).resolve()
        if not push:
            return self.call("storage.delete", target, image=str(path))
        return self.call("storage.delete", target, upload=_describe(path))

    def _connect(self) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        try:
            connection.connect(str(self.socket_path))
        except OSError as error:
            connection.close()
            # Some errors, such as a path too long for a socket, have
            # no strerror.
            reason = error.strerror or str(error)
            raise KoiError("cannot connect to koid at %s: %s"
                           % (self.socket_path, reason)) from error
        return connection

    def _call_socket(self, request: dict, image: pathlib.Path | None = None,
                     progress: Callable[[int, int], None] | None = None) -> dict:
        with self._connect() as connection:
            try:
                connection.sendall(json.dumps(request).encode() + b"\n")
                with connection.makefile("rb") as replies:
                    line = _reply_line(replies, progress)
                    if image is not None and line and "send" in json.loads(line):
                        _send_file(connection, image)
                        line = _reply_line(replies, progress)
            except OSError:
                # The daemon went away mid-request; treat it like no reply.
                line = b""

        if not line:
            raise KoiError("koid closed the connection without replying")
        return json.loads(line)

    def _call_http(self, request: dict) -> dict:
        return self._post("/v1/command", json.dumps(request).encode(),
                          {"Content-Type": "application/json"})

    def _upload_http(self, request: dict, image: pathlib.Path) -> dict:
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(request["args"]["upload"]["size"]),
            "Koid-Request": json.dumps(request),
        }
        try:
            with open(image, "rb") as contents:
                return self._post("/v1/upload", contents, headers)
        except OSError as error:
            raise KoiError("cannot read %s: %s" % (image, error.strerror)) from error

    def _post(self, path: str, data, headers: dict) -> dict:
        http_request = urllib.request.Request(
            self.url + path,
            data=data,
            method="POST",
            headers={"Authorization": "Bearer " + self.token, **headers},
        )
        context = None
        if self.url.startswith("https://"):
            cafile = str(self.ca_file) if self.ca_file else None
            context = ssl.create_default_context(cafile=cafile)

        try:
            with urllib.request.urlopen(http_request, timeout=self.timeout,
                                        context=context) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            # Failed commands come back with an error status and the same
            # JSON reply as on the socket.
            body = error.read()
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise KoiError("cannot reach koid at %s: %s" % (self.url, reason)) from error

        try:
            return json.loads(body)
        except ValueError as error:
            raise KoiError("koid at %s sent something that is not JSON" % self.url) from error

    def targets(self) -> dict:
        return self.call("targets")["targets"]

    def view(self, target: str, fps: int | None = None):
        """Watch the target's video: yields each frame, a JPEG, until the
        video ends, which raises the error koid gives.  With fps, at most
        that many frames a second.  Closing the generator stops watching.
        Only over the socket."""
        if self.url:
            raise KoiError("watching the video works only over koid's socket")
        request = self._request("video.view", target, {} if fps is None else {"fps": fps})
        with self._connect() as connection:
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as replies:
                while True:
                    line = replies.readline()
                    if not line:
                        raise KoiError("koid closed the connection without replying")
                    message = json.loads(line)
                    size = message.get("frame") if isinstance(message, dict) else None
                    if not isinstance(size, int):
                        self._result(message)
                        return
                    frame = replies.read(size)
                    if len(frame) != size:
                        raise KoiError("koid closed the connection part way through a frame")
                    yield frame

    def snapshot(self, target: str, format: str = "png") -> Snapshot:
        """A picture of the screen: png, jpeg, or native for whatever the
        KVM sends."""
        result = self.call("snapshot", target, format=format)
        data = base64.b64decode(result["data"])
        return Snapshot(result["format"], data, result.get("width"), result.get("height"))


def _send_file(connection: socket.socket, path: pathlib.Path) -> None:
    with open(path, "rb") as contents:
        while True:
            chunk = contents.read(READ_CHUNK)
            if not chunk:
                return
            connection.sendall(chunk)


def _describe(path: pathlib.Path) -> dict:
    """A file's name, size and SHA-256, as storage commands take them."""
    try:
        return {"name": path.name, "size": path.stat().st_size, "sha256": file_digest(path)}
    except OSError as error:
        raise KoiError("cannot read %s: %s" % (path, error.strerror)) from error


def _reply_line(replies, progress) -> bytes:
    """The next line from koid that is not news of an upload's progress,
    which goes to progress(done, total)."""
    while True:
        line = replies.readline()
        if not line:
            return line
        message = json.loads(line)
        news = message.get("progress") if isinstance(message, dict) else None
        if not isinstance(news, dict):
            return line
        if progress is not None:
            progress(news.get("done", 0), news.get("total", 0))
