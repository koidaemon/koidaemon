# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

import base64
import grp
import hashlib
import io
import json
import logging
import os
import pathlib
import socket
import stat
import threading
import time

import pytest

from koidaemon import __version__, commands, keys
from koidaemon import daemon as daemon_module
from koidaemon.backends.base import Snapshot
from koidaemon.client import Client
from koidaemon.daemon import MAX_REQUEST, Daemon, _SocketChannel, duration
from koidaemon.errors import (BackendError, Busy, InvalidRequest, KoiError, UnknownTarget,
                             Unsupported)
from koidaemon.mjpeg import FrameSource

from fakes import FAKE_PNG, RecordingBackend, short_socket_path


def request(command, target="board", **args):
    return {"command": command, "target": target, "args": args}


@pytest.fixture
def backend():
    return RecordingBackend()


@pytest.fixture
def daemon(backend):
    return Daemon({"board": backend})


@pytest.fixture
def served(daemon):
    """The daemon listening on a socket, and a client for it."""
    path = short_socket_path()
    daemon.listen(path)
    thread = threading.Thread(target=daemon.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield daemon, Client(path), path
    daemon.shutdown()
    daemon.close()


@pytest.mark.parametrize("command, args, call", [
    ("keyboard.type", {"text": "root\n"}, ("type_text", "root\n")),
    ("keyboard.press", {"keys": ["f2", "ctrl+c"]},
     ("press", [[0x3B], [keys.LEFT_CTRL, 0x06]])),
    ("keyboard.down", {"key": "shift"}, ("key_down", keys.LEFT_SHIFT)),
    ("keyboard.up", {"key": "shift"}, ("key_up", keys.LEFT_SHIFT)),
    ("keyboard.media", {"keys": ["audiovolumemute", "WakeUp"]},
     ("media_press", ["AudioVolumeMute", "WakeUp"])),
    ("mouse.move", {"x": 10, "y": 20}, ("mouse_move", 10, 20)),
    ("mouse.click", {"count": 2}, ("mouse_click", "left", 2, None, None)),
    ("mouse.click", {"button": "right", "x": 1, "y": 2}, ("mouse_click", "right", 1, 1, 2)),
    ("mouse.down", {}, ("mouse_down", "left")),
    ("mouse.up", {"button": "middle"}, ("mouse_up", "middle")),
    ("mouse.click", {"button": "back"}, ("mouse_click", "back", 1, None, None)),
    ("mouse.scroll", {"notches": -3}, ("mouse_scroll", -3)),
    ("storage.eject", {}, ("storage_eject",)),
    ("kvm.reset", {}, ("kvm_reset",)),
])
def test_commands_reach_the_backend(daemon, backend, command, args, call):
    assert daemon.handle(request(command, **args)) == {"ok": True, "result": {}}
    assert backend.calls == [call]


def test_upload_progress_over_the_socket(served, backend, tmp_path, monkeypatch):
    _daemon, client, _path = served

    def insert(image, mode, writable):
        for done in (0, 40, 41, 100):
            image.progress(done, 1000)
        return {"inserted": True}

    monkeypatch.setattr(backend, "storage_insert", insert)
    heard = []
    result = client.storage_insert("board", tmp_path / "disk.img",
                                   progress=lambda done, total: heard.append((done, total)))
    assert result == {"inserted": True}
    # 40 and 41 bytes are both 4 percent: only the first is passed on.
    assert heard == [(0, 1000), (40, 1000), (100, 1000)]


def test_an_upload_outlives_the_client_that_asked_for_progress(served, backend, tmp_path,
                                                               monkeypatch):
    _daemon, _client, path = served
    started, hung_up, finished = threading.Event(), threading.Event(), threading.Event()
    failures = []

    def insert(image, mode, writable):
        started.set()
        assert hung_up.wait(5)
        try:
            for done in (100, 500, 1000):
                image.progress(done, 1000)
        except Exception as error:
            failures.append(error)
        finished.set()
        return {"inserted": True}

    monkeypatch.setattr(backend, "storage_insert", insert)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        request = {"command": "storage.insert", "target": "board", "progress": True,
                   "args": {"image": str(tmp_path / "disk.img")}}
        connection.sendall(json.dumps(request).encode() + b"\n")
        assert started.wait(5)
    hung_up.set()
    assert finished.wait(5)
    assert failures == []


def test_a_client_that_has_gone_is_sent_no_more_progress():
    class Gone:
        writes = 0

        def write(self, data):
            self.writes += 1
            raise BrokenPipeError("gone")

    client = Gone()
    channel = _SocketChannel(None, client, None)
    channel.wants_progress = True
    for done in (100, 500, 1000):
        channel.send_progress(done, 1000)
    assert client.writes == 1


def test_a_client_that_has_gone_before_the_reply(daemon, backend, caplog):
    class Gone:
        def write(self, data):
            raise BrokenPipeError("gone")

    line = json.dumps(request("storage.eject")).encode() + b"\n"
    with caplog.at_level(logging.INFO):
        daemon._serve_connection(io.BytesIO(line), Gone())
    assert backend.calls == [("storage_eject",)]
    assert "the client went away before it got a reply" in caplog.text


def test_no_progress_unless_asked(served, backend, tmp_path, monkeypatch):
    _daemon, client, path = served

    def insert(image, mode, writable):
        image.progress(500, 1000)
        return {"inserted": True}

    monkeypatch.setattr(backend, "storage_insert", insert)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        request = {"command": "storage.insert", "target": "board",
                   "args": {"image": str(tmp_path / "disk.img")}}
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as replies:
            assert json.loads(replies.readline()) == {"ok": True,
                                                      "result": {"inserted": True}}


def test_a_button_the_mouse_lacks_is_unsupported(daemon, backend):
    backend.mouse_buttons = ("left", "right", "middle")
    reply = daemon.handle(request("mouse.click", button="forward"))
    assert not reply["ok"]
    assert reply["error"]["code"] == "unsupported"
    assert "forward" in reply["error"]["message"]
    assert backend.calls == []


def test_status_adds_capabilities(daemon):
    reply = daemon.handle(request("status"))
    assert reply["ok"]
    assert reply["result"]["online"] is True
    assert reply["result"]["capabilities"] == sorted(commands.ALL_CAPABILITIES)
    assert reply["result"]["mouse_buttons"] == list(commands.MOUSE_BUTTONS)


def test_snapshot_is_base64(daemon):
    result = daemon.handle(request("snapshot"))["result"]
    assert result["format"] == "png"
    assert (result["width"], result["height"]) == (64, 48)
    assert base64.b64decode(result["data"]) == FAKE_PNG


def test_snapshot_converted_to_jpeg(daemon):
    result = daemon.handle(request("snapshot", format="jpeg"))["result"]
    assert result["format"] == "jpeg"
    assert (result["width"], result["height"]) == (64, 48)
    assert base64.b64decode(result["data"]).startswith(b"\xff\xd8")


def test_snapshot_in_the_kvms_own_format(daemon, backend, monkeypatch):
    monkeypatch.setattr(backend, "snapshot", lambda: Snapshot("jpeg", b"as sent", 1, 1))
    result = daemon.handle(request("snapshot", format="native"))["result"]
    assert result["format"] == "jpeg"
    assert base64.b64decode(result["data"]) == b"as sent"


def test_snapshot_in_an_unknown_format(daemon):
    reply = daemon.handle(request("snapshot", format="gif"))
    assert reply["error"]["code"] == "invalid"


def test_storage_insert_and_status(daemon, backend):
    result = daemon.handle(request("storage.insert", image="/images/a.iso", mode="cdrom"))
    assert result["result"] == {"inserted": True, "image": "a.iso", "mode": "cdrom",
                                "writable": False}
    assert backend.calls == [("storage_insert", pathlib.Path("/images/a.iso"), "cdrom", False)]

    status = daemon.handle(request("storage.status"))["result"]
    assert status["inserted"] is False


def test_targets(daemon):
    reply = daemon.handle({"command": "targets"})
    assert reply["result"] == {"targets": {"board": {
        "backend": "fake", "capabilities": sorted(commands.ALL_CAPABILITIES),
    }}}


def test_info(daemon):
    reply = daemon.handle({"command": "info"})
    assert reply["result"] == {"version": __version__}


@pytest.mark.parametrize("bad_request, code, message", [
    ("not an object", "invalid", "object with a command"),
    ({"target": "board"}, "invalid", "object with a command"),
    ({"command": "status"}, "invalid", "status needs a target"),
    ({"command": "status", "target": "nobody"}, "unknown-target", "no target called 'nobody'"),
    ({"command": "status", "target": "board", "args": [1]}, "invalid", "args must be an object"),
    ({"command": "mouse.move", "target": "board", "args": {"x": 1}}, "invalid", "needs y"),
    ({"command": "dance", "target": "board"}, "invalid", "unknown command"),
])
def test_bad_requests(daemon, backend, bad_request, code, message):
    reply = daemon.handle(bad_request)
    assert reply["ok"] is False
    assert reply["error"]["code"] == code
    assert message in reply["error"]["message"]
    assert backend.calls == []


def test_missing_capability_is_refused_before_the_backend():
    backend = RecordingBackend(capabilities={commands.KEYBOARD, commands.STORAGE_STICK})
    daemon = Daemon({"board": backend})

    reply = daemon.handle(request("mouse.move", x=1, y=1))
    assert reply["error"]["code"] == "unsupported"
    assert reply["error"]["message"] == "board (fake) cannot do mouse.move"

    reply = daemon.handle(request("storage.insert", image="/a.iso", mode="cdrom"))
    assert reply["error"]["code"] == "unsupported"
    assert backend.calls == []


@pytest.mark.parametrize("error, code", [
    (Busy("try later"), "busy"),
    (BackendError("it broke"), "failed"),
    (Unsupported("no"), "unsupported"),
])
def test_backend_errors_are_replies(daemon, backend, error, code):
    backend.error = error
    reply = daemon.handle(request("keyboard.type", text="x"))
    assert reply == {"ok": False, "error": {"code": code, "message": str(error)}}


def test_unexpected_exceptions_do_not_escape(daemon, backend):
    backend.error = ZeroDivisionError("oops")
    reply = daemon.handle(request("keyboard.type", text="x"))
    assert reply["error"] == {"code": "failed", "message": "internal error: oops"}


class SlowBackend(RecordingBackend):
    """Records how many of its calls overlap."""

    running = 0
    most_at_once = 0
    lock = threading.Lock()

    def type_text(self, text):
        with SlowBackend.lock:
            SlowBackend.running += 1
            SlowBackend.most_at_once = max(SlowBackend.most_at_once, SlowBackend.running)
        time.sleep(0.05)
        with SlowBackend.lock:
            SlowBackend.running -= 1


def run_at_once(daemon, targets):
    threads = []
    for target in targets:
        thread = threading.Thread(target=daemon.handle,
                                  args=(request("keyboard.type", target, text="x"),))
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join()


def test_targets_on_one_kvm_never_overlap():
    SlowBackend.most_at_once = 0
    # Two ports of the same switch: one resource.
    daemon = Daemon({
        "port-1": SlowBackend("port-1", resource="switch"),
        "port-2": SlowBackend("port-2", resource="switch"),
    })
    run_at_once(daemon, ["port-1", "port-2", "port-1", "port-2"])
    assert SlowBackend.most_at_once == 1


def test_separate_kvms_run_in_parallel():
    SlowBackend.most_at_once = 0
    daemon = Daemon({
        "a": SlowBackend("a", resource="kvm-a"),
        "b": SlowBackend("b", resource="kvm-b"),
    })
    run_at_once(daemon, ["a", "b"])
    assert SlowBackend.most_at_once == 2


# ----------------------------------------------------------------------
# Over the socket
# ----------------------------------------------------------------------

def test_client_over_the_socket(served, backend):
    _daemon, client, _path = served
    assert client.call("keyboard.type", "board", text="hi") == {}
    assert backend.calls == [("type_text", "hi")]
    assert client.targets()["board"]["backend"] == "fake"
    assert client.snapshot("board").data == FAKE_PNG


def test_client_raises_matching_errors(served, backend):
    _daemon, client, _path = served
    with pytest.raises(UnknownTarget, match="nobody"):
        client.call("status", "nobody")
    backend.error = Busy("switch in use")
    with pytest.raises(Busy, match="switch in use"):
        client.call("keyboard.type", "board", text="x")


def test_several_requests_on_one_connection(served):
    _daemon, _client, path = served
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        replies = connection.makefile("rb")
        for _ in range(3):
            connection.sendall(json.dumps(request("status")).encode() + b"\n")
            assert json.loads(replies.readline())["ok"] is True
        connection.sendall(b"not json\n")
        assert json.loads(replies.readline())["error"]["message"] == "not JSON"


def test_oversized_request_is_refused(served):
    _daemon, _client, path = served
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        connection.sendall(b"x" * (MAX_REQUEST + 10) + b"\n")
        reply = json.loads(connection.makefile("rb").readline())
    assert reply["error"]["message"] == "request too large"


def test_socket_permissions(served):
    _daemon, _client, path = served
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o660


def test_socket_group(daemon):
    path = short_socket_path()
    group = grp.getgrgid(os.getgid()).gr_name
    daemon.listen(path, mode=0o600, group=group)
    try:
        assert os.stat(path).st_gid == os.getgid()
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    finally:
        daemon.close()


def test_a_stale_socket_is_replaced(daemon):
    path = short_socket_path()
    # A socket file nobody listens on, as left by a koid that crashed.
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(path))
    stale.close()

    daemon.listen(path)
    daemon.close()
    assert not path.exists()


