# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import errno
import os
import sys
import threading
import time
from fractions import Fraction

import pytest

from koidaemon import keys
from koidaemon.backends import nanokvm_usb
from koidaemon.backends.base import Settings
from koidaemon.errors import BackendError, ConfigError, InvalidRequest, Unsupported

from fake_ch9329 import FakeCH9329
from fake_kvmd import make_jpeg

SHIFT = 0x02
CTRL = 0x01
ALT = 0x04
NO_KEYS = bytes(8)


def make_backend(tmp_path, serial, **settings) -> nanokvm_usb.NanoKVMUSBBackend:
    values = {"serial": serial, "video": str(tmp_path / "video0"), **settings}
    return nanokvm_usb.NanoKVMUSBBackend("board", Settings("board", values, tmp_path))


def report(modifiers: int = 0, *usages: int) -> bytes:
    return bytes([modifiers, 0, *usages] + [0] * (6 - len(usages)))


def mouse(buttons: int, x: int, y: int, wheel: int = 0) -> bytes:
    return (bytes([0x02, buttons]) + x.to_bytes(2, "little") + y.to_bytes(2, "little")
            + bytes([wheel & 0xFF]))


@pytest.fixture
def rates(monkeypatch):
    """The frame rates of an MS2109 at 1920x1080 (and any other size, here).
    Lists each time they are read."""
    reads = []

    def frame_rates(device, width, height):
        reads.append((device, width, height))
        return [Fraction(rate) for rate in (50, 30, 25, 20, 10)]

    monkeypatch.setattr(nanokvm_usb, "frame_rates", frame_rates)
    return reads


@pytest.fixture
def chip():
    with FakeCH9329() as fake:
        yield fake


@pytest.fixture
def backend(tmp_path, chip):
    backend = make_backend(tmp_path, chip.path, timeout=1, key_interval=0)
    yield backend
    backend.close()


# ----------------------------------------------------------------------
# Frames
# ----------------------------------------------------------------------

def test_encode_frame():
    # GET_INFO, as Sipeed's client sends it.
    assert nanokvm_usb.encode_frame(0x01) == bytes([0x57, 0xAB, 0x00, 0x01, 0x00, 0x03])


def test_decode_frame_skips_noise():
    frame = nanokvm_usb.encode_frame(0x82, b"\x00")
    decoded = nanokvm_usb.decode_frame(b"\x00\x11" + frame + b"\x57")
    assert decoded == (0x82, b"\x00", 2 + len(frame))


def test_decode_frame_waits_for_the_whole_frame():
    frame = nanokvm_usb.encode_frame(0x81, bytes(8))
    assert nanokvm_usb.decode_frame(frame[:-1]) is None
    assert nanokvm_usb.decode_frame(b"\x57") is None


def test_decode_frame_with_a_bad_checksum():
    frame = bytearray(nanokvm_usb.encode_frame(0x82, b"\x00"))
    frame[-1] ^= 0xFF
    with pytest.raises(BackendError, match="bad checksum"):
        nanokvm_usb.decode_frame(bytes(frame))


@pytest.mark.parametrize("position, size, expected", [
    (0, 1920, 0), (1919, 1920, 4095), (-5, 1920, 0), (5000, 1920, 4095), (0, 1, 0),
])
def test_to_mouse_range(position, size, expected):
    assert nanokvm_usb.to_mouse_range(position, size) == expected


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------

def test_settings(tmp_path):
    backend = make_backend(tmp_path, "/dev/ttyACM2", width=1280, height=720)
    assert backend.resource == "nanokvm-usb:/dev/ttyACM2"
    assert (backend.width, backend.height) == (1280, 720)
    assert backend.describe()["serial"] == "/dev/ttyACM2"
    assert "storage.stick" not in backend.describe()["capabilities"]


