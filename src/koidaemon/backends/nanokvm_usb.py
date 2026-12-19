# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Backend for the Sipeed NanoKVM-USB, a KVM plugged into koid's machine.

The NanoKVM-USB shows up as two USB devices:

- a serial port, through which a CH9329 keyboard and mouse chip takes
  framed commands at 57600 baud, as in Sipeed's own client
  (https://github.com/sipeed/NanoKVM-USB, browser/src/libs/device);
- a video capture device (a MacroSilicon MS2130), read with GStreamer.

Configuration:

    [targets.nanokvm-usb-a]
    backend = "nanokvm-usb"
    serial = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_XXXX-if00"
    video = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_XXXX-video-index0"
    width = 1920                        # optional; capture size
    height = 1080                       # optional
    timeout = 10                        # optional; seconds
    key_interval = 0.05                 # optional; seconds between key reports
    mouse = "absolute"                  # optional; or "relative"
    mouse_step = 16                     # optional; pixels per relative report
    gst_launch = "gst-launch-1.0"       # optional; GStreamer's command

The chip's state, what the target sees as held, is koid's to keep: every
report says the whole keyboard or mouse.  While a key or button is held
the target holds the KVM, and release() sends empty reports.
"""

from __future__ import annotations

import fcntl
import fractions
import logging
import os
import pathlib
import select
import struct
import subprocess
import tempfile
import termios
import threading
import time

from koidaemon import commands, keys
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.errors import BackendError, ConfigError, InvalidRequest, Unsupported
from koidaemon.images import jpeg_size
from koidaemon.mjpeg import MJPEGSource

LOG = logging.getLogger(__name__)

BAUD_RATE = termios.B57600

# Every frame starts with these, then an address, a command, the length
# of the data, the data and a checksum.
HEAD = b"\x57\xab"
ADDRESS = 0x00

CMD_GET_INFO = 0x01
CMD_KEYBOARD = 0x02
CMD_KEYBOARD_MEDIA = 0x03
CMD_MOUSE_ABSOLUTE = 0x04
CMD_MOUSE_RELATIVE = 0x05
CMD_GET_PARA_CFG = 0x08
CMD_GET_USB_STRING = 0x0A
CMD_RESET = 0x0F

# GET_PARA_CFG's answer is this long.  The fields koid reports are the
# chip's modes, its serial address and baud rate, and the USB IDs the
# target sees; the rest are timings, filters and reserved bytes.
PARA_CFG_SIZE = 50
# GET_USB_STRING takes which string to read.
USB_STRINGS = (("manufacturer", 0), ("product", 1), ("serial_number", 2))
# How long to wait for each GET_INFO while the chip starts again after a
# reset.
RESET_POLL = 0.2

# The chip answers each command with the same command plus this.
ANSWER = 0x80
# And, for commands without data of their own to answer, one status byte.
STATUS_OK = 0x00
STATUS_ERRORS = {
    0xE1: "a byte was not received in time",
    0xE2: "the frame header was wrong",
    0xE3: "the command was unknown",
    0xE4: "the checksum was wrong",
    0xE5: "a parameter was wrong",
    0xE6: "the chip could not do it",
}

# A keyboard report has room for this many keys besides the modifiers.
MAX_KEYS = 6

# Media keys are bits in one of the chip's two extra reports: report 2
# holds three bytes of media and browser keys, report 1 one byte of
# system (ACPI) keys.  Each key, by its koidaemon.keys.MEDIA_KEYS name,
# maps to (report, byte, bit).  The chip's other bits (an explorer,
# screen saver, minimise, record and rewind key) have no
# KeyboardEvent.code, so koid does not offer them.
MEDIA_REPORT = 0x02
ACPI_REPORT = 0x01
MEDIA_BITS = {
    "AudioVolumeUp": (MEDIA_REPORT, 0, 0), "AudioVolumeDown": (MEDIA_REPORT, 0, 1),
    "AudioVolumeMute": (MEDIA_REPORT, 0, 2), "MediaPlayPause": (MEDIA_REPORT, 0, 3),
    "MediaTrackNext": (MEDIA_REPORT, 0, 4), "MediaTrackPrevious": (MEDIA_REPORT, 0, 5),
    "MediaStop": (MEDIA_REPORT, 0, 6), "Eject": (MEDIA_REPORT, 0, 7),
    "LaunchMail": (MEDIA_REPORT, 1, 0), "BrowserSearch": (MEDIA_REPORT, 1, 1),
    "BrowserFavorites": (MEDIA_REPORT, 1, 2), "BrowserHome": (MEDIA_REPORT, 1, 3),
    "BrowserBack": (MEDIA_REPORT, 1, 4), "BrowserForward": (MEDIA_REPORT, 1, 5),
    "BrowserStop": (MEDIA_REPORT, 1, 6), "BrowserRefresh": (MEDIA_REPORT, 1, 7),
    "MediaSelect": (MEDIA_REPORT, 2, 0), "LaunchApp2": (MEDIA_REPORT, 2, 2),
    "LaunchApp1": (MEDIA_REPORT, 2, 4),
    "Power": (ACPI_REPORT, 0, 0), "Sleep": (ACPI_REPORT, 0, 1),
    "WakeUp": (ACPI_REPORT, 0, 2),
}
REPORT_SIZES = {MEDIA_REPORT: 3, ACPI_REPORT: 1}

# Absolute mouse positions go from 0 to this, whatever the screen size;
# wheel steps are signed bytes.
MOUSE_MAX = 4095
MAX_WHEEL_STEP = 127
# A relative report moves the pointer by signed bytes.
MAX_MOUSE_STEP = 127
MOUSE_MODES = ("absolute", "relative")
# How far each relative report moves by default.  Small steps keep a
# target's pointer acceleration from scaling them much.
MOUSE_STEP = 16
MOUSE_BUTTONS = {"left": 0x01, "right": 0x02, "middle": 0x04, "back": 0x08, "forward": 0x10}

# Pause between the clicks of a double click.
CLICK_INTERVAL = 0.05

# How long each keyboard report stands before the next, by default.  The
# chip passes reports on as fast as they come, and UEFI on a Radxa Dragon
# Q8B missed some key presses with less than 50 ms between reports.
KEY_INTERVAL = 0.05

# The MS2130's first frames after it is opened can be dark or torn, so
# this many are captured and the last kept.
SNAPSHOT_FRAMES = 5

# VIDIOC_ENUM_FRAMEINTERVALS, from linux/videodev2.h: its struct
# v4l2_frmivalenum is an index, the pixel format, width, height and type,
# then a union of up to six numbers and two reserved.
FRAME_INTERVAL = struct.Struct("<5I6I2I")
VIDIOC_ENUM_FRAMEINTERVALS = (3 << 30) | (FRAME_INTERVAL.size << 16) | (ord("V") << 8) | 75
V4L2_FRMIVAL_TYPE_DISCRETE = 1
V4L2_PIX_FMT_MJPEG = int.from_bytes(b"MJPG", "little")


def frame_rates(device: str, width: int, height: int) -> list[fractions.Fraction]:
    """The frame rates a V4L2 capture device offers for MJPEG at width x
    height, fastest first.  Empty if it offers that size at no fixed rate.
    Another reader may be capturing meanwhile."""
    fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
    try:
        rates = set()
        for index in range(64):
            request = FRAME_INTERVAL.pack(index, V4L2_PIX_FMT_MJPEG, width, height,
                                          *[0] * 9)
            try:
                answer = FRAME_INTERVAL.unpack(
                    fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, request))
            except OSError:
                # EINVAL past the last, or for a size it does not have.
                break
            kind, numerator, denominator = answer[4:7]
            if kind != V4L2_FRMIVAL_TYPE_DISCRETE:
                break
            if numerator and denominator:
                # An interval: seconds a frame.
                rates.add(fractions.Fraction(denominator, numerator))
        return sorted(rates, reverse=True)
    finally:
        os.close(fd)


def fps_number(rate: fractions.Fraction) -> int | float:
    """A frame rate for JSON: 50, or 29.97."""
    return int(rate) if rate.denominator == 1 else round(float(rate), 2)


def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def encode_frame(command: int, data: bytes = b"") -> bytes:
    """A command frame for the CH9329."""
    frame = HEAD + bytes([ADDRESS, command, len(data)]) + data
    return frame + bytes([checksum(frame)])


def decode_frame(buffer: bytes) -> tuple[int, bytes, int] | None:
    """The first whole frame in buffer: (command, data, bytes used).

    None if no whole frame is there yet.  Bytes before a frame header are
    skipped; a frame with a bad checksum is an error.
    """
    start = buffer.find(HEAD)
    if start < 0 or len(buffer) < start + 5:
        return None
    length = buffer[start + 4]
    end = start + 5 + length + 1
    if len(buffer) < end:
        return None
    frame = buffer[start:end]
    if checksum(frame[:-1]) != frame[-1]:
        raise BackendError("the NanoKVM-USB sent a frame with a bad checksum")
    return frame[3], frame[5:-1], end


def to_mouse_range(position: int, size: int) -> int:
    """Scale a pixel position on a screen of this size to the chip's range.

    Positions off the screen are pulled back onto its edge.
    """
    if size <= 1:
        return 0
    position = min(max(position, 0), size - 1)
    return round(position * MOUSE_MAX / (size - 1))


class NanoKVMUSBBackend(Backend):
    name = "nanokvm-usb"
    capabilities = frozenset((commands.SNAPSHOT, commands.KEYBOARD, commands.KEYBOARD_MEDIA,
                              commands.MOUSE, commands.KVM_RESET, commands.VIDEO_VIEW))
    mouse_buttons = tuple(MOUSE_BUTTONS)

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.serial = settings.get_path("serial")
        self.video = settings.get_path("video")
        self.width = settings.get_int("width", 1920)
        self.height = settings.get_int("height", 1080)
        self.timeout = settings.get_float("timeout", 10.0)
        self.key_interval = settings.get_float("key_interval", KEY_INTERVAL)
        self.gst_launch = settings.get_str("gst_launch", "gst-launch-1.0")
        self.mouse_mode = settings.get_str("mouse", "absolute")
        self.mouse_step = settings.get_int("mouse_step", MOUSE_STEP)
        settings.finish()
        if self.mouse_mode not in MOUSE_MODES:
            raise ConfigError("target %r: mouse must be %s"
                              % (target, " or ".join(MOUSE_MODES)))
        if not 1 <= self.mouse_step <= MAX_MOUSE_STEP:
            raise ConfigError("target %r: mouse_step must be from 1 to %d"
                              % (target, MAX_MOUSE_STEP))
        if self.width < 1 or self.height < 1:
            raise ConfigError("target %r: width and height must be positive" % target)
        if self.key_interval < 0:
            raise ConfigError("target %r: key_interval cannot be negative" % target)

        self._fd: int | None = None
        self._buffer = b""
        # What is held down: modifier bits, other keys in the order they
        # were pressed, and mouse button bits.  Every report the chip
        # takes says the whole state, so koid keeps it.
        self._modifiers = 0
        self._keys: list[int] = []
        self._buttons = 0
        self._position = (0, 0)
        # The chip's settings, read once: they only change when someone
        # reprograms it, and reading them takes four round trips.
        self._chip: dict | None = None
        # The viewers' video, while anyone watches.  Viewers come and go
        # alongside commands, so the lock keeps one GStreamer on the
        # capture device, theirs or a snapshot's.
        self._view: MJPEGSource | None = None
        self._view_lock = threading.Lock()
        # Set by close(), after which no viewer may start the video again.
        self._closed = False
        # The rate the viewers' GStreamer captures at, None for the
        # device's own.
        self._view_rate: fractions.Fraction | None = None
        # The device's frame rates at the capture size, read once.
        self._rates: list[fractions.Fraction] | None = None

    @property
    def resource(self) -> str:
        return "nanokvm-usb:%s" % self.serial

    def describe(self) -> dict:
        description = super().describe()
        description["serial"] = str(self.serial)
        description["video"] = str(self.video)
        description["mouse"] = self.mouse_mode
        # So that a client can offer the rates before anyone watches.
        description["fps"] = [fps_number(rate) for rate in self._frame_rates()]
        return description

    @property
    def holding(self) -> bool:
        return bool(self._modifiers or self._keys or self._buttons)

    def release(self) -> None:
        # Empty reports whatever koid thinks is held, in case the target
        # saw something koid did not mean it to.
        self._send_keys(0, [])
        self._modifiers = 0
        self._keys = []
        buttons, self._buttons = self._buttons, 0
        try:
            self._send_mouse()
        except BackendError:
            self._buttons = buttons
            raise

    def close(self) -> None:
        # Waits for a viewer whose video is starting, which would otherwise
        # be left running.
        with self._view_lock:
            self._closed = True
            self._stop_view()
        self._close_port()

    def _close_port(self) -> None:
        """Close the serial port; the next command opens it again."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
            self._buffer = b""

    # ------------------------------------------------------------------
    # Serial port
    # ------------------------------------------------------------------

    def _port(self) -> int:
        if self._fd is not None:
            return self._fd
        try:
            fd = os.open(self.serial, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as error:
            raise BackendError("cannot open %s: %s" % (self.serial, error.strerror)) from error
        try:
            self._make_raw(fd)
        except (OSError, termios.error) as error:
            os.close(fd)
            raise BackendError("cannot set up %s: %s" % (self.serial, error)) from error
        self._fd = fd
        return fd

    @staticmethod
    def _make_raw(fd: int) -> None:
        """Raw bytes at 57600 baud, 8 data bits, no parity, one stop bit."""
        if not os.isatty(fd):
            return
        attributes = termios.tcgetattr(fd)
        iflag, oflag, cflag, lflag, _ispeed, _ospeed, cc = attributes
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                   | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON
                   | termios.IXOFF | termios.IXANY)
        oflag &= ~termios.OPOST
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG
                   | termios.IEXTEN)
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB | termios.CRTSCTS)
        cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
        cc[termios.VMIN] = 0
        cc[termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW,
                          [iflag, oflag, cflag, lflag, BAUD_RATE, BAUD_RATE, cc])
        termios.tcflush(fd, termios.TCIOFLUSH)

    def _command(self, command: int, data: bytes = b"", timeout: float | None = None) -> bytes:
        """Send a command and return the data of the chip's answer.

        Waits timeout seconds for the answer, or the target's timeout.
        """
        fd = self._port()
        # Anything left from before, such as an answer that came late,
        # would be taken for this one's.
        self._buffer = b""
        self._drain(fd)
        frame = encode_frame(command, data)
        try:
            written = 0
            while written < len(frame):
                select.select([], [fd], [], self.timeout)
                written += os.write(fd, frame[written:])
        except OSError as error:
            self._close_port()
            raise BackendError("cannot write to %s: %s" % (self.serial, error.strerror)) from error
        return self._answer(fd, command, self.timeout if timeout is None else timeout)

    def _drain(self, fd: int) -> None:
        while True:
            try:
                if not os.read(fd, 4096):
                    return
            except BlockingIOError:
                return
            except OSError as error:
                self._close_port()
                raise BackendError("cannot read %s: %s" % (self.serial, error.strerror)) from error

    def _answer(self, fd: int, command: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            decoded = decode_frame(self._buffer)
            if decoded is not None:
                answered, data, used = decoded
                self._buffer = self._buffer[used:]
                if answered == command | ANSWER:
                    return data
                if answered == command | ANSWER | 0x40:
                    status = data[0] if data else None
                    raise BackendError("the NanoKVM-USB refused the command: %s"
                                       % STATUS_ERRORS.get(status, "error 0x%02x" % (status or 0)))
                LOG.debug("%s: skipping answer to command 0x%02x", self.target, answered)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BackendError("the NanoKVM-USB did not answer on %s" % self.serial)
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError as error:
                self._close_port()
                raise BackendError("cannot read %s: %s" % (self.serial, error.strerror)) from error
            self._buffer += chunk

    def _checked(self, command: int, data: bytes) -> None:
        """Send a command whose answer is one status byte, and check it."""
        answer = self._command(command, data)
        status = answer[0] if answer else None
        if status != STATUS_OK:
            raise BackendError("the NanoKVM-USB refused the command: %s"
                               % STATUS_ERRORS.get(status, "error 0x%02x" % (status or 0)))

    # ------------------------------------------------------------------
    # Status and screen
    # ------------------------------------------------------------------

    def status(self) -> dict:
        info = self._command(CMD_GET_INFO)
        if len(info) < 3:
            raise BackendError("the NanoKVM-USB sent a short answer to GET_INFO")
        version = info[0] - 0x30
        leds = info[2]
        return {
            "online": True,
            "chip_version": "V%.1f" % (1.0 + version / 10),
            # Whether the target has found the keyboard and mouse.
            "usb_connected": bool(info[1]),
            "num_lock": bool(leds & 0x01),
            "caps_lock": bool(leds & 0x02),
            "scroll_lock": bool(leds & 0x04),
            # The capture device cannot say what the target sends without
            # capturing a frame, so the video is unknown; capture is the
            # size koid asks it for.
            "video": None,
            "capture": {"width": self.width, "height": self.height,
                        "fps": [fps_number(rate) for rate in self._frame_rates()]},
            "chip": self._chip_config(),
        }

    def _chip_config(self) -> dict:
        """How the chip is set up, or the error reading it.

        Read once and then remembered, as status is polled.  Only
        reported: the chip is not worth failing status over, and an error
        is tried again next time.
        """
        if self._chip is not None:
            return self._chip
        try:
            config = self._command(CMD_GET_PARA_CFG)
            if len(config) < PARA_CFG_SIZE:
                raise BackendError("the NanoKVM-USB sent a short answer to GET_PARA_CFG")
            chip = {
                "mode": config[0],
                "serial_mode": config[1],
                "address": config[2],
                "baud": int.from_bytes(config[3:7], "big"),
                # The USB IDs, unlike the other numbers, are little-endian.
                "usb_id": "%04x:%04x" % (int.from_bytes(config[11:13], "little"),
                                         int.from_bytes(config[13:15], "little")),
            }
            for name, which in USB_STRINGS:
                # The answer is which string, its length and the string.
                answer = self._command(CMD_GET_USB_STRING, bytes([which]))
                chip[name] = answer[2:2 + answer[1]].decode("ascii", "replace") \
                    if len(answer) >= 2 else ""
            self._chip = chip
            return chip
        except BackendError as error:
            return {"error": str(error)}

    def kvm_reset(self) -> None:
        self._checked(CMD_RESET, b"")
        # The target sees the keyboard and mouse go and come back, with
        # nothing held.
        self._modifiers = 0
        self._keys = []
        self._buttons = 0
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._command(CMD_GET_INFO, timeout=RESET_POLL)
                return
            except BackendError:
                if time.monotonic() >= deadline:
                    raise BackendError("the NanoKVM-USB did not come back after its reset")

    def snapshot(self) -> Snapshot:
        with self._view_lock:
            view = self._live_view()
            if view is None:
                data = self._capture()
        if view is not None:
            # The capture device is in use, so answer from the frames it
            # is already sending.
            data = view.latest(self.timeout)
        size = jpeg_size(data)
        if size is None:
            return Snapshot("jpeg", data)
        return Snapshot("jpeg", data, size[0], size[1])

    def _capture(self) -> bytes:
        """One frame from the capture device, with GStreamer."""
        if not os.access(self.video, os.F_OK):
            raise BackendError("%s does not exist" % self.video)
        if not os.access(self.video, os.R_OK | os.W_OK):
            raise BackendError("cannot open %s: permission denied (is koid in the "
                               "group that owns it, often video?)" % self.video)
        with tempfile.TemporaryDirectory(prefix="koid-") as directory:
            command = [
                self.gst_launch, "-q",
                "v4l2src", "device=%s" % self.video, "io-mode=mmap",
                "num-buffers=%d" % SNAPSHOT_FRAMES,
                "!", "image/jpeg,width=%d,height=%d" % (self.width, self.height),
                "!", "multifilesink", "location=%s" % os.path.join(directory, "frame-%05d.jpg"),
            ]
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        timeout=self.timeout)
            except FileNotFoundError as error:
                raise BackendError("cannot run %s: is GStreamer installed?"
                                   % self.gst_launch) from error
            except subprocess.TimeoutExpired as error:
                raise BackendError("GStreamer took more than %g seconds to capture %s"
                                   % (self.timeout, self.video)) from error
            frames = sorted(pathlib.Path(directory).glob("frame-*.jpg"))
            frames = [frame for frame in frames if frame.stat().st_size]
            if result.returncode != 0 or not frames:
                output = result.stdout.decode("utf-8", "replace").strip()
                raise BackendError("cannot capture %s: %s"
                                   % (self.video, output or "GStreamer wrote no frame"))
            return frames[-1].read_bytes()

    def _live_view(self) -> MJPEGSource | None:
        """The source of the viewers' frames while anyone watches.  With
        None the capture device is free.  The caller holds _view_lock."""
        view = self._view
        if view is not None and not (view.running and view.viewers):
            self._stop_view()
        return self._view

    def _stop_view(self) -> None:
        """Stop the viewers' video, if there is any.  If its last viewer
        is stopping it already, wait until its GStreamer has let go of the
        capture device.  The caller holds _view_lock."""
        if self._view is not None:
            self._view.shutdown()
            self._view = None

    def _frame_rates(self) -> list[fractions.Fraction]:
        """The capture device's frame rates at the capture size, fastest
        first, or empty if it does not say or cannot be asked now."""
        if self._rates is None:
            try:
                self._rates = frame_rates(str(self.video), self.width, self.height)
            except OSError as error:
                # Not remembered: the device may be plugged in later.
                LOG.debug("%s: cannot read the frame rates of %s: %s",
                          self.target, self.video, error)
                return []
        return self._rates

    def _capture_rate(self, fps: int | None) -> fractions.Fraction | None:
        """The rate to capture at for a viewer who wants at most fps: the
        slowest the device has that is at least fps, else its fastest.
        None if the device does not say, to leave it to choose."""
        rates = self._frame_rates()
        if not rates:
            return None
        enough = [rate for rate in rates if fps is not None and rate >= fps]
        return min(enough) if enough else rates[0]

    def _view_command(self, rate: fractions.Fraction | None) -> list[str]:
        caps = "image/jpeg,width=%d,height=%d" % (self.width, self.height)
        if rate is not None:
            caps += ",framerate=%d/%d" % (rate.numerator, rate.denominator)
        # io-mode=mmap: by default v4l2src hands each frame on as a
        # DMABUF, whose buffer the kernel maps into GStreamer page by
        # page and unmaps again for every frame, which cost 8 times
        # the CPU on a NanoPi M4 (see docs/nanokvm-usb.md).
        return [
            self.gst_launch, "-q",
            "v4l2src", "device=%s" % self.video, "io-mode=mmap",
            "!", caps,
            "!", "multipartmux", "boundary=koid",
            "!", "fdsink", "fd=1",
        ]

    def view_open(self, fps: int | None = None) -> MJPEGSource:
        # A viewer who comes while another's video starts waits here, and
        # then joins it rather than starting a second.
        with self._view_lock:
            if self._closed:
                raise BackendError("%s is closed: koid is stopping" % self.target)
            rate = self._capture_rate(fps)
            view = self._view
            if view is not None and view.join():
                if rate is None or self._view_rate is None or rate <= self._view_rate:
                    return view
                # This viewer wants more frames than the others: capture
                # faster for everyone.  The rate stays up when it leaves,
                # rather than stopping the video again.
                LOG.info("%s: capturing at %s frames a second instead of %s, for a "
                         "new viewer", self.target, fps_number(rate),
                         fps_number(self._view_rate))
                try:
                    view.restart(self._view_command(rate), self.timeout)
                except BaseException:
                    view.release()
                    raise
                self._view_rate = rate
                return view
            self._stop_view()
            if not os.access(self.video, os.R_OK | os.W_OK):
                raise BackendError("cannot read %s" % self.video)
            source = MJPEGSource(self._view_command(rate), self.target)
            source.start(self.timeout)
            self._view = source
            self._view_rate = rate
            return source

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def _send_keys(self, modifiers: int, pressed: list[int]) -> None:
        if len(pressed) > MAX_KEYS:
            raise InvalidRequest("the NanoKVM-USB can hold at most %d keys besides "
                                 "the modifiers" % MAX_KEYS)
        report = bytes([modifiers, 0] + pressed + [0] * (MAX_KEYS - len(pressed)))
        self._checked(CMD_KEYBOARD, report)
        time.sleep(self.key_interval)

    def _send_held_keys(self) -> None:
        self._send_keys(self._modifiers, self._keys)

    def type_text(self, text: str) -> None:
        for character in text:
            if character not in keys.CHARACTERS:
                raise InvalidRequest("cannot type %r on a US keyboard" % character)
        shift = 1 << (keys.LEFT_SHIFT - keys.LEFT_CTRL)
        for character in text:
            usage, needs_shift = keys.CHARACTERS[character]
            modifiers = self._modifiers | (shift if needs_shift else 0)
            others = [key for key in self._keys if key != usage]
            if usage in self._keys:
                # The target only types a key it sees go down, so let go
                # of a held one first; it is held again afterwards.
                self._send_keys(self._modifiers, others)
            self._send_keys(modifiers, others + [usage])
            self._send_held_keys()

    def press(self, combinations: list[list[int]]) -> None:
        for usages in combinations:
            for usage in usages:
                self._hold(usage)
                self._send_held_keys()
            for usage in reversed(usages):
                self._release(usage)
                self._send_held_keys()

    def _hold(self, usage: int) -> None:
        if usage in keys.MODIFIERS:
            self._modifiers |= 1 << (usage - keys.LEFT_CTRL)
        elif usage not in self._keys:
            if len(self._keys) >= MAX_KEYS:
                raise InvalidRequest("the NanoKVM-USB can hold at most %d keys besides "
                                     "the modifiers" % MAX_KEYS)
            self._keys.append(usage)

    def _release(self, usage: int) -> None:
        if usage in keys.MODIFIERS:
            self._modifiers &= ~(1 << (usage - keys.LEFT_CTRL))
        elif usage in self._keys:
            self._keys.remove(usage)

    def key_down(self, usage: int) -> None:
        self._hold(usage)
        self._send_held_keys()

    def key_up(self, usage: int) -> None:
        self._release(usage)
        self._send_held_keys()

    def media_press(self, names: list[str]) -> None:
        for name in names:
            if name not in MEDIA_BITS:
                raise Unsupported("the NanoKVM-USB has no %s key" % name)
        for name in names:
            report, index, bit = MEDIA_BITS[name]
            pressed = bytearray(REPORT_SIZES[report])
            pressed[index] = 1 << bit
            self._checked(CMD_KEYBOARD_MEDIA, bytes([report]) + bytes(pressed))
            time.sleep(self.key_interval)
            self._checked(CMD_KEYBOARD_MEDIA, bytes([report]) + bytes(REPORT_SIZES[report]))
            time.sleep(self.key_interval)

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------

    def _send_mouse(self, wheel: int = 0) -> None:
        if self.mouse_mode == "relative":
            self._send_relative(0, 0, wheel)
            return
        x = to_mouse_range(self._position[0], self.width)
        y = to_mouse_range(self._position[1], self.height)
        data = bytes([0x02, self._buttons]) + x.to_bytes(2, "little") \
            + y.to_bytes(2, "little") + bytes([wheel & 0xFF])
        self._checked(CMD_MOUSE_ABSOLUTE, data)

    def _send_relative(self, dx: int, dy: int, wheel: int = 0) -> None:
        data = bytes([0x01, self._buttons, dx & 0xFF, dy & 0xFF, wheel & 0xFF])
        self._checked(CMD_MOUSE_RELATIVE, data)

    def _move_relative(self, dx: int, dy: int, step: int) -> None:
        """Move by (dx, dy) in reports of at most step on each axis."""
        while dx or dy:
            x = max(-step, min(step, dx))
            y = max(-step, min(step, dy))
            self._send_relative(x, y)
            dx -= x
            dy -= y

    def mouse_move(self, x: int, y: int) -> None:
        if self.mouse_mode == "absolute":
            self._position = (x, y)
            self._send_mouse()
            return
        x = min(max(x, 0), self.width - 1)
        y = min(max(y, 0), self.height - 1)
        if self._buttons:
            # Dragging: going by the corner would drag there too, so move
            # on from where the last move left the pointer.
            self._move_relative(x - self._position[0], y - self._position[1],
                                self.mouse_step)
        else:
            # A relative mouse cannot tell where the pointer is, so push
            # it into the top-left corner first, by more than the whole
            # screen, and count from there.
            self._move_relative(-self.width, -self.height, MAX_MOUSE_STEP)
            self._move_relative(x, y, self.mouse_step)
        self._position = (x, y)

    def mouse_click(self, button: str, count: int, x: int | None, y: int | None) -> None:
        if x is not None:
            self.mouse_move(x, y)
        bit = MOUSE_BUTTONS[button]
        for click in range(count):
            if click:
                time.sleep(CLICK_INTERVAL)
            self._buttons |= bit
            self._send_mouse()
            self._buttons &= ~bit
            self._send_mouse()

    def mouse_down(self, button: str) -> None:
        self._buttons |= MOUSE_BUTTONS[button]
        self._send_mouse()

    def mouse_up(self, button: str) -> None:
        self._buttons &= ~MOUSE_BUTTONS[button]
        self._send_mouse()

    def mouse_scroll(self, notches: int) -> None:
        # Positive scrolls up, as with a USB wheel.
        remaining = notches
        while remaining:
            step = max(-MAX_WHEEL_STEP, min(MAX_WHEEL_STEP, remaining))
            self._send_mouse(step)
            remaining -= step
