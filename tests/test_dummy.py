# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

import base64
import io
import pathlib

import pytest
from PIL import Image

from koidaemon import keys
from koidaemon.backends.base import Settings
from koidaemon.backends.dummy import DummyBackend
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError, ConfigError, InvalidRequest
from koidaemon.uploads import LocalImage, PushedImage


def dummy(target="dummy-a", **values):
    return DummyBackend(target, Settings(target, values, pathlib.Path("/")))


def request(command, target="dummy-a", **args):
    return {"command": command, "target": target, "args": args}


def test_settings():
    backend = dummy(width=640, height=480, device="desk")
    assert backend.status() == {"online": True, "video": {"width": 640, "height": 480}}
    assert backend.resource == "dummy:desk"
    assert backend.describe()["device"] == "desk"


@pytest.mark.parametrize("values, message", [
    ({"width": 0}, "width and height"),
    ({"colour": "red"}, "unknown settings colour"),
])
def test_bad_settings(values, message):
    with pytest.raises(ConfigError, match=message):
        dummy(**values)


def test_each_target_has_its_own_device_unless_told():
    assert dummy("a").resource != dummy("b").resource
    assert dummy("a", device="d").resource == dummy("b", device="d").resource


def test_keys_and_buttons_are_held_until_released():
    backend = dummy()
    backend.key_down(keys.LEFT_SHIFT)
    backend.mouse_down("left")
    assert backend.holding
    backend.key_up(keys.LEFT_SHIFT)
    backend.mouse_click("left", 1, None, None)
    assert not backend.holding


def test_release_lets_go_of_everything(tmp_path):
    image = tmp_path / "disk.img"
    image.write_bytes(b"x")
    backend = dummy()
    backend.key_down(keys.LEFT_CTRL)
    backend.mouse_down("right")
    backend.storage_insert(LocalImage(image), "stick", True)
    assert backend.holding
    backend.release()
    assert not backend.holding
    assert backend.storage_status()["inserted"] is False


def test_storage(tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(b"x")
    backend = dummy()
    status = backend.storage_insert(LocalImage(image), "cdrom", False)
    assert status == {"inserted": True, "image": "installer.iso", "mode": "cdrom",
                      "writable": False}
    assert backend.storage_status() == status
    backend.storage_eject()
    assert backend.storage_status()["inserted"] is False


def test_list(tmp_path):
    backend = dummy()
    assert backend.storage_list() == []
    for name in ("a.iso", "b.img"):
        (tmp_path / name).write_bytes(b"xyz")
        backend.storage_insert(LocalImage(tmp_path / name), "stick", False)
    assert backend.storage_list() == [
        {"name": "a.iso", "size": 3, "partial": False, "inserted": False},
        {"name": "b.img", "size": 3, "partial": False, "inserted": True},
    ]


def test_delete(tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(b"x")
    backend = dummy()
    assert backend.storage_delete(LocalImage(image)) == {"deleted": False}
    backend.storage_insert(LocalImage(image), "cdrom", False)
    assert backend.storage_delete(LocalImage(image)) == {"deleted": True}
    assert backend.storage_status()["inserted"] is False
    assert not backend.holding
    assert backend.storage_delete(LocalImage(image)) == {"deleted": False}


def test_insert_by_stored_name(tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(b"x")
    backend = dummy()
    backend.storage_insert(LocalImage(image), "stick", False)
    backend.storage_eject()
    image.unlink()
    status = backend.storage_insert_stored("installer.iso", "cdrom", False)
    assert status == {"inserted": True, "image": "installer.iso", "mode": "cdrom",
                      "writable": False}
    with pytest.raises(InvalidRequest, match="no image called other.iso"):
        backend.storage_insert_stored("other.iso", "cdrom", False)
    assert backend.storage_status() == status


def test_delete_by_stored_name(tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(b"x")
    backend = dummy()
    backend.storage_insert(LocalImage(image), "cdrom", False)
    assert backend.storage_delete_stored("other.iso") == {"deleted": False}
    assert backend.storage_delete_stored("installer.iso") == {"deleted": True}
    assert backend.storage_list() == []
    assert backend.storage_status()["inserted"] is False


def test_a_missing_image_is_refused(tmp_path):
    with pytest.raises(BackendError, match="cannot read"):
        dummy().storage_insert(LocalImage(tmp_path / "missing.img"), "stick", False)


def test_a_pushed_image_is_never_asked_for():
    def receive(size):
        raise AssertionError("asked for the contents")

    image = PushedImage("disk.img", 10, "0" * 64, receive)
    assert dummy().storage_insert(image, "stick", False)["image"] == "disk.img"


def test_the_pointer_stays_on_the_screen():
    backend = dummy(width=100, height=50)
    backend.mouse_move(500, 10)
    assert backend.pointer == (99, 10)


def test_snapshot_is_the_screen_size():
    backend = dummy(width=320, height=200)
    backend.type_text("root\n")
    snapshot = backend.snapshot()
    assert (snapshot.format, snapshot.width, snapshot.height) == ("png", 320, 200)
    assert Image.open(io.BytesIO(snapshot.data)).size == (320, 200)


def test_through_the_daemon():
    daemon = Daemon({"dummy-a": dummy()})
    assert daemon.handle(request("keyboard.type", text="hello"))["ok"]
    assert daemon.handle(request("keyboard.press", keys=["ctrl+alt+delete"]))["ok"]
    reply = daemon.handle(request("snapshot"))
    assert reply["ok"]
    assert base64.b64decode(reply["result"]["data"]).startswith(b"\x89PNG")


def test_targets_on_one_device_take_turns():
    targets = {"dummy-a": dummy("dummy-a", device="desk"),
               "dummy-b": dummy("dummy-b", device="desk")}
    daemon = Daemon(targets, queue_timeout=0.1)
    assert daemon.handle(request("keyboard.down", key="shift"))["ok"]
    reply = daemon.handle(request("keyboard.type", "dummy-b", text="x"))
    assert reply["error"]["code"] == "busy"
    assert daemon.handle(request("release"))["ok"]
    assert daemon.handle(request("keyboard.type", "dummy-b", text="x"))["ok"]
