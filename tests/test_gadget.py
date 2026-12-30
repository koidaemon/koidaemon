# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""koidaemon.gadget, and the koid-gadget command."""

import errno
import getpass
import logging
import os
import shutil

import pytest

from koidaemon import gadget
from koidaemon.cli import koid_gadget_main
from koidaemon.errors import BackendError

from fake_configfs import UDC

CONFIG = """
[targets.board-a]
backend = "dummy"

[targets.board-a.storage]
backend = "usb-gadget"

[targets.board-b]
backend = "dummy"
"""


def koid_gadget(tmp_path, action, text=CONFIG):
    path = tmp_path / "koid.toml"
    path.write_text(text)
    return koid_gadget_main(["-c", str(path), "--user", getpass.getuser(), action])


def test_up_and_down(tmp_path, configfs):
    # Left by a target that is no longer there, and not koid's.
    gadget.Gadget("old", (gadget.STICK,)).create(os.getuid())
    (configfs.gadgets / "other").mkdir()

    assert koid_gadget(tmp_path, "up") == 0
    assert sorted(os.listdir(configfs.gadgets)) == ["koid-board-a", "other"]
    path = configfs.gadgets / "koid-board-a"
    assert (path / "strings/0x409/serialnumber").read_text() == "board-a\n"
    assert (path / "configs/c.1/mass_storage.stick/lun.0/ro").read_text() == "1\n"
    assert (path / "UDC").read_text() == "\n"

    assert koid_gadget(tmp_path, "down") == 0
    assert os.listdir(configfs.gadgets) == ["other"]
    assert koid_gadget(tmp_path, "down") == 0


def test_up_again_starts_afresh(tmp_path, configfs):
    koid_gadget(tmp_path, "up")
    board = gadget.Gadget("board-a", ())
    board.bind()
    assert koid_gadget(tmp_path, "up") == 0
    assert board.controller is None


def test_no_gadget_is_left_half_made(tmp_path, configfs, monkeypatch, capsys):
    def refuse(*args):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(gadget.os, "chown", refuse)
    assert koid_gadget(tmp_path, "up") == 1
    assert "cannot make the USB gadget of board-a" in capsys.readouterr().err
    assert os.listdir(configfs.gadgets) == []


def test_run_without_gadgets_returns(tmp_path, configfs):
    assert koid_gadget(tmp_path, "run", '[targets.a]\nbackend = "dummy"\n') == 0


def test_mistakes(tmp_path, configfs, capsys):
    path = tmp_path / "koid.toml"
    path.write_text(CONFIG)
    assert koid_gadget_main(["-c", str(path), "--user", "no-such-user", "up"]) == 1
    assert "no user no-such-user" in capsys.readouterr().err
    assert koid_gadget_main(["-c", str(tmp_path / "none"), "up"]) == 1


def test_a_kernel_without_gadgets(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gadget, "GADGETS", tmp_path / "none")
    monkeypatch.setattr(gadget.subprocess, "run", lambda *args, **kwargs: None)
    assert koid_gadget(tmp_path, "up") == 1
    assert "does this kernel have USB gadgets" in capsys.readouterr().err


def test_which_controller(configfs):
    board = gadget.Gadget("board", ())
    board.create(os.getuid())
    configfs.add_controller("b00000.usb")
    with pytest.raises(BackendError, match="set udc to one of a600000.usb, b00000.usb"):
        board.bind()
    board.udc = "b00000.usb"
    board.bind()
    assert board.controller == "b00000.usb"
    assert board.state() == "not attached"


def test_no_controller(configfs):
    (configfs.controllers / UDC / "state").unlink()
    (configfs.controllers / UDC).rmdir()
    board = gadget.Gadget("board", ())
    board.create(os.getuid())
    with pytest.raises(BackendError, match="has no USB device controller"):
        board.bind()


def test_binding_is_tried_until_it_works(configfs, caplog):
    caplog.set_level(logging.INFO)
    board = gadget.Gadget("board", ())
    board.create(os.getuid())
    binder = gadget.Binder([board], os.getuid())
    configfs.bind_error = errno.ETIMEDOUT
    binder.step()
    binder.step()
    # Said once, not every second.
    assert caplog.text.count("cannot bind its USB gadget yet") == 1
    configfs.bind_error = None
    binder.step()
    assert board.controller == UDC
    writes = len(configfs.writes)
    binder.step()
    assert len(configfs.writes) == writes
    # The controller went away and came back.
    configfs.write(board.path / "UDC", "")
    binder.step()
    assert board.controller == UDC


def test_the_devices_are_handed_over(configfs, monkeypatch):
    owners = []
    monkeypatch.setattr(gadget.os, "chown", lambda *args: owners.append(args))
    board = gadget.Gadget("board", (gadget.STICK, gadget.KEYBOARD))
    board.create(os.getuid())
    path = board.function(gadget.KEYBOARD)
    assert (path / "report_desc").read_bytes() == gadget.KEYBOARD_REPORT
    owners.clear()
    gadget.Binder([board], os.getuid()).step()
    assert owners == []
    gadget.Binder([board], 12345).step()
    assert owners == [(configfs.devices / "hidg0", 12345, -1)]


def test_no_devices_to_hand_over_while_the_port_is_a_host(configfs, caplog):
    board = gadget.Gadget("board", (gadget.KEYBOARD,))
    board.create(os.getuid())
    board.bind()
    # Its controller and devices go, but it stays bound.
    (configfs.devices / "hidg0").unlink()
    shutil.rmtree(configfs.controllers / UDC)
    gadget.Binder([board], os.getuid()).step()
    assert not caplog.records


def test_a_gadget_that_is_not_there(configfs):
    board = gadget.Gadget("board", (gadget.STICK,))
    with pytest.raises(BackendError, match="is koid-gadget running"):
        board.controller
    with pytest.raises(BackendError, match="is koid-gadget running"):
        board.function(gadget.STICK)