def test_key_interval(tmp_path):
    assert make_backend(tmp_path, "/dev/ttyACM2").key_interval == nanokvm_usb.KEY_INTERVAL
    assert make_backend(tmp_path, "/dev/ttyACM2", key_interval=0.2).key_interval == 0.2
    with pytest.raises(ConfigError, match="cannot be negative"):
        make_backend(tmp_path, "/dev/ttyACM2", key_interval=-1)


def test_keys_are_spaced_out(tmp_path, chip, monkeypatch):
    pauses = []
    monkeypatch.setattr(nanokvm_usb.time, "sleep", pauses.append)
    backend = make_backend(tmp_path, chip.path, timeout=1, key_interval=0.07)
    try:
        backend.press([[A]])
    finally:
        backend.close()
    assert pauses == [0.07, 0.07]


def test_bad_size(tmp_path):
    with pytest.raises(ConfigError, match="must be positive"):
        make_backend(tmp_path, "/dev/ttyACM2", width=0)


def test_unknown_setting(tmp_path):
    with pytest.raises(ConfigError, match="unknown settings colour"):
        make_backend(tmp_path, "/dev/ttyACM2", colour="red")


def test_missing_serial_port(tmp_path):
    backend = make_backend(tmp_path, str(tmp_path / "nothing"))
    with pytest.raises(BackendError, match="cannot open"):
        backend.status()


# ----------------------------------------------------------------------
# Status
# ----------------------------------------------------------------------

def test_status(chip, backend):
    assert backend.status() == {
        "online": True,
        "chip_version": "V1.8",
        "usb_connected": True,
        "num_lock": True,
        "caps_lock": False,
        "scroll_lock": False,
        "video": None,
        "capture": {"width": 1920, "height": 1080, "fps": []},
        "chip": {
            "mode": 2,
            "serial_mode": 0x80,
            "address": 0,
            "baud": 57600,
            "usb_id": "359f:3102",
            "manufacturer": "Sipeed",
            "product": "NanoKVM-USB",
            "serial_number": "BA1422635QORFPJWT",
        },
    }
    assert [command for command, data in chip.frames] == [
        nanokvm_usb.CMD_GET_INFO, nanokvm_usb.CMD_GET_PARA_CFG,
        nanokvm_usb.CMD_GET_USB_STRING, nanokvm_usb.CMD_GET_USB_STRING,
        nanokvm_usb.CMD_GET_USB_STRING,
    ]


def test_status_gives_the_frame_rates(chip, backend, rates):
    assert backend.status()["capture"] == {"width": 1920, "height": 1080,
                                           "fps": [50, 30, 25, 20, 10]}
    backend.status()
    # Read once.
    assert rates == [(str(backend.video), 1920, 1080)]


def test_targets_lists_the_frame_rates(tmp_path, rates):
    backend = make_backend(tmp_path, "/dev/null")
    assert backend.describe()["fps"] == [50, 30, 25, 20, 10]


def test_status_reads_the_chip_config_once(chip, backend):
    first = backend.status()
    chip.frames.clear()
    assert backend.status() == first
    assert [command for command, data in chip.frames] == [nanokvm_usb.CMD_GET_INFO]


def test_status_without_the_chip_config(chip, backend, monkeypatch):
    real = backend._command

    def refuse_config(command, data=b"", timeout=None):
        if command == nanokvm_usb.CMD_GET_PARA_CFG:
            raise BackendError("the NanoKVM-USB refused the command: x")
        return real(command, data, timeout)

    monkeypatch.setattr(backend, "_command", refuse_config)
    status = backend.status()
    assert status["usb_connected"] is True
    assert status["chip"] == {"error": "the NanoKVM-USB refused the command: x"}
    # An error is not remembered: the next status tries again.
    monkeypatch.setattr(backend, "_command", real)
    assert backend.status()["chip"]["product"] == "NanoKVM-USB"


