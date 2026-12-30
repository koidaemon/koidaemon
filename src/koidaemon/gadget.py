# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""USB gadgets: making a USB port of koid's machine look like a USB device
to the machine plugged into it.

Linux does this with a USB device controller (UDC) and a gadget described
by directories in configfs.  Only root may make and bind gadgets, so that
is left to the koid-gadget command, which hands the few files that the
usb-gadget backend writes to the user koid runs as.  koid itself then needs
no privileges.

There is one gadget for each target that uses the backend, named after it,
with the functions it needs from the start: a USB device cannot gain one
without the target seeing it unplugged and plugged in again.
"""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess
import time

from koidaemon.errors import BackendError

LOG = logging.getLogger(__name__)

GADGETS = pathlib.Path("/sys/kernel/config/usb_gadget")
CONTROLLERS = pathlib.Path("/sys/class/udc")
# Every gadget koid-gadget makes is called this and its target's name.
PREFIX = "koid-"

# The Linux Foundation's IDs for a gadget with several functions.
VENDOR_ID = "0x1d6b"
PRODUCT_ID = "0x0104"
ENGLISH = "0x409"

# The functions, by their directory's name: the kernel's name for the kind
# of function, a dot, and a name of koid's.
STICK = "mass_storage.stick"

# What each function's files are set to when it is made.
ATTRIBUTES = {
    STICK: {
        # Removable, so that an image can come and go.  8 characters of
        # vendor and 16 of model, as the target sees the drive.
        "lun.0/removable": "1",
        "lun.0/ro": "1",
        "lun.0/inquiry_string": "koid    USB drive",
    },
}
# The files koid writes.
DELEGATED = {
    STICK: ("lun.0/file", "lun.0/ro", "lun.0/forced_eject"),
}

# How often koid-gadget looks whether each gadget is still bound.
BIND_INTERVAL = 1.0


def read(path: pathlib.Path) -> str:
    return path.read_text().strip()


def write(path: pathlib.Path, value: str | bytes) -> None:
    """Write a file of configfs, which takes its value in one write."""
    if isinstance(value, str):
        value = value.encode() + b"\n"
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, value)
    finally:
        os.close(fd)


def remove_directory(path: pathlib.Path) -> None:
    """Remove a configfs directory; the files in it go with it."""
    os.rmdir(path)


class Gadget:
    """One target's gadget."""

    def __init__(self, target: str, functions: tuple[str, ...], udc: str | None = None) -> None:
        self.target = target
        self.functions = functions
        self.udc = udc

    @property
    def path(self) -> pathlib.Path:
        return GADGETS / (PREFIX + self.target)

    def function(self, name: str) -> pathlib.Path:
        """A function's directory, checking that it is there."""
        path = self.path / "functions" / name
        if not path.is_dir():
            raise BackendError("the USB gadget of %s has not been set up for this: is "
                               "koid-gadget running, and was it restarted after koid's "
                               "configuration changed?" % self.target)
        return path

    # ------------------------------------------------------------------
    # As root
    # ------------------------------------------------------------------

    def create(self, uid: int) -> None:
        """Make the gadget, with the files koid writes owned by uid."""
        remove(self.path)
        self.path.mkdir()
        try:
            write(self.path / "idVendor", VENDOR_ID)
            write(self.path / "idProduct", PRODUCT_ID)
            strings = self.path / "strings" / ENGLISH
            strings.mkdir(parents=True)
            # Some firmware lists a USB drive by these three.
            write(strings / "manufacturer", "koid")
            write(strings / "product", "virtual USB")
            write(strings / "serialnumber", self.target)
            configuration = self.path / "configs" / "c.1"
            configuration.mkdir(parents=True)
            for name in self.functions:
                function = self.path / "functions" / name
                function.mkdir(parents=True)
                for attribute, value in ATTRIBUTES[name].items():
                    write(function / attribute, value)
                for attribute in DELEGATED.get(name, ()):
                    os.chown(function / attribute, uid, -1)
                os.symlink(function, configuration / name)
        except BaseException:
            remove(self.path)
            raise

    def bind(self) -> None:
        """Connect the gadget to its controller, and so to the target."""
        write(self.path / "UDC", self._controller())

    def _controller(self) -> str:
        if self.udc is not None:
            return self.udc
        names = controllers()
        if not names:
            raise BackendError("this machine has no USB device controller: does it have a "
                               "port that can be a device, and is it set to?")
        if len(names) > 1:
            raise BackendError("this machine has several USB device controllers: set udc to "
                               "one of %s" % ", ".join(names))
        return names[0]

    # ------------------------------------------------------------------
    # As anyone
    # ------------------------------------------------------------------

    @property
    def controller(self) -> str | None:
        """The controller the gadget is bound to, if it is."""
        try:
            return read(self.path / "UDC") or None
        except OSError as error:
            raise BackendError("the USB gadget of %s has not been set up: is koid-gadget "
                               "running?" % self.target) from error

    def state(self) -> str | None:
        """What the kernel says of the connection, such as "configured"."""
        controller = self.controller
        if controller is None:
            return None
        try:
            return read(CONTROLLERS / controller / "state")
        except OSError:
            return None


