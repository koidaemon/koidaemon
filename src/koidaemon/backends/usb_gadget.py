# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Backend for a USB port of koid's own machine, which Linux makes look
like a USB keyboard, mouse and drive to a target plugged into it.

Configuration:

    [targets.board-a]
    backend = "usb-gadget"
    udc = "a600000.usb"                         # optional; the USB device controller
    image_dir = "/var/lib/koidaemon/images"     # optional; for copies of images
    timeout = 5                                 # optional; seconds
    width = 1920                                # optional; the size of the screen
    height = 1080                               #   that mouse positions are in
    mouse = "absolute"                          # optional; or "relative"
    mouse_step = 16                             # optional; pixels per relative report

As the storage of a target with another backend, it is only a drive, and
only takes the first two settings (see koidaemon.backends.parts):

    [targets.board-b.storage]
    backend = "usb-gadget"

A video table gives the target a picture, whose size then takes the place
of width and height (see koidaemon.backends.v4l2).

koid-gadget makes the gadget as root, from the same configuration; see
koidaemon.gadget.  What is inserted is the kernel's to remember: koid asks
it every time, so a drive outlives a restart of koid.
"""

from __future__ import annotations

import errno
import logging
import os
import pathlib
import select
import shutil

from koidaemon import commands, gadget
from koidaemon.backends.base import Backend, Settings
from koidaemon.backends.reports import ReportKeyboard, ReportMouse
from koidaemon.errors import BackendError, ConfigError, InvalidRequest
from koidaemon.uploads import READ_CHUNK, DiskImage, LocalImage

LOG = logging.getLogger(__name__)

DEFAULT_IMAGE_DIR = "/var/lib/koidaemon/images"

# How long release waits for the target to take a report, at most: it is
# often sent once the target has been switched off.  Firmware that reads its
# keyboard slowly was seen to take 100 ms.
RELEASE_TIMEOUT = 1.0

# The kernel presents whole sectors, and at least one.
SECTOR = 512

# The kernel's name for an inserted file that has since been deleted ends
# with this.
DELETED = " (deleted)"


class USBGadgetBackend(ReportKeyboard, ReportMouse, Backend):
    name = "usb-gadget"
    device_name = "a USB keyboard"
    mouse_max = gadget.MOUSE_MAX
    capabilities = frozenset((commands.KEYBOARD, commands.MOUSE, commands.STORAGE_STICK))
    # A cable has one other end.
    one_target = True

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        # The target is only to see the devices koid uses: one with a
        # keyboard and mouse from another backend does not need a second.
        self.capabilities = self.capabilities & settings.wanted
        self.udc = settings.get_str("udc", None)
        functions: list[str] = []
        if commands.KEYBOARD in self.capabilities:
            self._take_input_settings(settings)
            functions += (gadget.KEYBOARD, gadget.MICE[self.mouse_mode])
        if commands.STORAGE_STICK in self.capabilities:
            self.image_dir = settings.get_path("image_dir", DEFAULT_IMAGE_DIR)
            functions.append(gadget.STICK)
        settings.finish()

        self.gadget = gadget.Gadget(target, tuple(functions), self.udc)

    def _take_input_settings(self, settings: Settings) -> None:
        self.timeout = settings.get_float("timeout", 5.0)
        # How long to wait for the target now: less during release.
        self._patience = self.timeout
        if settings.picture_size is not None:
            self.width, self.height = settings.picture_size
        else:
            # There is no picture to take the size from.
            self.width = settings.get_int("width", 1920)
            self.height = settings.get_int("height", 1080)
        self._take_mouse_settings(settings)
        if self.width < 1 or self.height < 1:
            raise ConfigError("%s: width and height must be positive" % settings.where)
        if self.timeout <= 0:
            raise ConfigError("%s: timeout must be more than 0" % settings.where)

    @property
    def resource(self) -> str:
        return "usb-gadget:%s" % (self.udc or "default")

    def describe(self) -> dict:
        description = super().describe()
        if self.udc is not None:
            description["udc"] = self.udc
        if commands.MOUSE in self.capabilities:
            description.update(mouse=self.mouse_mode, width=self.width, height=self.height)
        return description

    @property
    def holding(self) -> bool:
        return bool(self._modifiers or self._keys or self._buttons
                    or self._inserted() is not None)

    def release(self) -> None:
        if self._modifiers or self._keys:
            self._modifiers = 0
            self._keys = []
            self._let_go(self._send_held_keys)
        if self._buttons:
            self._buttons = 0
            self._let_go(self._send_mouse)
        if self._inserted() is not None:
            self.storage_eject()

    def _let_go(self, send) -> None:
        """Send a report with nothing held.  A target that is not
        listening, perhaps switched off, has nothing held any more, so
        that is no failure."""
        self._patience = min(self.timeout, RELEASE_TIMEOUT)
        try:
            send()
        except BackendError as error:
            LOG.info("%s: did not let go of keys or buttons: %s", self.target, error)
        finally:
            self._patience = self.timeout

    def status(self) -> dict:
        state = self.gadget.state()
        return {
            # A gadget stays bound to a controller that has gone, as it
            # does while the port is switched to being a host.
            "online": state is not None,
            "video": None,
            # Not "connected": it can still say "configured" after the
            # target has lost power.
            "usb_state": state,
        }

    # ------------------------------------------------------------------
    # Keyboard and mouse
    # ------------------------------------------------------------------

    def _write_keys(self, report: bytes) -> None:
        try:
            self._send_report(gadget.KEYBOARD, report)
        except BackendError:
            self._modifiers = 0
            self._keys = []
            raise

    def _write_absolute(self, buttons: int, x: int, y: int, wheel: int) -> None:
        self._write_mouse(bytes([buttons]) + x.to_bytes(2, "little") + y.to_bytes(2, "little")
                          + bytes([wheel & 0xFF]))

    def _write_relative(self, buttons: int, dx: int, dy: int, wheel: int) -> None:
        self._write_mouse(bytes([buttons, dx & 0xFF, dy & 0xFF, wheel & 0xFF]))

    def _write_mouse(self, report: bytes) -> None:
        try:
            self._send_report(gadget.MICE[self.mouse_mode], report)
        except BackendError:
            self._buttons = 0
            raise

    def _send_report(self, function: str, report: bytes) -> None:
        """Send a report, and wait until the target has collected it.

        The kernel holds one report until the target asks for it, which
        sets the pace: firmware may take 100 ms, and a target that is off
        never does.  Forgetting what is held after a failure is right for
        such a target: once it has found the keyboard again it takes no
        key to be down."""
        if self.gadget.state() is None:
            raise BackendError("the USB gadget of %s is not connected: is the target off?"
                               % self.target)
        path = self.gadget.device(function)
        try:
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as error:
            raise BackendError("cannot open %s: %s" % (path, _explain(error))) from error
        try:
            self._wait_until_collected(fd)
            os.write(fd, report)
            self._wait_until_collected(fd)
        except OSError as error:
            raise BackendError("the target is not listening to its USB keyboard and mouse: %s"
                               % error.strerror) from error
        finally:
            os.close(fd)

    def _wait_until_collected(self, fd: int) -> None:
        poll = select.poll()
        poll.register(fd, select.POLLOUT)
        if not poll.poll(self._patience * 1000):
            raise BackendError("the target took nothing from its USB keyboard and mouse for "
                               "%g seconds: is it off, asleep or still starting?" % self._patience)

    # ------------------------------------------------------------------
    # USB storage
    # ------------------------------------------------------------------

    def _lun(self) -> pathlib.Path:
        return self.gadget.function(gadget.STICK) / "lun.0"

    def _inserted(self) -> str | None:
        """The path of the image the kernel is presenting, if any."""
        try:
            return gadget.read(self._lun() / "file") or None
        except (OSError, BackendError):
            # No gadget, so no image.
            return None

    def storage_status(self) -> dict:
        lun = self._lun()
        path = self._inserted()
        if path is None:
            return {"inserted": False, "image": None, "mode": "stick", "writable": False}
        return {
            "inserted": True,
            "image": os.path.basename(path.removesuffix(DELETED)),
            "mode": "stick",
            "writable": gadget.read(lun / "ro") == "0",
        }

    def storage_eject(self) -> None:
        # Writing nothing to file would eject politely, but the kernel
        # refuses that for as long as the target has the drive locked,
        # which it still is after the target has been switched off.
        try:
            gadget.write(self._lun() / "forced_eject", "1")
        except OSError as error:
            raise BackendError("cannot eject the USB drive: %s" % _explain(error)) from error

    def storage_insert(self, image: DiskImage, mode: str, writable: bool) -> dict:
        self._lun()
        if image.size < SECTOR:
            raise InvalidRequest("%s is too small to be a disk" % image.name)
        if isinstance(image, LocalImage):
            if not image.path.is_file():
                raise InvalidRequest("%s is not a file" % image.path)
            image.open().close()    # raises BackendError if koid may not read it
        self.storage_eject()

        if isinstance(image, LocalImage) and not writable:
            return self._present(image.path.resolve(), writable)
        # A copy, as a pushed image is nowhere yet, and the target's writes
        # are not to end up in the client's file.  The kernel keeps the
        # copy open, so it can be deleted at once: its space is then freed
        # when it is ejected, whatever happens to koid until then.
        directory = self.image_dir / (gadget.PREFIX + self.target)
        try:
            return self._present(self._copy(image, directory), writable)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def _copy(self, image: DiskImage, directory: pathlib.Path) -> pathlib.Path:
        path = directory / image.name
        try:
            # One that a koid which was killed left behind.
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(parents=True, mode=0o700)
            free = shutil.disk_usage(directory).free
            if free < image.size:
                raise BackendError("%s needs %d MiB in %s, which has %d MiB free"
                                   % (image.name, image.size >> 20, self.image_dir, free >> 20))
        except OSError as error:
            raise BackendError("cannot use %s for images: %s"
                               % (self.image_dir, error.strerror)) from error
        source = image.open()
        try:
            with open(path, "xb") as copy:
                while chunk := source.read(READ_CHUNK):
                    copy.write(chunk)
        except OSError as error:
            raise BackendError("cannot copy %s to %s: %s"
                               % (image.name, self.image_dir, error.strerror or error)) from error
        finally:
            if isinstance(image, LocalImage):
                source.close()
        return path

    def _present(self, path: pathlib.Path, writable: bool) -> dict:
        lun = self._lun()
        try:
            gadget.write(lun / "ro", "0" if writable else "1")
            gadget.write(lun / "file", str(path))
        except OSError as error:
            raise BackendError("cannot present %s: %s" % (
                path, _explain(error, ", and can that user read the image"))) from error
        status = self.storage_status()
        if status["writable"] != writable:
            # The kernel falls back to read-only by itself if it cannot
            # write to the file.
            self.storage_eject()
            raise BackendError("the kernel would not present %s writable" % path)
        LOG.info("%s: presenting %s%s", self.target, path, ", writable" if writable else "")
        return status


def _explain(error: OSError, also: str = "") -> str:
    """What went wrong, and what to look at if it is a permission."""
    if error.errno in (errno.EACCES, errno.EPERM):
        return "permission denied (does koid-gadget run for the user koid runs as%s?)" % also
    return error.strerror
