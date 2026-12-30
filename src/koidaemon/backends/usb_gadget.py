# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Backend for a USB port of koid's own machine, which Linux makes look
like a USB drive to a target plugged into it.

Configuration, usually as the storage of a target whose keyboard and
screen come from elsewhere (see koidaemon.backends.storage):

    [targets.board-a.storage]
    backend = "usb-gadget"
    udc = "a600000.usb"                         # optional; the USB device controller
    image_dir = "/var/lib/koidaemon/images"     # optional; for copies of images

koid-gadget makes the gadget as root, from the same configuration; see
koidaemon.gadget.  What is inserted is the kernel's to remember: koid asks
it every time, so a drive outlives a restart of koid.
"""

from __future__ import annotations

import errno
import logging
import os
import pathlib
import shutil

from koidaemon import commands, gadget
from koidaemon.backends.base import Backend, Settings
from koidaemon.errors import BackendError, InvalidRequest
from koidaemon.uploads import READ_CHUNK, DiskImage, LocalImage

LOG = logging.getLogger(__name__)

DEFAULT_IMAGE_DIR = "/var/lib/koidaemon/images"

# The kernel presents whole sectors, and at least one.
SECTOR = 512

# The kernel's name for an inserted file that has since been deleted ends
# with this.
DELETED = " (deleted)"


class USBGadgetBackend(Backend):
    name = "usb-gadget"
    capabilities = frozenset((commands.STORAGE_STICK,))
    # A cable has one other end.
    one_target = True

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.udc = settings.get_str("udc", None)
        self.image_dir = settings.get_path("image_dir", DEFAULT_IMAGE_DIR)
        settings.finish()

        self.gadget = gadget.Gadget(target, (gadget.STICK,), self.udc)

    @property
    def resource(self) -> str:
        return "usb-gadget:%s" % (self.udc or "default")

    def describe(self) -> dict:
        description = super().describe()
        if self.udc is not None:
            description["udc"] = self.udc
        return description

    @property
    def holding(self) -> bool:
        return self._inserted() is not None

    def release(self) -> None:
        if self._inserted() is not None:
            self.storage_eject()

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
            raise BackendError("cannot present %s: %s" % (path, _explain(error))) from error
        status = self.storage_status()
        if status["writable"] != writable:
            # The kernel falls back to read-only by itself if it cannot
            # write to the file.
            self.storage_eject()
            raise BackendError("the kernel would not present %s writable" % path)
        LOG.info("%s: presenting %s%s", self.target, path, ", writable" if writable else "")
        return status


def _explain(error: OSError) -> str:
    if error.errno in (errno.EACCES, errno.EPERM):
        return ("permission denied (does koid-gadget run for the user koid runs as, and "
                "can that user read the image?)")
    return error.strerror