def test_reset(chip, backend):
    backend.key_down(keys.LEFT_SHIFT)
    backend.mouse_down("left")
    chip.frames.clear()
    assert backend.holding
    backend.kvm_reset()
    assert chip.frames == [(nanokvm_usb.CMD_RESET, b""), (nanokvm_usb.CMD_GET_INFO, b"")]
    assert not backend.holding
    backend.mouse_move(0, 0)
    assert chip.mouse_reports() == [mouse(0, 0, 0)]


def test_reset_waits_for_the_chip(chip, backend, monkeypatch):
    real = backend._command
    tries = []

    def slow_start(command, data=b"", timeout=None):
        if command == nanokvm_usb.CMD_GET_INFO:
            tries.append(timeout)
            if len(tries) < 3:
                raise BackendError("the NanoKVM-USB did not answer")
        return real(command, data, timeout)

    monkeypatch.setattr(backend, "_command", slow_start)
    backend.kvm_reset()
    assert tries == [nanokvm_usb.RESET_POLL] * 3


def test_reset_gives_up(chip, backend, monkeypatch):
    def no_answer(command, data=b"", timeout=None):
        if command == nanokvm_usb.CMD_GET_INFO:
            raise BackendError("the NanoKVM-USB did not answer")
        return b"\x00"

    monkeypatch.setattr(backend, "_command", no_answer)
    backend.timeout = 0
    with pytest.raises(BackendError, match="did not come back"):
        backend.kvm_reset()


def test_no_answer(chip, backend):
    chip.status = None
    backend.timeout = 0.2
    with pytest.raises(BackendError, match="did not answer"):
        backend.status()


def test_refused(chip, backend):
    chip.status = 0xE5
    with pytest.raises(BackendError, match="a parameter was wrong"):
        backend.key_down(keys.usage_for_name("a"))


def test_port_is_kept_open(chip, backend):
    backend.status()
    fd = backend._fd
    backend.status()
    assert backend._fd == fd
    backend.close()
    assert backend._fd is None


# ----------------------------------------------------------------------
# Keyboard
# ----------------------------------------------------------------------

A = keys.usage_for_name("a")
B = keys.usage_for_name("b")
ONE = keys.usage_for_name("1")
ENTER = keys.usage_for_name("enter")
DELETE = keys.usage_for_name("delete")


def test_type_text(chip, backend):
    backend.type_text("aA!\n")
    assert chip.keyboard_reports() == [
        report(0, A), NO_KEYS,
        report(SHIFT, A), NO_KEYS,
        report(SHIFT, ONE), NO_KEYS,
        report(0, ENTER), NO_KEYS,
    ]


def test_type_text_it_cannot(chip, backend):
    with pytest.raises(InvalidRequest, match="cannot type"):
        backend.type_text("aé")
    assert chip.frames == []


def test_type_text_keeps_held_keys(chip, backend):
    backend.key_down(keys.LEFT_CTRL)
    backend.type_text("a")
    assert chip.keyboard_reports()[1:] == [report(CTRL, A), report(CTRL)]


def test_type_text_types_a_held_key(chip, backend):
    backend.key_down(A)
    backend.type_text("a")
    assert chip.keyboard_reports() == [
        report(0, A),
        # Let go, so that the target sees the key go down again.
        NO_KEYS, report(0, A),
        report(0, A),
    ]


def test_press(chip, backend):
    backend.press([[keys.LEFT_CTRL, keys.LEFT_ALT, DELETE], [ENTER]])
    assert chip.keyboard_reports() == [
        report(CTRL), report(CTRL | ALT), report(CTRL | ALT, DELETE),
        report(CTRL | ALT), report(CTRL), NO_KEYS,
        report(0, ENTER), NO_KEYS,
    ]


def test_down_and_up(chip, backend):
    backend.key_down(A)
    backend.key_down(keys.LEFT_SHIFT)
    backend.key_down(B)
    backend.key_up(A)
    backend.key_up(keys.LEFT_SHIFT)
    backend.key_up(B)
    assert chip.keyboard_reports() == [
        report(0, A), report(SHIFT, A), report(SHIFT, A, B),
        report(SHIFT, B), report(0, B), NO_KEYS,
    ]


