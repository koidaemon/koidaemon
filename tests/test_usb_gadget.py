# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import hashlib
import io
import os
import shutil

import pytest

from koidaemon import commands, config, gadget
from koidaemon.backends.base import Settings
from koidaemon.backends.parts import PARTS
from koidaemon.backends.usb_gadget import USBGadgetBackend
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError, ConfigError, InvalidRequest
from koidaemon.uploads import LocalImage, PushedImage, UploadError

STORAGE = PARTS["storage"]
NOTHING = {"inserted": False, "image": None, "mode": "stick", "writable": False}


def make_backend(tmp_path, wanted=STORAGE, **settings):
    """The backend as the storage of a target, unless more is wanted."""
    values = {"image_dir": "images", **settings}
    return USBGadgetBackend("board", Settings("board", values, tmp_path, wanted=wanted))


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


# ----------------------------------------------------------------------
# Keyboard and mouse
# ----------------------------------------------------------------------

class Reports:
    """What the target would read from its keyboard or mouse."""

    def __init__(self, backend, function, size):
        self.fd = os.open(backend.gadget.device(function), os.O_RDWR | os.O_NONBLOCK)
        self.size = size

    def read(self):
        reports = []
        while True:
            try:
                reports.append(os.read(self.fd, self.size))
            except BlockingIOError:
                return reports

    def stop_reading(self):
        """Leave no room for another report, as a target that is off."""
        while True:
            try:
                os.write(self.fd, bytes(self.size))
            except BlockingIOError:
                return


def make_whole(tmp_path, **settings):
    backend = make_backend(tmp_path, wanted=frozenset(commands.ALL_CAPABILITIES),
                           timeout=0.05, **settings)
    backend.gadget.create(os.getuid())
    backend.gadget.bind()
    return backend


@pytest.fixture
def whole(tmp_path, configfs):
    """A target whose keyboard, mouse and storage are all the gadget's."""
    return make_whole(tmp_path)


@pytest.fixture
def typed(whole):
    reports = Reports(whole, gadget.KEYBOARD, 8)
    yield reports
    os.close(reports.fd)


@pytest.fixture
def moved(whole):
    reports = Reports(whole, gadget.MICE["absolute"], 6)
    yield reports
    os.close(reports.fd)


def key(modifiers=0, *usages):
    return bytes([modifiers, 0, *usages] + [0] * (6 - len(usages)))


INPUT = ("hid.keyboard", "hid.mouse-absolute")
STICK = ("mass_storage.stick",)


@pytest.mark.parametrize("text, capabilities, functions", [
    ('[targets.a]\nbackend = "usb-gadget"', ["keyboard", "mouse", "storage.stick"],
     INPUT + STICK),
    # Never a second keyboard and mouse beside another backend's.
    ('[targets.a]\nbackend = "dummy"\n[targets.a.storage]\nbackend = "usb-gadget"',
     ["storage.stick"], STICK),
    # Nor an empty drive beside another backend's.
    ('[targets.a]\nbackend = "usb-gadget"\n[targets.a.storage]\nbackend = "dummy"',
     ["keyboard", "mouse"], INPUT),
])
def test_only_what_the_target_uses_is_made(tmp_path, text, capabilities, functions):
    path = tmp_path / "koid.toml"
    path.write_text(text)
    [backend] = [backend for backend in config.load(path).targets["a"].backends
                 if isinstance(backend, USBGadgetBackend)]
    assert sorted(backend.capabilities) == capabilities
    assert backend.gadget.functions == functions


