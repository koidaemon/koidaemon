# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""A target whose USB storage or picture comes from another backend than
the rest.

A storage table in a target adds USB storage that its backend lacks, or
replaces the backend's own.  A video table adds a picture, only to a
backend that has none:

    [targets.board-a]
    backend = "nanokvm-usb"
    ...

    [targets.board-a.storage]
    backend = "usb-gadget"

    [targets.board-b]
    backend = "usb-gadget"

    [targets.board-b.video]
    backend = "v4l2"
    ...

PartsBackend is not a backend to configure by name: koidaemon.config
makes one for a target with such tables.  To the daemon it is a backend
like any other.
"""

from __future__ import annotations

import logging

from koidaemon import commands
from koidaemon.backends.base import Backend, Snapshot
from koidaemon.errors import BackendError, ConfigError, KoiError

LOG = logging.getLogger(__name__)

# The capabilities that a table of each name is for.
PARTS = {
    "storage": frozenset((commands.STORAGE_STICK, commands.STORAGE_CDROM)),
    "video": frozenset((commands.SNAPSHOT,)),
}
INPUT = frozenset((commands.KEYBOARD, commands.MOUSE))


def check_video(target: str, main: type[Backend], video: type[Backend]) -> None:
    """Refuse a video table that would leave something unused without
    saying so.  This goes by the classes, as a backend that is not to be
    used may well lack settings."""
    if not video.capabilities & PARTS["video"]:
        raise ConfigError("target %r: %s has no picture" % (target, video.name))
    if main.capabilities & PARTS["video"]:
        raise ConfigError("target %r: %s has a picture of its own, which a video table "
                          "cannot replace" % (target, main.name))
    if video.capabilities & INPUT:
        raise ConfigError("target %r: %s is more than a picture: make it the target's own "
                          "backend, or use v4l2 for its capture device alone"
                          % (target, video.name))


class PartsBackend(Backend):
    # Its devices' queues are not joined up, so none may have another
    # target's commands in it.
    one_target = True

    def __init__(self, target: str, main: Backend, parts: dict[str, Backend]) -> None:
        super().__init__(target, None)
        self.main = main
        self.storage = parts.get("storage", main)
        self.video = parts.get("video", main)
        self.parts = parts
        self.name = "%s with %s" % (main.name, " and ".join(
            "%s %s" % (backend.name, part) for part, backend in parts.items()))
        if "storage" in parts and not self.storage.capabilities & PARTS["storage"]:
            raise ConfigError("target %r: %s has no USB storage" % (target, self.storage.name))
        self.capabilities = main.capabilities
        self.mouse_buttons = main.mouse_buttons
        resources = {main.resource}
        for part, backend in parts.items():
            if backend.resource in resources:
                # Each would have its own idea of what is held there.
                raise ConfigError("target %r uses %s twice" % (target, backend.resource))
            resources.add(backend.resource)
            self.capabilities = (self.capabilities - PARTS[part]
                                 | backend.capabilities & PARTS[part])

    @property
    def backends(self) -> tuple[Backend, ...]:
        return (self.main, *self.parts.values())

    @property
    def resource(self) -> str:
        return self.main.resource

    def describe(self) -> dict:
        description = self.main.describe()
        description["capabilities"] = sorted(self.capabilities)
        for part, backend in self.parts.items():
            description[part] = backend.describe()
            description[part]["capabilities"] = sorted(backend.capabilities & PARTS[part])
        return description

    def close(self) -> None:
        for backend in self.backends:
            backend.close()

    def select(self) -> None:
        for backend in self.backends:
            backend.select()

    @property
    def holding(self) -> bool:
        return any(backend.holding for backend in self.backends)

    def release(self) -> None:
        """Let go of everything that can be let go of, even if one backend
        fails."""
        problems = []
        for backend in self.backends:
            try:
                if backend.holding:
                    backend.release()
            except KoiError as error:
                problems.append(str(error))
        if problems:
            raise BackendError("; ".join(problems))

    def status(self) -> dict:
        status = _status(self.main)
        if "storage" in self.parts:
            status["storage"] = _status(self.storage)
        if "video" in self.parts:
            video = _status(self.video)
            status["video"] = video.pop("video")
            # Under capture, as for a backend with a capture device of its
            # own, and with whether it is there.
            capture = video.pop("capture", {})
            status["capture"] = {**video, **capture}
        return status

    # ------------------------------------------------------------------
    # Commands, each passed to the backend it belongs to
    # ------------------------------------------------------------------

    def storage_insert(self, image, mode: str, writable: bool) -> dict:
        return self.storage.storage_insert(image, mode, writable)

    def storage_eject(self) -> None:
        self.storage.storage_eject()

    def storage_status(self) -> dict:
        return self.storage.storage_status()

    def snapshot(self) -> Snapshot:
        return self.video.snapshot()

    def type_text(self, text: str) -> None:
        self.main.type_text(text)

    def press(self, combinations: list[list[int]]) -> None:
        self.main.press(combinations)

    def key_down(self, usage: int) -> None:
        self.main.key_down(usage)

    def key_up(self, usage: int) -> None:
        self.main.key_up(usage)

    def media_press(self, names: list[str]) -> None:
        self.main.media_press(names)

    def mouse_move(self, x: int, y: int) -> None:
        self.main.mouse_move(x, y)

    def mouse_click(self, button: str, count: int, x: int | None, y: int | None) -> None:
        self.main.mouse_click(button, count, x, y)

    def mouse_down(self, button: str) -> None:
        self.main.mouse_down(button)

    def mouse_up(self, button: str) -> None:
        self.main.mouse_up(button)

    def mouse_scroll(self, notches: int) -> None:
        self.main.mouse_scroll(notches)

    def kvm_reset(self) -> None:
        self.main.kvm_reset()


def _status(backend: Backend) -> dict:
    """A backend's status, or why there is none: one that cannot be
    reached should not hide the others."""
    try:
        return backend.status()
    except KoiError as error:
        LOG.debug("%s: no status from %s: %s", backend.target, backend.name, error)
        return {"online": False, "video": None, "error": str(error)}