def test_at_most_six_keys(chip, backend):
    for name in "abcdef":
        backend.key_down(keys.usage_for_name(name))
    with pytest.raises(InvalidRequest, match="at most 6 keys"):
        backend.key_down(keys.usage_for_name("g"))
    # Modifiers still fit.
    backend.key_down(keys.LEFT_SHIFT)


def test_every_media_key_is_mapped():
    assert set(nanokvm_usb.MEDIA_BITS) == set(keys.MEDIA_KEYS)


def test_media_keys(chip, backend):
    backend.media_press(["AudioVolumeUp", "LaunchApp2", "Power"])
    reports = [data for command, data in chip.frames
               if command == nanokvm_usb.CMD_KEYBOARD_MEDIA]
    assert reports == [
        bytes([0x02, 0x01, 0x00, 0x00]), bytes([0x02, 0x00, 0x00, 0x00]),
        bytes([0x02, 0x00, 0x00, 0x04]), bytes([0x02, 0x00, 0x00, 0x00]),
        bytes([0x01, 0x01]), bytes([0x01, 0x00]),
    ]


def test_media_key_it_cannot_send(chip, backend, monkeypatch):
    monkeypatch.delitem(nanokvm_usb.MEDIA_BITS, "Eject")
    with pytest.raises(Unsupported, match="no Eject key"):
        backend.media_press(["AudioVolumeUp", "Eject"])
    assert chip.frames == []


# ----------------------------------------------------------------------
# Holding the KVM
# ----------------------------------------------------------------------

def test_not_holding_at_first(backend):
    assert not backend.holding


@pytest.mark.parametrize("hold", [
    lambda backend: backend.key_down(keys.LEFT_SHIFT),
    lambda backend: backend.key_down(A),
    lambda backend: backend.mouse_down("left"),
])
def test_held_keys_and_buttons_hold_the_kvm(backend, hold):
    hold(backend)
    assert backend.holding


def test_a_press_does_not_hold_the_kvm(backend):
    backend.press([[keys.LEFT_CTRL, A]])
    backend.mouse_click("left", 1, 10, 10)
    assert not backend.holding


def test_release(chip, backend):
    backend.key_down(keys.LEFT_SHIFT)
    backend.key_down(A)
    backend.mouse_move(959, 539)
    backend.mouse_down("right")
    chip.frames.clear()
    backend.release()
    assert not backend.holding
    assert chip.keyboard_reports() == [NO_KEYS]
    assert chip.mouse_reports() == [mouse(0, 2046, 2046)]


def test_release_that_fails_still_holds(chip, backend):
    backend.mouse_down("left")
    chip.status = 0xE6
    with pytest.raises(BackendError):
        backend.release()
    assert backend.holding


# ----------------------------------------------------------------------
# Mouse
# ----------------------------------------------------------------------

def test_move(chip, backend):
    backend.mouse_move(1919, 0)
    backend.mouse_move(960, 540)
    assert chip.mouse_reports() == [mouse(0, 4095, 0), mouse(0, 2049, 2049)]


def test_click(chip, backend):
    backend.mouse_click("left", 2, 0, 1079)
    assert chip.mouse_reports() == [
        mouse(0, 0, 4095),
        mouse(1, 0, 4095), mouse(0, 0, 4095),
        mouse(1, 0, 4095), mouse(0, 0, 4095),
    ]


def test_click_where_the_pointer_is(chip, backend):
    backend.mouse_move(10, 10)
    backend.mouse_click("right", 1, None, None)
    assert chip.mouse_reports()[1:] == [mouse(2, 21, 38), mouse(0, 21, 38)]