@pytest.mark.parametrize("text, message", [
    # Settings that would do nothing.
    ("[targets.a]\nbackend = 'dummy'\n[targets.a.storage]\nbackend = 'usb-gadget'\n"
     "mouse = 'relative'\ntimeout = 5", "'a': storage: unknown settings mouse, timeout"),
    ("[targets.a]\nbackend = 'usb-gadget'\nimage_dir = 'x'\n"
     "[targets.a.storage]\nbackend = 'dummy'", "'a': unknown settings image_dir"),
    # Only storage can come from another backend.
    ("[targets.a]\nbackend = 'dummy'\n[targets.a.keyboard]\nbackend = 'usb-gadget'",
     "unknown settings keyboard"),
    ("[targets.a]\nbackend = 'dummy'\n[targets.a.mouse]\nbackend = 'usb-gadget'",
     "unknown settings mouse"),
    ("[targets.a]\nbackend = 'usb-gadget'\n[targets.a.mouse]\nbackend = 'dummy'",
     "mouse must be text"),
    ("[targets.a]\nbackend = 'usb-gadget'\nmouse = 'sideways'",
     "mouse must be absolute or relative"),
    ("[targets.a]\nbackend = 'usb-gadget'\nwidth = 0", "width and height must be positive"),
    ("[targets.a]\nbackend = 'usb-gadget'\ntimeout = 0", "timeout must be more than 0"),
])
def test_mistakes(tmp_path, text, message):
    path = tmp_path / "koid.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=message):
        config.load(path)


def test_typing(whole, typed):
    whole.type_text("aB")
    assert typed.read() == [key(0, 4), key(), key(2, 5), key()]
    assert not whole.holding


def test_holding_and_release(whole, typed, moved):
    whole.key_down(4)
    whole.mouse_down("left")
    assert whole.holding
    whole.release()
    assert not whole.holding
    assert typed.read() == [key(0, 4), key()]
    assert [report[0] for report in moved.read()] == [1, 0]


def test_absolute_mouse(whole, moved):
    whole.mouse_click("back", 1, 1919, 0)
    corner = b"\xff\x7f\x00\x00"
    assert moved.read() == [b"\x00" + corner + b"\x00", b"\x08" + corner + b"\x00",
                            b"\x00" + corner + b"\x00"]
    whole.mouse_scroll(-2)
    assert moved.read() == [b"\x00" + corner + b"\xfe"]


def test_positions_are_in_the_configured_size(tmp_path, configfs):
    backend = make_whole(tmp_path, width=1280, height=720)
    assert backend.describe()["width"] == 1280
    moved = Reports(backend, gadget.MICE["absolute"], 6)
    backend.mouse_move(1279, 719)
    assert moved.read() == [b"\x00\xff\x7f\xff\x7f\x00"]
    os.close(moved.fd)


def test_relative_mouse(tmp_path, configfs):
    backend = make_whole(tmp_path, mouse="relative")
    moved = Reports(backend, gadget.MICE["relative"], 4)
    backend.mouse_down("right")
    backend.mouse_move(20, 1)
    assert moved.read() == [b"\x02\x00\x00\x00", b"\x02\x10\x01\x00", b"\x02\x04\x00\x00"]
    assert backend.describe()["mouse"] == "relative"
    os.close(moved.fd)


def test_a_target_that_is_not_listening(whole, typed, moved):
    typed.stop_reading()
    with pytest.raises(BackendError, match="is it off, asleep or still starting"):
        whole.key_down(4)
    # It cannot think the key is down.
    assert not whole.holding


def test_release_after_the_target_was_switched_off(whole, typed, moved, image, monkeypatch):
    whole.key_down(4)
    whole.mouse_down("left")
    whole.storage_insert(image, "stick", False)
    typed.stop_reading()
    moved.stop_reading()
    # However patient it is with other commands.
    whole.timeout = whole._patience = 60
    monkeypatch.setattr("koidaemon.backends.usb_gadget.RELEASE_TIMEOUT", 0.05)
    whole.release()
    assert whole._patience == 60
    assert not whole.holding
    assert whole.storage_status() == NOTHING


def test_keys_before_the_gadget_is_connected(configfs, whole):
    configfs.write(whole.gadget.path / "UDC", "")
    with pytest.raises(BackendError, match="is not connected: is the target off"):
        whole.type_text("a")


def test_keys_while_the_port_is_a_host(configfs, whole):
    shutil.rmtree(configfs.controllers / whole.gadget.controller)
    with pytest.raises(BackendError, match="is not connected"):
        whole.type_text("a")
