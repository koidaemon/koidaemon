# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""koictl against a real daemon with a recording backend, and koid itself."""

import io
import json
import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from koidaemon import __version__, cli, commands, config, keys
from koidaemon.client import Client
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError
from koidaemon.httpapi import HTTPApi

from fakes import FAKE_PNG, RecordingBackend, make_certificate, short_socket_path


@pytest.fixture
def backend():
    return RecordingBackend()


@pytest.fixture
def socket_path(backend, monkeypatch):
    monkeypatch.delenv("KOI_TARGET", raising=False)
    monkeypatch.delenv("KOID_URL", raising=False)
    daemon = Daemon({"board": backend, "keys-only": RecordingBackend(
        "keys-only", capabilities={commands.KEYBOARD})})
    path = short_socket_path()
    daemon.listen(path)
    thread = threading.Thread(target=daemon.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield path
    daemon.shutdown()
    daemon.close()


def koictl(socket_path, *argv, target="board"):
    args = ["--socket", str(socket_path)]
    if target:
        args += ["-t", target]
    return cli.koictl_main(args + list(argv))


@pytest.mark.parametrize("argv, call", [
    (["keyboard", "type", "root"], ("type_text", "root")),
    (["keyboard", "type", "--enter", "root"], ("type_text", "root\n")),
    (["keyboard", "press", "f2", "ctrl+alt+delete"],
     ("press", [[0x3B], [keys.LEFT_CTRL, keys.LEFT_ALT, 0x4C]])),
    (["keyboard", "down", "shift"], ("key_down", keys.LEFT_SHIFT)),
    (["keyboard", "up", "shift"], ("key_up", keys.LEFT_SHIFT)),
    (["keyboard", "media", "audiovolumeup", "Power"], ("media_press", ["AudioVolumeUp", "Power"])),
    (["mouse", "move", "640", "400"], ("mouse_move", 640, 400)),
    (["mouse", "click"], ("mouse_click", "left", 1, None, None)),
    (["mouse", "click", "--button", "right", "--count", "2", "--at", "5", "6"],
     ("mouse_click", "right", 2, 5, 6)),
    (["mouse", "down", "--button", "middle"], ("mouse_down", "middle")),
    (["mouse", "up"], ("mouse_up", "left")),
    (["mouse", "scroll", "-3"], ("mouse_scroll", -3)),
    (["storage", "eject"], ("storage_eject",)),
    (["kvm", "reset"], ("kvm_reset",)),
])
def test_commands(socket_path, backend, argv, call):
    assert koictl(socket_path, *argv) == 0
    assert backend.calls == [call]


def test_storage_insert_sends_an_absolute_path(socket_path, backend, monkeypatch, tmp_path,
                                               capsys):
    monkeypatch.chdir(tmp_path)
    assert koictl(socket_path, "storage", "insert", "--cdrom", "installer.iso") == 0
    assert backend.calls == [("storage_insert", tmp_path / "installer.iso", "cdrom", False)]
    printed = json.loads(capsys.readouterr().out)
    assert printed["mode"] == "cdrom"


def test_writable_stick(socket_path, backend):
    assert koictl(socket_path, "storage", "insert", "--writable", "/images/disk.img") == 0
    assert backend.calls == [("storage_insert", pathlib.Path("/images/disk.img"), "stick", True)]


def test_push_file(socket_path, backend, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "disk.img").write_bytes(b"d" * 6000)
    assert koictl(socket_path, "storage", "insert", "--push-file", "disk.img") == 0
    assert backend.calls == [("storage_insert", ("pushed", "disk.img", b"d" * 6000),
                              "stick", False)]


def test_upload_progress_is_printed_every_five_percent():
    printed = io.StringIO()
    progress = cli.UploadProgress(printed)
    total = 100 * cli.MEGABYTE
    for megabytes in range(0, 101, 2):
        progress(megabytes * cli.MEGABYTE, total)
    progress.finish()
    lines = printed.getvalue().splitlines()
    assert lines[0] == "progress   0 % (0 MB)"
    assert lines[1] == "progress   6 % (6 MB)"
    assert lines[-2] == "progress 100 % (100 MB)"
    assert len(lines) == 22
    assert re.match(r"^100 MB uploaded in [0-9.]+ s \([0-9.]+ MB/s\)$", lines[-1])


def test_upload_progress_of_an_upload_that_carries_on():
    printed = io.StringIO()
    progress = cli.UploadProgress(printed)
    total = 100 * cli.MEGABYTE
    progress(32 * cli.MEGABYTE, total)
    progress(100 * cli.MEGABYTE, total)
    progress.finish()
    lines = printed.getvalue().splitlines()
    assert lines[:2] == ["progress  32 % (32 MB)", "progress 100 % (100 MB)"]
    assert lines[2].startswith("68 MB uploaded in ")


def test_koictl_prints_upload_progress(socket_path, backend, monkeypatch, capsys):
    def insert(image, mode, writable):
        image.progress(0, 2 * cli.MEGABYTE)
        image.progress(2 * cli.MEGABYTE, 2 * cli.MEGABYTE)
        return {"inserted": True}

    monkeypatch.setattr(backend, "storage_insert", insert)
    assert koictl(socket_path, "storage", "insert", "/images/disk.img") == 0
    err = capsys.readouterr().err.splitlines()
    assert err[:2] == ["progress   0 % (0 MB)", "progress 100 % (2 MB)"]
    assert err[2].startswith("2 MB uploaded in ")


def test_quiet_prints_no_upload_progress(socket_path, backend, monkeypatch, capsys):
    def insert(image, mode, writable):
        image.progress(0, 2 * cli.MEGABYTE)
        return {"inserted": True}

    monkeypatch.setattr(backend, "storage_insert", insert)
    assert koictl(socket_path, "storage", "insert", "--quiet", "/images/disk.img") == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    assert json.loads(printed.out) == {"inserted": True}


def test_nothing_printed_without_an_upload():
    printed = io.StringIO()
    cli.UploadProgress(printed).finish()
    assert printed.getvalue() == ""


def test_push_file_that_is_missing(socket_path, backend, tmp_path, capsys):
    assert koictl(socket_path, "storage", "insert", "--push-file",
                  str(tmp_path / "missing.img")) == cli.EXIT_FAILED
    assert "cannot read" in capsys.readouterr().err
    assert backend.calls == []


class TwoFrames:
    """A video of two frames that then ends."""

    viewers = 1
    running = False
    frame_timeout = 10.0
    asked = []

    def __init__(self, fps=None):
        self.asked.append(fps)

    def frames(self, timeout=None, fps=None):
        yield b"one"
        yield b"two"

    def release(self):
        pass


@pytest.fixture
def viewable(backend):
    TwoFrames.asked = []
    backend.view_open = TwoFrames


def test_video_view_saves_the_frames(socket_path, viewable, tmp_path, capsys):
    output = tmp_path / "video.mjpeg"
    # The video ending is a failure: whoever watched wanted more.
    assert koictl(socket_path, "video", "view", str(output)) == cli.EXIT_FAILED
    assert output.read_bytes() == b"onetwo"
    err = capsys.readouterr().err
    assert "saved 2 frames to %s" % output in err
    assert "the video of board ended" in err


def test_video_view_at_a_frame_rate(socket_path, viewable, capsysbinary):
    assert koictl(socket_path, "video", "view", "--fps", "5", "-") == cli.EXIT_FAILED
    assert capsysbinary.readouterr().out == b"onetwo"
    assert TwoFrames.asked == [5]


def test_video_view_to_standard_output(socket_path, viewable, capsysbinary):
    assert koictl(socket_path, "video", "view", "-") == cli.EXIT_FAILED
    assert capsysbinary.readouterr().out == b"onetwo"


def test_video_view_leaves_no_file_if_it_cannot_watch(socket_path, tmp_path):
    output = tmp_path / "video.mjpeg"
    assert koictl(socket_path, "video", "view", str(output),
                  target="keys-only") == cli.EXIT_UNSUPPORTED
    assert not output.exists()


def test_results_are_printed_as_json(socket_path, capsys):
    assert koictl(socket_path, "status") == 0
    assert json.loads(capsys.readouterr().out)["online"] is True

    assert koictl(socket_path, "targets", target=None) == 0
    targets = json.loads(capsys.readouterr().out)["targets"]
    assert sorted(targets) == ["board", "keys-only"]

    assert koictl(socket_path, "info", target=None) == 0
    assert json.loads(capsys.readouterr().out) == {"version": __version__}

    assert koictl(socket_path, "storage", "status") == 0
    assert json.loads(capsys.readouterr().out)["inserted"] is False


def test_commands_without_a_result_print_nothing(socket_path, capsys):
    assert koictl(socket_path, "keyboard", "type", "x") == 0
    assert koictl(socket_path, "release") == 0
    assert capsys.readouterr().out == ""


def test_snapshot_to_a_file(socket_path, tmp_path, capsys):
    output = tmp_path / "screen.png"
    assert koictl(socket_path, "snapshot", str(output)) == 0
    assert output.read_bytes() == FAKE_PNG
    assert capsys.readouterr().err == "saved png 64x48 to %s\n" % output


@pytest.mark.parametrize("name, start", [
    ("screen.jpg", b"\xff\xd8"),
    ("screen.JPEG", b"\xff\xd8"),
    ("screen.png", b"\x89PNG"),
    ("screen", b"\x89PNG"),
    ("screen.bmp", b"\x89PNG"),
])
def test_snapshot_format_from_the_file_name(socket_path, tmp_path, name, start):
    output = tmp_path / name
    assert koictl(socket_path, "snapshot", str(output)) == 0
    assert output.read_bytes().startswith(start)


def test_snapshot_format_chosen(socket_path, tmp_path, capsys):
    output = tmp_path / "screen.png"
    assert koictl(socket_path, "snapshot", "--format", "jpeg", str(output)) == 0
    assert output.read_bytes().startswith(b"\xff\xd8")
    assert capsys.readouterr().err.startswith("saved jpeg 64x48")


def test_snapshot_to_standard_output(socket_path, capsysbinary):
    assert koictl(socket_path, "snapshot", "-") == 0
    assert capsysbinary.readouterr().out == FAKE_PNG


def test_target_from_the_environment(socket_path, backend, monkeypatch):
    monkeypatch.setenv("KOI_TARGET", "board")
    assert koictl(socket_path, "keyboard", "type", "x", target=None) == 0
    assert backend.calls == [("type_text", "x")]


def test_a_target_is_needed(socket_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        koictl(socket_path, "status", target=None)
    assert exit_info.value.code == 2
    assert "give a target" in capsys.readouterr().err


def test_unsupported_exits_with_3(socket_path, capsys):
    assert koictl(socket_path, "mouse", "move", "1", "1", target="keys-only") == 3
    assert "keys-only (fake) cannot do mouse.move" in capsys.readouterr().err


def test_failures_exit_with_1(socket_path, backend, capsys):
    backend.error = BackendError("the KVM is on fire")
    assert koictl(socket_path, "keyboard", "type", "x") == 1
    assert "the KVM is on fire" in capsys.readouterr().err

    assert koictl(socket_path, "status", target="nobody") == 1


def test_bad_arguments_from_the_daemon_exit_with_1(socket_path, capsys):
    assert koictl(socket_path, "keyboard", "press", "ctrl+banana") == 1
    assert "unknown key name" in capsys.readouterr().err


def test_no_daemon(tmp_path, capsys):
    assert cli.koictl_main(["--socket", str(tmp_path / "none.sock"), "targets"]) == 1
    assert "cannot connect to koid" in capsys.readouterr().err


def test_over_http(backend, tmp_path, monkeypatch):
    monkeypatch.delenv("KOID_URL", raising=False)
    token_file = tmp_path / "token"
    token_file.write_text("s3cret\n")
    http_api = HTTPApi(Daemon({"board": backend}), "127.0.0.1:0", "s3cret")
    http_api.start(0.02)
    try:
        url = "http://127.0.0.1:%d" % http_api.address[1]
        argv = ["--url", url, "--token-file", str(token_file), "-t", "board",
                "keyboard", "type", "over http"]
        assert cli.koictl_main(argv) == 0
    finally:
        http_api.stop()
    assert backend.calls == [("type_text", "over http")]


def test_http_needs_a_token_file(monkeypatch, capsys):
    monkeypatch.delenv("KOID_TOKEN_FILE", raising=False)
    with pytest.raises(SystemExit):
        cli.koictl_main(["--url", "http://127.0.0.1:1", "targets"])
    assert "needs --token-file" in capsys.readouterr().err


def test_http_token_file_must_exist(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli.koictl_main(["--url", "http://127.0.0.1:1", "--token-file",
                         str(tmp_path / "missing"), "targets"])
    assert "cannot read" in capsys.readouterr().err


# ----------------------------------------------------------------------
# koid
# ----------------------------------------------------------------------

def write_config(directory: pathlib.Path, socket_path: pathlib.Path,
                 http: str = "") -> pathlib.Path:
    (directory / "secret").write_text("raritan")
    path = directory / "koid.toml"
    path.write_text(textwrap.dedent("""
        [daemon]
        socket = "%s"

        [targets.board-a]
        backend = "raritan-legacy"
        host = "192.0.2.10"
        port = 1
        password_file = "secret"
        """ % socket_path) + textwrap.dedent(http))
    return path


def start_koid(config_file: pathlib.Path, socket_path: pathlib.Path) -> subprocess.Popen:
    """Run koid in its own process, and wait until it is listening."""
    command = [sys.executable, "-c", "from koidaemon.cli import koid; raise SystemExit(koid())",
               "-c", str(config_file), "-q"]
    process = subprocess.Popen(command)
    deadline = time.monotonic() + 10
    while not socket_path.exists():
        assert time.monotonic() < deadline, "koid never created its socket"
        assert process.poll() is None, "koid exited early"
        time.sleep(0.05)
    return process


def stop_koid(process: subprocess.Popen) -> int:
    os.kill(process.pid, signal.SIGTERM)
    return process.wait(timeout=10)


def test_koid_check(tmp_path, capsys):
    config_file = write_config(tmp_path, tmp_path / "koid.sock")
    assert cli.koid_main(["-c", str(config_file), "--check"]) == 0
    assert capsys.readouterr().out == "board-a: raritan-legacy\n"


def test_koid_with_a_bad_configuration(tmp_path, capsys):
    config_file = tmp_path / "koid.toml"
    config_file.write_text("[daemon]\n")
    assert cli.koid_main(["-c", str(config_file)]) == 1
    assert "defines no targets" in capsys.readouterr().err


def test_koid_runs_and_stops_cleanly(tmp_path):
    socket_path = short_socket_path()
    process = start_koid(write_config(tmp_path, socket_path), socket_path)
    try:
        assert cli.koictl_main(["--socket", str(socket_path), "targets"]) == 0
    finally:
        assert stop_koid(process) == 0
    assert not socket_path.exists()


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_koid_with_the_http_api(tmp_path, capsys):
    (tmp_path / "token").write_text("s3cret")
    port = free_port()
    http = """
        [http]
        enabled = true
        listen = "127.0.0.1:%d"
        token_file = "token"
        """ % port
    socket_path = short_socket_path()
    process = start_koid(write_config(tmp_path, socket_path, http), socket_path)
    try:
        argv = ["--url", "http://127.0.0.1:%d" % port, "--token-file", str(tmp_path / "token"),
                "targets"]
        assert cli.koictl_main(argv) == 0
    finally:
        assert stop_koid(process) == 0
    assert "board-a" in json.loads(capsys.readouterr().out)["targets"]


def test_koid_refuses_an_http_port_in_use(tmp_path, capsys):
    (tmp_path / "token").write_text("s3cret")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        http = """
            [http]
            enabled = true
            listen = "127.0.0.1:%d"
            token_file = "token"
            """ % taken.getsockname()[1]
        config_file = write_config(tmp_path, short_socket_path(), http)
        assert cli.koid_main(["-c", str(config_file), "-q"]) == 1
    assert "cannot start the HTTP API" in capsys.readouterr().err


def test_http_api_with_tls(tmp_path):
    cert_file, key_file = make_certificate(tmp_path)
    settings = config.HTTPConfig(enabled=True, listen="127.0.0.1:0", token="s3cret",
                                 cert_file=cert_file, key_file=key_file)
    backend = RecordingBackend()
    http_api = cli._start_http_api(Daemon({"board": backend}), settings)
    try:
        url = "https://127.0.0.1:%d" % http_api.address[1]
        client = Client(url=url, token="s3cret", ca_file=cert_file)
        client.call("keyboard.type", "board", text="tls")
    finally:
        http_api.stop()
    assert backend.calls == [("type_text", "tls")]


@pytest.mark.parametrize("command", [cli.koid_main, cli.koictl_main])
def test_version(command, monkeypatch, capsys):
    # --version gives what setuptools-scm wrote into koidaemon/_version.py.
    monkeypatch.setattr(cli, "__version__", "1.2+ci.g123")
    with pytest.raises(SystemExit) as exit:
        command(["--version"])
    assert exit.value.code == 0
    assert capsys.readouterr().out == "1.2+ci.g123\n"