def test_down_and_up_buttons(chip, backend):
    backend.mouse_down("left")
    backend.mouse_down("middle")
    backend.mouse_move(0, 0)
    backend.mouse_up("left")
    backend.mouse_up("middle")
    assert chip.mouse_reports() == [
        mouse(1, 0, 0), mouse(5, 0, 0), mouse(5, 0, 0), mouse(4, 0, 0), mouse(0, 0, 0),
    ]


@pytest.mark.parametrize("button, bit", [("back", 0x08), ("forward", 0x10)])
def test_back_and_forward_buttons(chip, backend, button, bit):
    assert button in backend.mouse_buttons
    backend.mouse_click(button, 1, None, None)
    assert chip.mouse_reports() == [mouse(bit, 0, 0), mouse(0, 0, 0)]


def test_scroll(chip, backend):
    backend.mouse_scroll(3)
    backend.mouse_scroll(-200)
    assert chip.mouse_reports() == [mouse(0, 0, 0, 3), mouse(0, 0, 0, -127),
                                    mouse(0, 0, 0, -73)]


def relative(buttons: int, dx: int, dy: int, wheel: int = 0) -> bytes:
    return bytes([0x01, buttons, dx & 0xFF, dy & 0xFF, wheel & 0xFF])


@pytest.fixture
def relative_backend(tmp_path, chip):
    backend = make_backend(tmp_path, chip.path, timeout=1, key_interval=0,
                           width=300, height=200, mouse="relative", mouse_step=50)
    yield backend
    backend.close()


def test_mouse_mode_settings(tmp_path):
    backend = make_backend(tmp_path, "/dev/ttyACM2")
    assert (backend.mouse_mode, backend.mouse_step) == ("absolute", nanokvm_usb.MOUSE_STEP)
    assert backend.describe()["mouse"] == "absolute"
    with pytest.raises(ConfigError, match="mouse must be absolute or relative"):
        make_backend(tmp_path, "/dev/ttyACM2", mouse="sideways")
    for step in (0, 128):
        with pytest.raises(ConfigError, match="mouse_step must be from 1 to 127"):
            make_backend(tmp_path, "/dev/ttyACM2", mouse="relative", mouse_step=step)


def test_relative_move_goes_to_the_corner_first(chip, relative_backend):
    relative_backend.mouse_move(120, 30)
    assert chip.relative_reports() == [
        relative(0, -127, -127), relative(0, -127, -73), relative(0, -46, 0),
        relative(0, 50, 30), relative(0, 50, 0), relative(0, 20, 0),
    ]
    assert chip.mouse_reports() == []


def test_relative_move_stays_on_the_screen(chip, relative_backend):
    relative_backend.mouse_move(1000, -5)
    assert chip.relative_reports()[3:] == [relative(0, 50, 0)] * 5 + [relative(0, 49, 0)]


def test_relative_buttons_and_wheel(chip, relative_backend):
    relative_backend.mouse_down("left")
    relative_backend.mouse_click("right", 1, None, None)
    relative_backend.mouse_up("left")
    relative_backend.mouse_scroll(-2)
    assert chip.relative_reports() == [
        relative(1, 0, 0), relative(3, 0, 0), relative(1, 0, 0), relative(0, 0, 0),
        relative(0, 0, 0, -2),
    ]


def test_relative_drag_moves_on_from_the_last_move(chip, relative_backend):
    relative_backend.mouse_move(100, 100)
    chip.frames.clear()
    relative_backend.mouse_down("left")
    relative_backend.mouse_move(40, 160)
    assert chip.relative_reports() == [
        relative(1, 0, 0), relative(1, -50, 50), relative(1, -10, 10),
    ]


# ----------------------------------------------------------------------
# Snapshot
# ----------------------------------------------------------------------

FAKE_GST = """\
import os, sys
arguments = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
if os.environ.get("FAKE_GST_FAIL"):
    print("ERROR: Could not open device")
    sys.exit(1)
caps = [a for a in sys.argv if a.startswith("image/jpeg")][0]
width = int(caps.split("width=")[1].split(",")[0])
height = int(caps.split("height=")[1])
sys.path.insert(0, %r)
from fake_kvmd import make_jpeg
for frame in range(int(arguments["num-buffers"])):
    with open(arguments["location"] %% frame, "wb") as output:
        output.write(make_jpeg(width + frame, height))
"""


