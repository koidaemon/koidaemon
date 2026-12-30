# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""A target whose USB storage comes from another backend than the rest.

A storage table in a target adds USB storage that its backend lacks, or
replaces the backend's own:

    [targets.board-a]
    backend = "nanokvm-usb"
    ...

    [targets.board-a.storage]
    backend = "usb-gadget"

SeparateStorage is not a backend to configure by name: koidaemon.config
makes one for a target with such a table.  To the daemon it is a backend
like any other.
"""

from __future__ import annotations

import logging

from koidaemon import commands
from koidaemon.backends.base import Backend, Snapshot
from koidaemon.errors import BackendError, ConfigError, KoiError

LOG = logging.getLogger(__name__)

STORAGE = frozenset((commands.STORAGE_STICK, commands.STORAGE_CDROM))


class SeparateStorage(Backend):
    # Its two devices' queues are not joined up, so neither may have
    # another target's commands in it.
    one_target = True

    def __init__(self, target: str, main: Backend, storage: Backend) -> None:
        super().__init__(target, None)
        self.main = main
        self.storage = storage
        self.name = "%s with %s storage" % (main.name, storage.name)
        if not storage.capabilities & STORAGE:
            raise ConfigError("target %r: %s has no USB storage" % (target, storage.name))
        if storage.resource == main.resource:
            # Each would have its own idea of what is held there.
            raise ConfigError("target %r uses %s twice, for its storage and the rest"
                              % (target, main.resource))
        self.capabilities = main.capabilities - STORAGE | storage.capabilities & STORAGE
        self.mouse_buttons = main.mouse_buttons

    @property
    def backends(self) -> tuple[Backend, ...]:
        return (self.main, self.storage)

    @property
    def resource(self) -> str:
        return self.main.resource

    def describe(self) -> dict:
        description = self.main.describe()
        description["capabilities"] = sorted(self.capabilities)
        description["storage"] = self.storage.describe()
        description["storage"]["capabilities"] = sorted(self.storage.capabilities & STORAGE)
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
        status["storage"] = _status(self.storage)
        return status

    # ------------------------------------------------------------------
    # Storage commands go to one backend, and all others to the other
    # ------------------------------------------------------------------

    def storage_insert(self, image, mode: str, writable: bool) -> dict:
        return self.storage.storage_insert(image, mode, writable)

    def storage_eject(self) -> None:
        self.storage.storage_eject()

    def storage_status(self) -> dict:
        return self.storage.storage_status()

    def snapshot(self) -> Snapshot:
        return self.main.snapshot()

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
    reached should not hide the other."""
    try:
        return backend.status()
    except KoiError as error:
        LOG.debug("%s: no status from %s: %s", backend.target, backend.name, error)
        return {"online": False, "video": None, "error": str(error)}
