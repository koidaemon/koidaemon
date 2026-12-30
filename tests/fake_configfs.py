# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Enough of configfs and /sys/class/udc, in ordinary directories, to make
gadgets in.  It behaves as Linux 7.3 was seen to."""

from __future__ import annotations

import errno
import os
import pathlib
import shutil

from koidaemon import gadget

ETOOSMALL = 525
UDC = "a600000.usb"


class FakeConfigfs:
    def __init__(self, directory: pathlib.Path) -> None:
        self.gadgets = directory / "usb_gadget"
        self.controllers = directory / "udc"
        self.numbers = directory / "char"
        self.devices = directory / "dev"
        self.gadgets.mkdir(parents=True)
        self.numbers.mkdir()
        self.devices.mkdir()
        self.add_controller(UDC)
        # Every write, as (path within the gadget, value).
        self.writes: list[tuple[str, bytes]] = []
        # Set to an errno to make binding fail with it.
        self.bind_error: int | None = None
        # Set to make the kernel find it cannot write to an image.
        self.unwritable = False

    def add_controller(self, name: str) -> None:
        (self.controllers / name).mkdir(parents=True)
        (self.controllers / name / "state").write_text("not attached\n")

    def write(self, path: pathlib.Path, value) -> None:
        if isinstance(value, str):
            value = value.encode() + b"\n"
        relative = path.relative_to(self.gadgets)
        if not path.parent.is_dir():
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        self.writes.append((str(pathlib.Path(*relative.parts[1:])), value))
        text = value.strip().decode("latin-1")
        lun = path.parent
        inserted = path.parent.name == "lun.0" and (lun / "file").exists() \
            and (lun / "file").read_text().strip()
        if path.name == "UDC":
            self._bind(path, text)
        elif path.name == "ro" and inserted:
            raise OSError(errno.EBUSY, "Device or resource busy")
        elif path.name == "forced_eject":
            (lun / "file").write_text("")
            return
        elif path.name == "file":
            self._insert(lun, text)
        path.write_bytes(value)

    def _bind(self, path: pathlib.Path, name: str) -> None:
        bound = path.exists() and path.read_text().strip()
        if not name:
            if not bound:
                raise OSError(errno.ENODEV, "No such device")
        elif self.bind_error is not None:
            raise OSError(self.bind_error, os.strerror(self.bind_error))
        elif not (self.controllers / name).is_dir():
            raise OSError(errno.ENODEV, "No such device")

    def _insert(self, lun: pathlib.Path, name: str) -> None:
        size = os.stat(name).st_size    # ENOENT if it is not there
        if size < 512:
            raise OSError(ETOOSMALL, "Unknown error 525")
        if self.unwritable:
            (lun / "ro").write_text("1\n")

    def read(self, path: pathlib.Path) -> str:
        text = path.read_text().strip()
        if path.name == "file" and text and not os.path.exists(text):
            text += " (deleted)"
        return text

    def remove_directory(self, path: pathlib.Path) -> None:
        # A real one refuses while a configuration links to a function.
        if path.parent.name == "functions":
            assert not list((path.parent.parent / "configs").glob("*/%s" % path.name))
        shutil.rmtree(path)

    def install(self, monkeypatch) -> None:
        """Have koidaemon.gadget use this instead of the machine's own."""
        monkeypatch.setattr(gadget, "GADGETS", self.gadgets)
        monkeypatch.setattr(gadget, "CONTROLLERS", self.controllers)
        monkeypatch.setattr(gadget, "CHARACTER_DEVICES", self.numbers)
        monkeypatch.setattr(gadget, "DEVICES", self.devices)
        for name in ("write", "read", "remove_directory"):
            monkeypatch.setattr(gadget, name, getattr(self, name))
        mkdir = os.mkdir

        def make(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            path = pathlib.Path(path)
            if self.gadgets in path.parents:
                self._made(path, mkdir)

        monkeypatch.setattr(os, "mkdir", make)

    def _made(self, path: pathlib.Path, mkdir) -> None:
        """Add what the kernel puts in a new directory."""
        if path.parent == self.gadgets:
            (path / "UDC").write_text("\n")
        elif path.parent.name == "functions" and path.name.startswith("mass_storage."):
            mkdir(path / "lun.0")
            for name, value in (("file", ""), ("ro", "0"), ("forced_eject", "")):
                (path / "lun.0" / name).write_text(value + "\n")
        elif path.parent.name == "functions" and path.name.startswith("hid."):
            # A pipe takes writes as the device does, and can be read back.
            minor = len(list(self.devices.iterdir()))
            os.mkfifo(self.devices / ("hidg%d" % minor))
            (self.numbers / ("240:%d" % minor)).symlink_to("../hidg/hidg%d" % minor)
            (path / "dev").write_text("240:%d\n" % minor)