def test_a_live_socket_is_not_taken_over(served, backend):
    _daemon, _client, path = served
    second = Daemon({"board": backend})
    with pytest.raises(KoiError, match="already running"):
        second.listen(path)


def test_a_daemon_that_hangs_up(tmp_path):
    path = short_socket_path()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(1)

    def hang_up():
        connection, _address = listener.accept()
        connection.close()

    thread = threading.Thread(target=hang_up)
    thread.start()
    try:
        with pytest.raises(KoiError, match="without replying"):
            Client(path).call("targets")
    finally:
        thread.join()
        listener.close()


def test_no_daemon(tmp_path):
    with pytest.raises(KoiError, match="cannot connect to koid"):
        Client(tmp_path / "nothing.sock").call("targets")


def test_socket_path_too_long(tmp_path):
    long_path = tmp_path / ("x" * 120) / "koid.sock"
    with pytest.raises(KoiError, match="cannot connect to koid at .*: AF_UNIX path too long"):
        Client(long_path).call("targets")


# ----------------------------------------------------------------------
# Pushed images
# ----------------------------------------------------------------------

def upload_request(contents: bytes, name: str = "disk.img", **args) -> dict:
    upload = {"name": name, "size": len(contents),
              "sha256": hashlib.sha256(contents).hexdigest()}
    return request("storage.insert", upload=upload, **args)