@pytest.fixture
def gst(tmp_path):
    path = tmp_path / "gst-launch"
    path.write_text("#!%s\n%s" % (sys.executable, FAKE_GST % os.path.dirname(__file__)))
    path.chmod(0o755)
    (tmp_path / "video0").write_bytes(b"")
    return path


def test_snapshot(tmp_path, gst):
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(gst), width=800, height=600)
    snapshot = backend.snapshot()
    assert snapshot.format == "jpeg"
    # The last frame is kept.
    last = nanokvm_usb.SNAPSHOT_FRAMES - 1
    assert snapshot.data == make_jpeg(800 + last, 600)
    assert (snapshot.width, snapshot.height) == (800 + last, 600)


def test_snapshot_fails(tmp_path, gst, monkeypatch):
    monkeypatch.setenv("FAKE_GST_FAIL", "1")
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(gst))
    with pytest.raises(BackendError, match="Could not open device"):
        backend.snapshot()


def test_snapshot_without_gstreamer(tmp_path, gst):
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(tmp_path / "missing"))
    with pytest.raises(BackendError, match="is GStreamer installed"):
        backend.snapshot()


def test_snapshot_without_the_device(tmp_path):
    backend = make_backend(tmp_path, "/dev/null")
    with pytest.raises(BackendError, match="does not exist"):
        backend.snapshot()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_snapshot_without_permission(tmp_path, gst):
    (tmp_path / "video0").chmod(0)
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(gst))
    with pytest.raises(BackendError, match="permission denied"):
        backend.snapshot()


# ----------------------------------------------------------------------
# Watching the video
# ----------------------------------------------------------------------

# A GStreamer that writes JPEG frames as multipart output until stopped.
FAKE_GST_VIEW = """
import sys, time
open(%r + "/args", "w").write(" ".join(sys.argv[1:]))
frame = open(%r, "rb").read()
while True:
    sys.stdout.buffer.write(b"\\r\\n--koid\\r\\nContent-Type: image/jpeg\\r\\n"
                            b"Content-Length: %%d\\r\\n\\r\\n%%s" %% (len(frame), frame))
    sys.stdout.buffer.flush()
    time.sleep(0.01)
"""


@pytest.fixture
def viewing_backend(tmp_path):
    (tmp_path / "frame.jpg").write_bytes(make_jpeg(1280, 720))
    path = tmp_path / "gst-view"
    path.write_text("#!%s\n%s" % (sys.executable,
                                   FAKE_GST_VIEW % (str(tmp_path), str(tmp_path / "frame.jpg"))))
    path.chmod(0o755)
    (tmp_path / "video0").write_bytes(b"")
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(path), width=1280, height=720,
                           timeout=5)
    yield backend
    backend.close()


def test_viewing_is_a_capability(tmp_path):
    assert "video.view" in make_backend(tmp_path, "/dev/null").capabilities


def test_viewers_share_one_gstreamer(tmp_path, viewing_backend):
    first = viewing_backend.view_open()
    second = viewing_backend.view_open()
    assert first is second
    assert next(first.frames()) == make_jpeg(1280, 720)
    assert (tmp_path / "args").read_text() == (
        "-q v4l2src device=%s io-mode=mmap ! image/jpeg,width=1280,height=720 "
        "! multipartmux boundary=koid ! fdsink fd=1" % (tmp_path / "video0"))
    first.release()
    assert first.running
    second.release()
    assert not first.running
    # The next viewer starts it again.
    third = viewing_backend.view_open()
    assert third is not first
    third.release()


