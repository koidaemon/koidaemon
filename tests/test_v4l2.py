# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import os
import sys

import pytest

from koidaemon import config
from koidaemon.backends.base import Settings
from koidaemon.backends.v4l2 import V4L2Backend
from koidaemon.daemon import Daemon
from koidaemon.errors import BackendError, ConfigError

from fake_kvmd import make_jpeg

# Writes one frame to multifilesink.
FAKE_GST = """#!%s
import sys
frame = open(%r, "rb").read()
[location] = [argument[9:] for argument in sys.argv if argument.startswith("location=")]
open(location %% 0, "wb").write(frame)
"""


@pytest.fixture
def gst(tmp_path):
    (tmp_path / "frame.jpg").write_bytes(make_jpeg(1280, 720))
    path = tmp_path / "gst-launch"
    path.write_text(FAKE_GST % (sys.executable, str(tmp_path / "frame.jpg")))
    path.chmod(0o755)
    (tmp_path / "video0").write_bytes(b"")
    return path


def make_backend(tmp_path, **settings):
    values = {"device": "video0", **settings}
    return V4L2Backend("board", Settings("board", values, tmp_path))


def load(tmp_path, text):
    path = tmp_path / "koid.toml"
    path.write_text(text)
    return config.load(path).targets["board"]


def test_settings(tmp_path):
    backend = make_backend(tmp_path, width=1280, height=720)
    assert backend.resource == "v4l2:%s" % (tmp_path / "video0")
    assert backend.picture_size == (1280, 720)
    assert backend.describe() == {"backend": "v4l2", "capabilities": ["snapshot"],
                                  "device": str(tmp_path / "video0")}
    with pytest.raises(ConfigError, match="must be positive"):
        make_backend(tmp_path, width=0)


def test_snapshot(tmp_path, gst):
    snapshot = make_backend(tmp_path, gst_launch=str(gst)).snapshot()
    assert snapshot.data == make_jpeg(1280, 720)
    assert (snapshot.width, snapshot.height) == (1280, 720)


def test_frames_without_a_picture_are_skipped(tmp_path):
    """As from an MS2109: the tail of a picture first, then every other
    frame empty."""
    picture, empty = make_jpeg(1280, 720), b"\xff\xd8\xff\xd9"
    (tmp_path / "video0").write_bytes(b"")
    gst = tmp_path / "gst-launch"
    backend = make_backend(tmp_path, gst_launch=str(gst))

    def sends(*frames):
        gst.write_text("""#!%s
import sys
[location] = [argument[9:] for argument in sys.argv if argument.startswith("location=")]
for number, frame in enumerate(%r):
    open(location %% number, "wb").write(frame)
""" % (sys.executable, frames))
        gst.chmod(0o755)

    sends(picture[9:], empty, make_jpeg(640, 480), picture, empty)
    assert backend.snapshot().data == picture
    sends(picture[9:], empty, empty)
    with pytest.raises(BackendError, match="sent no picture in 3 frames"):
        backend.snapshot()


def test_status(tmp_path):
    backend = make_backend(tmp_path)
    assert backend.status()["online"] is False
    with pytest.raises(BackendError, match="does not exist"):
        backend.snapshot()
    (tmp_path / "video0").write_bytes(b"")
    assert backend.status() == {"online": True, "video": None,
                                "capture": {"width": 1920, "height": 1080}}


GADGET = """
[targets.board]
backend = "usb-gadget"
"""
VIDEO = """
[targets.board.video]
backend = "v4l2"
device = "video0"
width = 1280
height = 720
"""


def test_a_gadget_with_a_picture(tmp_path, configfs, gst):
    board = load(tmp_path, GADGET + VIDEO + 'gst_launch = "%s"\n' % gst)
    assert board.name == "usb-gadget with v4l2 video"
    described = board.describe()
    assert described["capabilities"] == ["keyboard", "mouse", "snapshot", "storage.stick"]
    assert described["video"] == {"backend": "v4l2", "capabilities": ["snapshot"],
                                  "device": str(tmp_path / "video0")}
    # Mouse positions are pixels of that picture.
    assert (described["width"], described["height"]) == (1280, 720)
    assert board.snapshot().width == 1280

    board.main.gadget.create(os.getuid())
    board.main.gadget.bind()
    daemon = Daemon({"board": board})
    status = daemon.handle({"command": "status", "target": "board"})["result"]
    assert (status["online"], status["video"]) == (True, None)
    assert status["capture"] == {"online": True, "width": 1280, "height": 720}
    assert "storage" not in status
    # The adapter unplugged does not make the target unreachable.
    (tmp_path / "video0").unlink()
    status = board.status()
    assert status["online"] is True
    assert status["capture"]["online"] is False


def test_three_backends(tmp_path):
    board = load(tmp_path, GADGET + VIDEO + "[targets.board.storage]\nbackend = 'dummy'")
    assert [backend.name for backend in board.backends] == ["usb-gadget", "dummy", "v4l2"]
    assert board.name == "usb-gadget with dummy storage and v4l2 video"
    assert board.main.gadget.functions == ("hid.keyboard", "hid.mouse-absolute")
    assert board.capabilities == {"keyboard", "mouse", "snapshot", "storage.stick",
                                  "storage.cdrom"}


def test_a_picture_and_a_stick(tmp_path):
    # As ever, a gadget that is the storage is nothing else.
    board = load(tmp_path, "[targets.board]\nbackend = 'v4l2'\ndevice = 'video0'\n"
                           "[targets.board.storage]\nbackend = 'usb-gadget'\n")
    assert board.capabilities == {"snapshot", "storage.stick"}


@pytest.mark.parametrize("text, message", [
    # Only a backend with no picture can be given one.
    ("[targets.board]\nbackend = 'dummy'\n" + VIDEO, "dummy has a picture of its own"),
    ("[targets.board]\nbackend = 'nanokvm-usb'\nserial = 'x'\n" + VIDEO,
     "nanokvm-usb has a picture of its own"),
    # A second keyboard would go unused.
    (GADGET + "[targets.board.video]\nbackend = 'nanokvm-usb'\nserial = 'x'\nvideo = 'y'",
     "nanokvm-usb is more than a picture: .* or use v4l2 for its capture device"),
    (GADGET + "[targets.board.video]\nbackend = 'usb-gadget'", "usb-gadget has no picture"),
    # The mouse has one size, the picture's.
    (GADGET + "width = 1024\nheight = 768\n" + VIDEO, "'board': unknown settings height, width"),
    (GADGET + VIDEO + "colour = 1", "'board': video: unknown settings colour"),
    (GADGET + "[targets.board.video]\ndevice = 'x'", "'board': video needs a backend"),
    (GADGET + VIDEO + "[targets.other]\nbackend = 'v4l2'\ndevice = 'video0'",
     "'board' and 'other' both use v4l2:"),
])
def test_mistakes(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, text)