def test_a_pushed_image_without_a_way_to_receive_it(daemon, backend):
    # As over HTTP's /v1/command: the client is told to send it separately.
    reply = daemon.handle(upload_request(b"x" * 600))
    assert reply == {"ok": True, "send": 600}
    assert backend.calls == []


def test_client_pushes_an_image_over_the_socket(served, backend, tmp_path):
    _daemon, client, _path = served
    contents = bytes(range(256)) * 50
    image = tmp_path / "disk.img"
    image.write_bytes(contents)
    backend.read_size = 1000

    status = client.storage_insert("board", image, mode="stick", writable=True, push=True)

    assert status["image"] == "disk.img"
    assert backend.calls == [("storage_insert", ("pushed", "disk.img", contents), "stick", True)]


def test_an_image_the_kvm_has_is_not_sent(served, backend, tmp_path):
    _daemon, client, _path = served
    image = tmp_path / "disk.img"
    image.write_bytes(b"x" * 600)
    backend.has_image = True
    client.storage_insert("board", image, push=True)
    assert backend.calls == [("storage_insert", ("pushed", "disk.img", None), "stick", False)]


def test_client_sends_a_path_by_default(served, backend, tmp_path):
    _daemon, client, _path = served
    image = tmp_path / "disk.img"
    image.write_bytes(b"x" * 600)
    client.storage_insert("board", image)
    assert backend.calls == [("storage_insert", image, "stick", False)]


