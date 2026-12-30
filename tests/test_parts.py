# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import textwrap

import pytest

from koidaemon import commands, config
from koidaemon.backends.base import Backend
from koidaemon.backends.dummy import DummyBackend
from koidaemon.backends.parts import PARTS, PartsBackend
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError, ConfigError
from koidaemon.uploads import LocalImage

from fakes import RecordingBackend
from test_backend_base import CAPABILITY_METHODS


def load(tmp_path, text):
    path = tmp_path / "koid.toml"
    path.write_text(textwrap.dedent(text))
    return config.load(path).targets


STORAGE = PARTS["storage"]


def make(capabilities=commands.ALL_CAPABILITIES, storage=STORAGE):
    """A target of two recording backends."""
    return PartsBackend("board", RecordingBackend("board", capabilities, resource="main"),
                        {"storage": RecordingBackend("board", storage, resource="storage")})


def commands_of(backend):
    return [call[0] for call in backend.calls]


def test_a_table_replaces_storage(tmp_path):
    board = load(tmp_path, """
        [targets.board]
        backend = "dummy"

        [targets.board.storage]
        backend = "dummy"
        device = "drive"
    """)["board"]
    assert board.name == "dummy with dummy storage"
    assert [backend.resource for backend in board.backends] == ["dummy:board", "dummy:drive"]
    board.storage_insert(LocalImage(tmp_path / "koid.toml"), "stick", False)
    assert not board.main.drive["inserted"]
    assert board.storage.drive["image"] == "koid.toml"
    assert board.storage_status()["inserted"]
    assert board.holding
    board.release()
    assert not board.holding


def test_without_a_table_the_backend_is_used_as_it_is(tmp_path):
    board = load(tmp_path, '[targets.board]\nbackend = "dummy"\n')["board"]
    assert isinstance(board, DummyBackend)
    assert board.backends == (board,)


@pytest.mark.parametrize("call", [
    ("snapshot",), ("type_text", "x"), ("press", [[4]]), ("key_down", 4), ("key_up", 4),
    ("media_press", ["Power"]), ("mouse_move", 1, 2), ("mouse_click", "left", 1, None, None),
    ("mouse_down", "left"), ("mouse_up", "left"), ("mouse_scroll", 1), ("kvm_reset",),
])
def test_the_rest_goes_to_the_main_backend(call):
    board = make()
    getattr(board, call[0])(*call[1:])
    assert commands_of(board.main) == [call[0]]
    assert board.storage.calls == []


def test_storage_commands_go_to_the_storage():
    board = make()
    board.storage_eject()
    assert commands_of(board.storage) == ["storage_eject"]
    assert board.main.calls == []


def test_nothing_is_left_out():
    """A new capability's methods have to be passed on."""
    for method in {method for methods in CAPABILITY_METHODS.values() for method in methods}:
        assert getattr(PartsBackend, method) is not getattr(Backend, method), method


def test_capabilities():
    # Replaced whole: the storage has no CD drive, though main's does.
    board = make(storage={"storage.stick", "snapshot"})
    assert "storage.cdrom" in board.main.capabilities
    assert board.capabilities == set(commands.ALL_CAPABILITIES) - {"storage.cdrom"}
    description = board.describe()
    assert description["backend"] == "fake"
    assert description["capabilities"] == sorted(board.capabilities)
    assert description["storage"]["capabilities"] == ["storage.stick"]


def test_storage_can_be_added():
    board = make({"keyboard"}, {"storage.stick"})
    assert board.capabilities == {"keyboard", "storage.stick"}


def test_status_covers_both():
    board = make()
    board.storage.error = BackendError("no gadget")
    status = Daemon({"board": board}).handle({"command": "status", "target": "board"})["result"]
    assert status["online"] is True
    assert status["storage"] == {"online": False, "video": None, "error": "no gadget"}

    board.main.error = BackendError("no KVM")
    board.storage.error = None
    status = board.status()
    assert (status["online"], status["error"]) == (False, "no KVM")
    assert status["storage"]["online"] is True


class Held(RecordingBackend):
    holding = True

    def release(self):
        self._record("release")


def test_release_carries_on_past_a_failure():
    main = Held("board", {"keyboard"}, resource="main")
    storage = Held("board", STORAGE, resource="storage")
    main.error = BackendError("unplugged")
    with pytest.raises(BackendError, match="unplugged"):
        PartsBackend("board", main, {"storage": storage}).release()
    assert commands_of(storage) == ["release"]


def test_a_command_the_storage_cannot_do():
    reply = Daemon({"board": make(storage={"storage.stick"})}).handle({
        "command": "storage.insert", "target": "board",
        "args": {"image": "/a.iso", "mode": "cdrom"}})
    assert reply["error"]["message"] == \
        "board (fake with fake storage) cannot do storage.insert"


BOARD = """
[targets.board]
backend = "dummy"
"""


@pytest.mark.parametrize("text, message", [
    (BOARD + "[targets.board.storage]\ndevice = 'x'", "'board': storage needs a backend"),
    (BOARD + "[targets.board.storage]\nbackend = 'nanokvm-usb'\nserial = 'a'\nvideo = 'b'",
     "nanokvm-usb has no USB storage"),
    (BOARD + "[targets.board.storage]\nbackend = 'dummy'\ncolour = 1",
     "'board': storage: unknown settings colour"),
    (BOARD + "[targets.board.keyboard]\nbackend = 'dummy'", "unknown settings keyboard"),
    (BOARD + "[targets.board.storage]\nbackend = 'dummy'", "uses dummy:board twice"),
    (BOARD + "[targets.board.storage]\nbackend = 'dummy'\ndevice = 'drive'\n"
     "[targets.other]\nbackend = 'dummy'\ndevice = 'drive'",
     "'board' and 'other' both use dummy:drive"),
])
def test_mistakes(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, text)
