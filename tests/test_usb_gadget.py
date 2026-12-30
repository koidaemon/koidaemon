# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import hashlib
import io
import os
import shutil

import pytest

from koidaemon import config
from koidaemon.backends.base import Settings
from koidaemon.backends.usb_gadget import USBGadgetBackend
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError, ConfigError, InvalidRequest
from koidaemon.uploads import LocalImage, PushedImage, UploadError

NOTHING = {"inserted": False, "image": None, "mode": "stick", "writable": False}


def make_backend(tmp_path, **settings):
    values = {"image_dir": "images", **settings}
    return USBGadgetBackend("board", Settings("board", values, tmp_path))


@pytest.fixture
def backend(tmp_path, configfs):
    backend = make_backend(tmp_path)
    backend.gadget.create(os.getuid())
    backend.gadget.bind()
    configfs.writes.clear()
    return backend


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(b"koid" * 1024)
    return LocalImage(path)


def pushed(data, name="pushed.img", digest=None):
    digest = digest or hashlib.sha256(data).hexdigest()
    return PushedImage(name, len(data), digest, lambda size: io.BytesIO(data))


def test_settings(tmp_path):
    backend = make_backend(tmp_path)
    assert backend.resource == "usb-gadget:default"
    assert backend.image_dir == tmp_path / "images"
    assert backend.describe() == {"backend": "usb-gadget", "capabilities": ["storage.stick"]}
    backend = make_backend(tmp_path, udc="a600000.usb")
    assert backend.resource == "usb-gadget:a600000.usb"
    assert backend.describe()["udc"] == "a600000.usb"


GADGET = 'backend = "usb-gadget"\n'


@pytest.mark.parametrize("text, message", [
    ("[targets.a]\n" + GADGET + "[targets.b]\n" + GADGET,
     "'a': usb-gadget needs udc, as targets 'a', 'b' all use"),
    # The default might be the one that the other names.
    ("[targets.a]\n" + GADGET + "udc = 'x'\n[targets.b]\n" + GADGET,
     "'b': usb-gadget needs udc"),
    ("[targets.a]\nbackend = 'dummy'\n[targets.a.storage]\n" + GADGET
     + "[targets.b]\n" + GADGET + "udc = 'x'", "'a': usb-gadget needs udc"),
    ("[targets.a]\n" + GADGET + "udc = 'x'\n[targets.b]\n" + GADGET + "udc = 'x'",
     "'a' and 'b' both use usb-gadget:x"),
    # Both would have the same name, whichever controllers they use.
    ("[targets.a]\n" + GADGET + "[targets.a.storage]\n" + GADGET + "udc = 'x'",
     "'a' uses usb-gadget twice"),
    ("[targets.a]\n" + GADGET + "udc = 'x'\n[targets.a.storage]\n" + GADGET + "udc = 'y'",
     "'a' uses usb-gadget twice"),
])
def test_gadgets_in_each_others_way(tmp_path, text, message):
    path = tmp_path / "koid.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=message):
        config.load(path)


def test_a_gadget_on_each_controller(tmp_path):
    path = tmp_path / "koid.toml"
    path.write_text("[targets.a]\n" + GADGET + "udc = 'x'\n[targets.b]\nbackend = 'dummy'\n"
                    "[targets.b.storage]\n" + GADGET + "udc = 'y'")
    assert list(config.load(path).targets) == ["a", "b"]


def test_status(tmp_path, configfs, backend):
    assert backend.status() == {"online": True, "video": None, "usb_state": "not attached"}
    configfs.write(backend.gadget.path / "UDC", "")
    assert backend.status() == {"online": False, "video": None, "usb_state": None}


def test_status_while_the_port_is_a_host(configfs, backend):
    # The controller goes, but the gadget still says it is bound to it.
    shutil.rmtree(configfs.controllers / backend.gadget.controller)
    assert backend.gadget.controller is not None
    assert backend.status() == {"online": False, "video": None, "usb_state": None}


def test_without_koid_gadget(tmp_path, configfs, image):
    backend = make_backend(tmp_path)
    assert not backend.holding
    for call in (backend.status, backend.storage_status, backend.storage_eject,
                 lambda: backend.storage_insert(image, "stick", False)):
        with pytest.raises(BackendError, match="is koid-gadget running"):
            call()