def push_raw(path: pathlib.Path, announced: bytes, sent: bytes, shut: bool = False):
    """Push sent while announcing announced; return the replies, and a
    status request's reply on the same connection afterwards (or None)."""
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(path))
        replies = connection.makefile("rb")
        connection.sendall(json.dumps(upload_request(announced)).encode() + b"\n")
        first = json.loads(replies.readline())
        connection.sendall(sent)
        if shut:
            connection.shutdown(socket.SHUT_WR)
        reply = json.loads(replies.readline())
        after = None
        if not shut:
            connection.sendall(json.dumps(request("status")).encode() + b"\n")
            line = replies.readline()
            after = json.loads(line) if line else None
    return first, reply, after


def test_an_image_that_does_not_match_its_digest(served, backend):
    _daemon, _client, path = served
    first, reply, after = push_raw(path, b"a" * 600, b"b" * 600)
    assert first == {"ok": True, "send": 600}
    assert reply["error"] == {"code": "failed", "message": "the image does not match its SHA-256"}
    # Every byte was read, so the connection carries on.
    assert after["ok"] is True


def test_an_image_that_ends_short(served, backend):
    _daemon, _client, path = served
    _first, reply, _after = push_raw(path, b"a" * 600, b"a" * 100, shut=True)
    assert reply["error"]["message"] == "the image ended 500 bytes short"