def test_snapshot_comes_from_the_frames_while_viewing(viewing_backend):
    source = viewing_backend.view_open()
    snapshot = viewing_backend.snapshot()
    assert (snapshot.format, snapshot.width, snapshot.height) == ("jpeg", 1280, 720)
    assert snapshot.data == make_jpeg(1280, 720)
    source.release()


def test_closing_the_backend_stops_the_viewers_video(viewing_backend):
    source = viewing_backend.view_open()
    viewing_backend.close()
    assert not source.running


def test_closing_the_backend_while_the_video_starts(viewing_backend, monkeypatch):
    starting = threading.Event()
    start = nanokvm_usb.MJPEGSource.start

    def slow_start(self, timeout):
        starting.set()
        time.sleep(0.3)
        start(self, timeout)

    monkeypatch.setattr(nanokvm_usb.MJPEGSource, "start", slow_start)
    opened = []
    viewer = threading.Thread(target=lambda: opened.append(viewing_backend.view_open()))
    viewer.start()
    assert starting.wait(5)
    viewing_backend.close()
    viewer.join(5)
    # No GStreamer is left behind, and none can be started.
    assert not opened[0].running
    assert opened[0]._process.poll() is not None
    with pytest.raises(BackendError, match="koid is stopping"):
        viewing_backend.view_open()


def test_losing_the_serial_port_leaves_the_video(viewing_backend):
    source = viewing_backend.view_open()
    reader, viewing_backend._fd = os.pipe()
    os.close(reader)
    with pytest.raises(BackendError):
        viewing_backend.status()
    assert viewing_backend._fd is None
    assert source.running
    source.release()


# A GStreamer that has the capture device to itself, as a real one does.
# Told to stop, it ends its output at once but takes a while to exit.
FAKE_GST_EXCLUSIVE = """
import fcntl, os, signal, sys, time
device = open([a for a in sys.argv if a.startswith("device=")][0][7:])
try:
    fcntl.flock(device, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("Device or resource busy")
    sys.exit(1)
frame = open(%r, "rb").read()
if "multifilesink" in sys.argv:
    location = [a for a in sys.argv if a.startswith("location=")][0][9:]
    open(location %% 0, "wb").write(frame)
    sys.exit()
def stop(*args):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.close(1)
    time.sleep(0.5)
    os._exit(0)
signal.signal(signal.SIGTERM, stop)
while True:
    os.write(1, b"\\r\\n--koid\\r\\nContent-Length: %%d\\r\\n\\r\\n%%s" %% (len(frame), frame))
    time.sleep(0.01)
"""


@pytest.fixture
def leaving(tmp_path, viewing_backend):
    """A backend whose last viewer is just leaving, and whose GStreamer
    has yet to exit."""
    path = tmp_path / "gst-view"
    path.write_text("#!%s\n%s" % (sys.executable,
                                   FAKE_GST_EXCLUSIVE % str(tmp_path / "frame.jpg")))
    source = viewing_backend.view_open()
    viewer = threading.Thread(target=source.release)
    viewer.start()
    while source.viewers:
        time.sleep(0.001)
    # Let its output end, too.
    time.sleep(0.1)
    assert source._process.poll() is None
    yield viewing_backend
    viewer.join(5)


def test_snapshot_just_after_the_last_viewer_leaves(leaving):
    assert leaving.snapshot().data == make_jpeg(1280, 720)


def test_a_viewer_just_after_the_last_one_leaves(leaving):
    source = leaving.view_open()
    assert next(source.frames()) == make_jpeg(1280, 720)
    source.release()


def test_view_open_without_gstreamer(tmp_path):
    (tmp_path / "video0").write_bytes(b"")
    backend = make_backend(tmp_path, "/dev/null", gst_launch=str(tmp_path / "missing"))
    with pytest.raises(BackendError, match="cannot run"):
        backend.view_open()



# ----------------------------------------------------------------------
# Frame rates
# ----------------------------------------------------------------------