def test_a_local_image_is_presented_in_place(tmp_path, configfs, backend, image):
    assert backend.storage_status() == NOTHING
    assert not backend.holding
    status = backend.storage_insert(image, "stick", False)
    assert status == {"inserted": True, "image": "disk.img", "mode": "stick", "writable": False}
    lun = "functions/mass_storage.stick/lun.0/"
    assert configfs.writes == [
        (lun + "forced_eject", b"1\n"), (lun + "ro", b"1\n"),
        (lun + "file", b"%s\n" % str(image.path).encode())]
    assert backend.holding
    assert not (tmp_path / "images").exists()

    # As after a restart of koid.
    assert make_backend(tmp_path).storage_status() == status
    backend.release()
    assert backend.storage_status() == NOTHING
    assert image.path.exists()


def test_a_writable_image_is_a_copy(tmp_path, configfs, backend, image):
    status = backend.storage_insert(image, "stick", True)
    assert status == {"inserted": True, "image": "disk.img", "mode": "stick", "writable": True}
    presented = configfs.writes[-1][1].strip().decode()
    assert presented == str(tmp_path / "images/koid-board/disk.img")
    # Already deleted: the kernel has it open.
    assert os.listdir(tmp_path / "images") == []


def test_a_pushed_image(tmp_path, configfs, backend, monkeypatch):
    seen = []
    write = configfs.write

    def look(path, value):
        if path.name == "file":
            seen.append(open(value.strip(), "rb").read())
        write(path, value)

    monkeypatch.setattr("koidaemon.gadget.write", look)
    data = os.urandom(3 << 20)
    status = backend.storage_insert(pushed(data), "stick", False)
    assert status["image"] == "pushed.img"
    assert not status["writable"]
    assert seen == [data]
    assert os.listdir(tmp_path / "images") == []


def test_a_pushed_image_that_arrives_wrong(tmp_path, configfs, backend, image):
    backend.storage_insert(image, "stick", False)
    with pytest.raises(UploadError):
        backend.storage_insert(pushed(b"x" * 1024, digest="0" * 64), "stick", False)
    assert backend.storage_status() == NOTHING
    assert os.listdir(tmp_path / "images") == []


def test_a_copy_left_behind_is_deleted(tmp_path, configfs, backend, image):
    left = tmp_path / "images/koid-board"
    left.mkdir(parents=True)
    (left / "half.img").write_bytes(b"x")
    backend.storage_insert(image, "stick", True)
    assert os.listdir(tmp_path / "images") == []


def test_no_room_for_a_copy(tmp_path, configfs, backend, image, monkeypatch):
    usage = type("usage", (), {"free": 100})
    monkeypatch.setattr("koidaemon.backends.usb_gadget.shutil.disk_usage", lambda path: usage)
    with pytest.raises(BackendError, match="needs 0 MiB in .*images, which has 0 MiB free"):
        backend.storage_insert(image, "stick", True)


def test_an_image_the_kernel_makes_read_only(configfs, backend, image):
    configfs.unwritable = True
    with pytest.raises(BackendError, match="would not present .* writable"):
        backend.storage_insert(image, "stick", True)
    assert backend.storage_status() == NOTHING


@pytest.mark.parametrize("make, error, message", [
    (lambda path: path.write_bytes(b"x"), InvalidRequest, "too small to be a disk"),
    (lambda path: path.mkdir(), (InvalidRequest, BackendError), "not a file|too small"),
    (lambda path: None, BackendError, "cannot read"),
])
def test_a_bad_image_leaves_the_old_one_in(tmp_path, configfs, backend, image, make, error,
                                           message):
    backend.storage_insert(image, "stick", False)
    make(tmp_path / "bad.img")
    with pytest.raises(error, match=message):
        backend.storage_insert(LocalImage(tmp_path / "bad.img"), "stick", False)
    assert backend.storage_status()["image"] == "disk.img"


def test_errors_say_what_to_check(configfs, backend, image, monkeypatch):
    def refuse(path, value):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("koidaemon.gadget.write", refuse)
    with pytest.raises(BackendError, match="does koid-gadget run for the user"):
        backend.storage_eject()


def test_through_the_daemon(tmp_path, configfs, image):
    path = tmp_path / "koid.toml"
    path.write_text('[targets.board]\nbackend = "dummy"\n'
                    '[targets.board.storage]\nbackend = "usb-gadget"\n')
    board = config.load(path).targets["board"]
    board.storage.gadget.create(os.getuid())
    daemon = Daemon({"board": board})

    def run(command, **args):
        return daemon.handle({"command": command, "target": "board", "args": args})

    assert run("storage.insert", image=str(image.path))["result"]["inserted"]
    assert run("storage.insert", image=str(image.path), mode="cdrom")["error"]["code"] \
        == "unsupported"
    assert run("release") == {"ok": True, "result": {}}
    assert run("storage.status")["result"] == NOTHING
    status = run("status")["result"]
    assert status["online"] is True
    assert status["storage"]["online"] is False