class GivesUpBackend(RecordingBackend):
    """Reads part of a pushed image, then fails, as a KVM might."""

    def storage_insert(self, image, mode, writable):
        image.open().read(100)
        raise BackendError("the KVM is full")


def test_the_rest_of_an_image_is_read_when_the_backend_fails():
    daemon = Daemon({"board": GivesUpBackend()})
    path = short_socket_path()
    daemon.listen(path)
    threading.Thread(target=daemon.serve_forever, args=(0.02,), daemon=True).start()
    try:
        contents = b"c" * 5000
        _first, reply, after = push_raw(path, contents, contents)
    finally:
        daemon.shutdown()
        daemon.close()
    assert reply["error"]["message"] == "the KVM is full"
    assert after["ok"] is True


# ----------------------------------------------------------------------
# Targets sharing a KVM: holding it, and waiting for it
# ----------------------------------------------------------------------

class PortBackend(RecordingBackend):
    """A port of a shared KVM that holds it while a key is down or an
    image is in, like the pikvm backend on a switch."""

    def __init__(self, target, log):
        super().__init__(target, resource="switch")
        self.log = log
        self.down = False
        self.inserted = False

    def select(self):
        self.log.append(("select", self.target))

    def type_text(self, text):
        self.log.append(("type", self.target))

    def key_down(self, usage):
        self.down = True

    def key_up(self, usage):
        self.down = False

    def storage_insert(self, image, mode, writable):
        self.inserted = True
        return {}

    def storage_eject(self):
        self.inserted = False

    @property
    def holding(self):
        return self.down or self.inserted

    def release(self):
        self.log.append(("release", self.target))
        self.down = self.inserted = False