def controllers() -> list[str]:
    try:
        return sorted(os.listdir(CONTROLLERS))
    except OSError:
        return []


def remove(path: pathlib.Path) -> None:
    """Take a gadget down, if it is there."""
    if not path.is_dir():
        return
    try:
        write(path / "UDC", "")
    except OSError:
        # It was not bound.
        pass
    for configuration in (path / "configs").glob("*"):
        for link in configuration.iterdir():
            if link.is_symlink():
                link.unlink()
        for strings in (configuration / "strings").glob("*"):
            remove_directory(strings)
        remove_directory(configuration)
    for directory in [*(path / "functions").glob("*"), *(path / "strings").glob("*")]:
        remove_directory(directory)
    remove_directory(path)


def remove_all() -> None:
    """Take down every gadget koid-gadget has made, including those of
    targets no longer in the configuration."""
    for path in sorted(GADGETS.glob(PREFIX + "*")):
        remove(path)


def create_all(gadgets: list[Gadget], uid: int) -> None:
    if not GADGETS.is_dir():
        subprocess.run(["modprobe", "libcomposite"], check=False)
    if not GADGETS.is_dir():
        raise BackendError("%s does not exist: does this kernel have USB gadgets, and is "
                           "configfs mounted?" % GADGETS)
    remove_all()
    for gadget in gadgets:
        try:
            gadget.create(uid)
        except OSError as error:
            raise BackendError("cannot make the USB gadget of %s: %s"
                               % (gadget.target, error)) from error


class Binder:
    """Keeps gadgets bound to their controllers.

    Binding can fail for as long as the target is off: with nothing
    powering the port, the dwc3 controller of a Radxa Dragon Q8B does not
    come out of reset.  So it is tried again and again.  Once bound, a gadget
    stays bound while the target is switched off and on.
    """

    def __init__(self, gadgets: list[Gadget]) -> None:
        self.gadgets = gadgets
        self._problems: dict[str, str] = {}

    def step(self) -> None:
        for gadget in self.gadgets:
            try:
                if gadget.controller is None:
                    gadget.bind()
                    LOG.info("%s: bound its USB gadget to %s", gadget.target, gadget.controller)
                self._problems.pop(gadget.target, None)
            except (OSError, BackendError) as error:
                problem = error.strerror if isinstance(error, OSError) else str(error)
                if self._problems.get(gadget.target) != problem:
                    LOG.warning("%s: cannot bind its USB gadget yet: %s (is the target off?)",
                                gadget.target, problem)
                self._problems[gadget.target] = problem

    def run(self) -> None:
        while True:
            self.step()
            time.sleep(BIND_INTERVAL)
