# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""A backend with no KVM behind it, for trying koid and its clients.

It does what a KVM would, in memory: it remembers what was typed, where
the pointer is, which keys and buttons are held, what image is inserted
and which were before, logs what each call was given, and draws most of
that in its snapshots, so a client can see that its input arrived.  It is
also the smallest complete backend, to read alongside docs/backends.md.

Configuration:

    [targets.dummy-a]
    backend = "dummy"
    width = 1024                        # optional; the screen's size
    height = 768                        # optional
    device = "desk"                     # optional; targets naming the same
                                        # device share it, as on a switch
"""

from __future__ import annotations

import io
import logging
import time

from PIL import Image, ImageDraw

from koidaemon import commands, keys
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.errors import ConfigError
from koidaemon.uploads import DiskImage, stored_image

LOG = logging.getLogger(__name__)

# How much typed text is kept, for the snapshot.
TYPED_KEPT = 400


class DummyBackend(Backend):
    name = "dummy"
    # Listed, not ALL_CAPABILITIES, so that a new capability is not claimed
    # before this backend has it.
    capabilities = frozenset((commands.SNAPSHOT, commands.KEYBOARD, commands.MOUSE,
                              commands.STORAGE_STICK, commands.STORAGE_CDROM))

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.width = settings.get_int("width", 1024)
        self.height = settings.get_int("height", 768)
        self.device = settings.get_str("device", None)
        # Anything left over is a mistake in the configuration.
        settings.finish()
        if not (1 <= self.width <= 8192 and 1 <= self.height <= 8192):
            raise ConfigError("target %r: width and height must be 1 to 8192" % target)

        self.typed = ""
        self.pointer = (0, 0)
        # Held keys (by browser key code) and buttons, in the order pressed.
        self.held_keys: list[str] = []
        self.held_buttons: list[str] = []
        # What storage_insert presented, as storage_status reports it.
        self.drive = {"inserted": False, "image": None, "mode": "stick", "writable": False}
        # The images "stored" on the KVM, as name and size.  A real backend
        # names them with uploads.image_name(); this one never reads an
        # image, so has no digest to name it by.
        self.images: dict[str, int] = {}

    @property
    def resource(self) -> str:
        # Calls are serialised per resource: targets naming the same device
        # take turns, as the ports of a switch do.
        return "dummy:%s" % (self.device or self.target)

    def describe(self) -> dict:
        description = super().describe()
        if self.device is not None:
            description["device"] = self.device
        return description

    def _log(self, what: str, *details) -> None:
        LOG.info("%s: %s%s", self.target, what,
                 "".join(" %r" % (detail,) for detail in details))

    # ------------------------------------------------------------------
    # Sharing the device
    # ------------------------------------------------------------------

    def select(self) -> None:
        # Called before every command but status; a switch would change to
        # this target's port here.
        pass

    @property
    def holding(self) -> bool:
        # While true, other targets on the device wait.
        return bool(self.held_keys or self.held_buttons or self.drive["inserted"])

    def release(self) -> None:
        self.held_keys.clear()
        self.held_buttons.clear()
        self.storage_eject()

    # ------------------------------------------------------------------
    # Status and screen
    # ------------------------------------------------------------------

    def status(self) -> dict:
        # Cheap, and never selects: status is polled.
        return {"online": True, "video": {"width": self.width, "height": self.height}}

    def snapshot(self) -> Snapshot:
        picture = Image.new("RGB", (self.width, self.height), (32, 32, 48))
        draw = ImageDraw.Draw(picture)
        lines = [
            "koid dummy target %s, %dx%d" % (self.target, self.width, self.height),
            time.strftime("%Y-%m-%d %H:%M:%S"),
            "pointer: %d, %d" % self.pointer,
            "keys held: %s" % (" ".join(self.held_keys) or "none"),
            "buttons held: %s" % (" ".join(self.held_buttons) or "none"),
            "drive: %s" % (_describe_drive(self.drive)),
            "typed:",
        ] + self.typed.splitlines()[-20:]
        draw.multiline_text((10, 10), "\n".join(lines), fill=(230, 230, 230))
        x, y = self.pointer
        draw.line((x - 8, y, x + 8, y), fill=(255, 64, 64))
        draw.line((x, y - 8, x, y + 8), fill=(255, 64, 64))
        output = io.BytesIO()
        picture.save(output, "PNG")
        return Snapshot("png", output.getvalue(), self.width, self.height)

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def type_text(self, text: str) -> None:
        self._log("type", text)
        self.typed = (self.typed + text)[-TYPED_KEPT:]

    def press(self, combinations: list[list[int]]) -> None:
        # Combinations come as lists of HID usages, already checked.
        names = ["+".join(keys.web_code(usage) for usage in usages) for usages in combinations]
        self._log("press", *names)
        for usages in combinations:
            for usage in usages:
                # Pressed and released: no longer held, even if it was.
                _forget(self.held_keys, keys.web_code(usage))

    def key_down(self, usage: int) -> None:
        code = keys.web_code(usage)
        self._log("key down", code)
        if code not in self.held_keys:
            self.held_keys.append(code)

    def key_up(self, usage: int) -> None:
        code = keys.web_code(usage)
        self._log("key up", code)
        _forget(self.held_keys, code)

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------

    def mouse_move(self, x: int, y: int) -> None:
        self._log("move", x, y)
        # Positions off the screen are pulled back onto its edge.
        self.pointer = (min(x, self.width - 1), min(y, self.height - 1))

    def mouse_click(self, button: str, count: int, x: int | None, y: int | None) -> None:
        if x is not None:
            self.mouse_move(x, y)
        self._log("click", button, count)
        _forget(self.held_buttons, button)

    def mouse_down(self, button: str) -> None:
        self._log("button down", button)
        if button not in self.held_buttons:
            self.held_buttons.append(button)

    def mouse_up(self, button: str) -> None:
        self._log("button up", button)
        _forget(self.held_buttons, button)

    def mouse_scroll(self, notches: int) -> None:
        self._log("scroll", notches)

    # ------------------------------------------------------------------
    # USB storage
    # ------------------------------------------------------------------

    def storage_insert(self, image: DiskImage, mode: str, writable: bool) -> dict:
        # A real KVM would upload the image unless it had it already.  This
        # one never reads it, so a pushed image's contents are not sent;
        # a local one must at least exist, or asking its size fails.
        self.images[image.name] = image.size
        return self.storage_insert_stored(image.name, mode, writable)

    def storage_insert_stored(self, name: str, mode: str, writable: bool) -> dict:
        stored_image(self.storage_list(), name)  # raises InvalidRequest if it is not there
        self._log("insert", name, mode, "writable" if writable else "read-only")
        self.drive = {"inserted": True, "image": name, "mode": mode, "writable": writable}
        return self.storage_status()

    def storage_eject(self) -> None:
        if self.drive["inserted"]:
            self._log("eject", self.drive["image"])
        self.drive = {"inserted": False, "image": None, "mode": "stick", "writable": False}

    def storage_status(self) -> dict:
        return dict(self.drive)

    def storage_list(self) -> list[dict]:
        return [{"name": name, "size": size, "partial": False,
                 "inserted": name == self.drive["image"]} for name, size in self.images.items()]

    def storage_delete(self, image: DiskImage) -> dict:
        return self.storage_delete_stored(image.name)

    def storage_delete_stored(self, name: str) -> dict:
        if name not in self.images:
            return {"deleted": False}
        if self.drive["image"] == name:
            self.storage_eject()
        self._log("delete", name)
        del self.images[name]
        return {"deleted": True}


def _describe_drive(drive: dict) -> str:
    if not drive["inserted"]:
        return "empty"
    return "%s as a %s%s" % (drive["image"], drive["mode"],
                             ", writable" if drive["writable"] else "")


def _forget(held: list[str], name: str) -> None:
    if name in held:
        held.remove(name)