@pytest.fixture
def ports():
    log = []
    targets = {name: PortBackend(name, log) for name in ("port-1", "port-2")}
    return targets, log


def in_background(daemon, req):
    """Run a request in a thread; returns the thread and where its reply goes."""
    replies = []
    thread = threading.Thread(target=lambda: replies.append(daemon.handle(req)), daemon=True)
    thread.start()
    return thread, replies


def test_commands_select_the_target_first(ports):
    targets, log = ports
    daemon = Daemon(targets)
    daemon.handle(request("keyboard.type", "port-2", text="x"))
    assert log == [("select", "port-2"), ("type", "port-2")]


def test_status_does_not_select(ports):
    targets, log = ports
    daemon = Daemon(targets)
    assert daemon.handle(request("status", "port-1"))["ok"]
    assert log == []


def test_a_holder_keeps_the_kvm_until_it_lets_go(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=5)
    assert daemon.handle(request("keyboard.down", "port-1", key="f2"))["ok"]

    thread, replies = in_background(daemon, request("keyboard.type", "port-2", text="x"))
    time.sleep(0.1)
    assert replies == []
    # The holder's own commands still run.
    assert daemon.handle(request("keyboard.type", "port-1", text="x"))["ok"]
    assert ("type", "port-2") not in log

    assert daemon.handle(request("keyboard.up", "port-1", key="f2"))["ok"]
    thread.join(2)
    assert replies == [{"ok": True, "result": {}}]
    assert log[-2:] == [("select", "port-2"), ("type", "port-2")]


def test_waiting_too_long_is_busy(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=0.1)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    reply = daemon.handle(request("keyboard.type", "port-2", text="x"))
    assert reply["error"]["code"] == "busy"
    assert "held by port-1" in reply["error"]["message"]
    assert ("type", "port-2") not in log


def test_status_does_not_wait_for_a_holder(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=0.1)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    reply = daemon.handle(request("status", "port-2"))
    assert reply["ok"]
    assert reply["result"]["kvm"] == {"held_by": "port-1", "held_for": 0, "waiting": 0}


def test_release_lets_others_in(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=0.1)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    assert daemon.handle(request("release", "port-1")) == {"ok": True, "result": {}}
    assert ("release", "port-1") in log
    assert daemon.handle(request("keyboard.type", "port-2", text="x"))["ok"]


def test_release_without_a_hold_does_not_wait(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=0.1)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    assert daemon.handle(request("release", "port-2")) == {"ok": True, "result": {}}
    assert ("release", "port-2") not in log


def test_an_inserted_image_holds_the_kvm(ports, tmp_path):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=0.1)
    image = tmp_path / "disk.img"
    image.write_bytes(b"x")
    assert daemon.handle(request("storage.insert", "port-1", image=str(image)))["ok"]
    assert daemon.handle(request("keyboard.type", "port-2", text="x"))["error"]["code"] == "busy"
    daemon.handle(request("storage.eject", "port-1"))
    assert daemon.handle(request("keyboard.type", "port-2", text="x"))["ok"]


def test_an_old_hold_is_taken_away_when_others_wait(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=1, hold_timeout=0.1)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    time.sleep(0.15)
    assert daemon.handle(request("keyboard.type", "port-2", text="x"))["ok"]
    assert log[-4:] == [("select", "port-1"), ("release", "port-1"),
                        ("select", "port-2"), ("type", "port-2")]
    assert not targets["port-1"].holding


def test_a_hold_runs_out_while_waiting(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=2, hold_timeout=0.3)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    thread, replies = in_background(daemon, request("keyboard.type", "port-2", text="x"))
    thread.join(2)
    assert replies == [{"ok": True, "result": {}}]