def test_frame_rates_from_the_device(tmp_path, monkeypatch):
    # Intervals as the device gives them, slowest rate first: 1/10 s, 1001/30000 s
    # (29.97 frames a second), 1/50 s, and 1/10 s again.
    intervals = [(1, 10), (1001, 30000), (1, 50), (1, 10)]
    asked = []

    def ioctl(fd, request, data):
        assert request == nanokvm_usb.VIDIOC_ENUM_FRAMEINTERVALS
        fields = list(nanokvm_usb.FRAME_INTERVAL.unpack(data))
        asked.append(tuple(fields[:4]))
        if fields[0] >= len(intervals):
            raise OSError(errno.EINVAL, "Invalid argument")
        fields[4] = nanokvm_usb.V4L2_FRMIVAL_TYPE_DISCRETE
        fields[5:7] = intervals[fields[0]]
        return nanokvm_usb.FRAME_INTERVAL.pack(*fields)

    monkeypatch.setattr(nanokvm_usb.fcntl, "ioctl", ioctl)
    (tmp_path / "video0").write_bytes(b"")
    rates = nanokvm_usb.frame_rates(str(tmp_path / "video0"), 1280, 720)
    assert rates == [50, Fraction(30000, 1001), 10]
    assert [nanokvm_usb.fps_number(rate) for rate in rates] == [50, 29.97, 10]
    assert asked[0] == (0, int.from_bytes(b"MJPG", "little"), 1280, 720)
    assert len(asked) == 5


def test_a_file_that_is_no_capture_device_has_no_frame_rates(tmp_path):
    (tmp_path / "video0").write_bytes(b"")
    assert nanokvm_usb.frame_rates(str(tmp_path / "video0"), 1920, 1080) == []


def test_frame_rates_are_read_again_while_the_device_is_missing(tmp_path, chip):
    backend = make_backend(tmp_path, chip.path, timeout=1)
    assert backend.status()["capture"]["fps"] == []
    assert backend._rates is None
    backend.close()


def capture_rate(tmp_path):
    """The framerate the viewers' GStreamer was started with, if any."""
    for word in (tmp_path / "args").read_text().split():
        if word.startswith("image/jpeg"):
            return dict(part.split("=") for part in word.split(",")[1:]).get("framerate")
    raise AssertionError("no caps")


@pytest.mark.parametrize("fps, framerate", [
    (15, "20/1"), (20, "20/1"), (1, "10/1"), (100, "50/1"), (None, "50/1"),
])
def test_capturing_at_the_slowest_rate_that_is_enough(tmp_path, viewing_backend, rates,
                                                     fps, framerate):
    source = viewing_backend.view_open(fps)
    assert capture_rate(tmp_path) == framerate
    source.release()


def test_without_frame_rates_the_device_chooses(tmp_path, viewing_backend):
    first = viewing_backend.view_open(15)
    assert capture_rate(tmp_path) is None
    second = viewing_backend.view_open()
    assert second is first
    first.release()
    second.release()


def test_a_slower_viewer_joins_the_capture(tmp_path, viewing_backend, rates):
    first = viewing_backend.view_open(20)
    process = first._process
    second = viewing_backend.view_open(5)
    assert second is first and first._process is process
    assert capture_rate(tmp_path) == "20/1"
    first.release()
    second.release()


def test_a_faster_viewer_captures_faster_for_everyone(tmp_path, viewing_backend, rates):
    first = viewing_backend.view_open(10)
    frames = first.frames()
    assert next(frames) == make_jpeg(1280, 720)
    process = first._process
    second = viewing_backend.view_open(30)
    assert second is first
    assert capture_rate(tmp_path) == "30/1"
    assert process.poll() is not None
    # The first viewer carries on, from the new GStreamer.
    assert first.running
    assert next(frames) == make_jpeg(1280, 720)
    # The rate stays up after the faster viewer leaves.
    second.release()
    third = viewing_backend.view_open(10)
    assert capture_rate(tmp_path) == "30/1"
    third.release()
    first.release()
    assert not first.running