def test_waiting_commands_run_in_turn(ports):
    targets, log = ports
    daemon = Daemon(targets, queue_timeout=5)
    daemon.handle(request("keyboard.down", "port-1", key="f2"))
    threads = [in_background(daemon, request("keyboard.type", "port-2", text="x"))[0]
               for _ in range(3)]
    time.sleep(0.1)
    daemon.handle(request("keyboard.up", "port-1", key="f2"))
    for thread in threads:
        thread.join(2)
    assert log.count(("type", "port-2")) == 3


def test_status_of_a_target_alone_on_its_kvm_has_no_queue(daemon):
    assert "kvm" not in daemon.handle(request("status"))["result"]


# ----------------------------------------------------------------------
# Watching the video over the socket
# ----------------------------------------------------------------------

class ViewedBackend(RecordingBackend):
    """Its video is a FrameSource shared by everyone watching, as a real
    backend's is, which starts with one frame; the test publishes more."""

    def __init__(self):
        super().__init__("board")
        self.source: FrameSource | None = None
        self.opened = 0
        self.fps = []

    def view_open(self, fps=None):
        self.fps.append(fps)
        if self.source is not None and self.source.join():
            return self.source
        self.opened += 1
        self.source = FrameSource("board")
        self.source.publish(b"one")
        return self.source


def wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.fixture
def watched():
    """A served daemon whose target can be watched, its backend, a client
    and the socket's path."""
    backend = ViewedBackend()
    daemon = Daemon({"board": backend, "keys-only": RecordingBackend(
        "keys-only", capabilities={commands.KEYBOARD})})
    path = short_socket_path()
    daemon.listen(path)
    thread = threading.Thread(target=daemon.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield backend, Client(path), path
    daemon.shutdown()
    daemon.close()


def test_a_kvm_that_targets_share_cannot_be_watched():
    # A viewer would see whichever target the KVM serves at the time.
    viewed, other = ViewedBackend(), RecordingBackend("other", resource="fake:board")
    daemon = Daemon({"board": viewed, "other": other})
    for name in ("board", "other"):
        error = daemon.handle({"command": "video.view", "target": name})["error"]
        assert error["code"] == "unsupported"
        assert "other targets share its KVM" in error["message"]
        status = daemon.handle({"command": "status", "target": name})["result"]
        assert commands.VIDEO_VIEW not in status["capabilities"]
        assert commands.SNAPSHOT in status["capabilities"]
    targets = daemon.handle({"command": "targets"})["result"]["targets"]
    assert commands.VIDEO_VIEW not in targets["board"]["capabilities"]
    assert viewed.opened == 0


def test_frames_over_the_socket(watched, caplog):
    backend, client, _ = watched
    caplog.set_level(logging.INFO, logger="koidaemon.daemon")
    frames = client.view("board")
    assert next(frames) == b"one"
    backend.source.publish(b"two" * 1000)
    assert next(frames) == b"two" * 1000
    frames.close()
    # koid finds the viewer gone when it next sends a frame.
    backend.source.publish(b"three")
    wait_for(lambda: not backend.source.running)
    assert "board: watching over the socket (1 watching)" in caplog.text
    wait_for(lambda: "stopped watching over the socket after 0s: it went away" in caplog.text)


def test_a_viewer_can_ask_for_fewer_frames(watched, caplog):
    backend, client, _ = watched
    caplog.set_level(logging.INFO, logger="koidaemon.daemon")
    frames = client.view("board", fps=5)
    assert next(frames) == b"one"
    assert backend.fps == [5]
    assert "board: watching over the socket at up to 5 fps (1 watching)" in caplog.text
    started = time.monotonic()
    backend.source.publish(b"two")
    assert next(frames) == b"two"
    # The second frame waited its turn.
    assert time.monotonic() - started > 0.1
    frames.close()


def test_a_frame_rate_below_one_is_refused(watched):
    backend, client, _ = watched
    with pytest.raises(InvalidRequest, match="fps must be at least 1"):
        next(client.view("board", fps=0))
    assert backend.opened == 0


def test_viewers_share_one_source(watched):
    backend, client, _ = watched
    first, second = client.view("board"), client.view("board")
    assert next(first) == b"one" and next(second) == b"one"
    assert backend.opened == 1 and backend.source.viewers == 2

    first.close()
    backend.source.publish(b"two")
    assert next(second) == b"two"
    wait_for(lambda: backend.source.viewers == 1)
    assert backend.source.running

    second.close()
    backend.source.publish(b"three")
    wait_for(lambda: not backend.source.running)


def test_the_reply_follows_when_the_video_ends(watched):
    backend, client, _ = watched
    frames = client.view("board")
    assert next(frames) == b"one"
    backend.source.finish()
    with pytest.raises(BackendError, match="the video of board ended"):
        next(frames)


def test_a_video_that_sends_nothing_ends(watched, monkeypatch):
    backend, client, _ = watched
    monkeypatch.setattr(FrameSource, "frame_timeout", 0.1)
    frames = client.view("board")
    assert next(frames) == b"one"
    with pytest.raises(BackendError, match="no video frame from board for 0.1 seconds"):
        next(frames)
    assert not backend.source.running


def test_watching_needs_the_capability(watched):
    _, client, _ = watched
    with pytest.raises(Unsupported):
        next(client.view("keys-only"))
    with pytest.raises(UnknownTarget):
        next(client.view("nowhere"))


def test_watching_only_on_the_socket():
    backend = ViewedBackend()
    reply = Daemon({"board": backend}).handle(request("video.view"))
    assert reply["ok"] is False and reply["error"]["code"] == "invalid"
    assert "socket" in reply["error"]["message"]
    assert backend.opened == 0


def test_a_url_client_cannot_watch():
    with pytest.raises(KoiError, match="socket"):
        next(Client(url="http://127.0.0.1:1", token="t").view("board"))


def test_commands_run_while_someone_watches(watched):
    backend, client, _ = watched
    frames = client.view("board")
    assert next(frames) == b"one"
    client.call("keyboard.type", "board", text="x")
    assert ("type_text", "x") in backend.calls
    frames.close()


def test_a_viewer_that_stops_reading_is_dropped(watched, monkeypatch, caplog):
    backend, _, path = watched
    caplog.set_level(logging.INFO, logger="koidaemon.daemon")
    monkeypatch.setattr(daemon_module, "VIEWER_TIMEOUT", 0.2)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(path))
        connection.sendall(json.dumps(request("video.view")).encode() + b"\n")
        wait_for(lambda: backend.source is not None)
        # Far more than the socket holds, and never read.
        backend.source.publish(b"x" * 8_000_000)
        wait_for(lambda: not backend.source.running)
    wait_for(lambda: "it read nothing for 0.2 seconds" in caplog.text)


def test_a_viewer_that_hangs_up_before_any_frame(watched, monkeypatch, caplog, capfd):
    backend, client, path = watched
    caplog.set_level(logging.INFO, logger="koidaemon.daemon")
    monkeypatch.setattr(FrameSource, "frame_timeout", 0.2)

    def view_open(fps=None):
        # A video that has yet to send its first frame
        backend.source = FrameSource("board")
        return backend.source

    backend.view_open = view_open
    # A viewer that gives up before the first frame, so the first thing
    # koid writes to it is the final reply.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(path))
        connection.sendall(json.dumps(request("video.view")).encode() + b"\n")
        wait_for(lambda: backend.source is not None)
    wait_for(lambda: "no frame for 0.2 seconds" in caplog.text)
    # koid carries on serving, with no traceback for the reply it could
    # not send.
    assert client.call("status", "board")["online"] is True
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("seconds, text", [
    (0.4, "0s"), (59, "59s"), (60, "1m00s"), (3723, "1h02m03s"),
])
def test_durations(seconds, text):
    assert duration(seconds) == text
