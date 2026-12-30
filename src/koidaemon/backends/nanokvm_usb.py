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

import logging
import os
import pathlib
import select
import subprocess
import tempfile
import termios
import time

from koidaemon import commands
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.backends.reports import ReportKeyboard, ReportMouse
from koidaemon.errors import BackendError, ConfigError, Unsupported
from koidaemon.images import jpeg_size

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

# Absolute mouse positions go from 0 to this, whatever the screen size.
MOUSE_MAX = 4095

# How long each keyboard report stands before the next, by default.  The
# chip passes reports on as fast as they come, and UEFI on a Radxa Dragon
# Q8B missed some key presses with less than 50 ms between reports.
KEY_INTERVAL = 0.05

# The MS2130's first frames after it is opened can be dark or torn, so
# this many are captured and the last kept.
SNAPSHOT_FRAMES = 5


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


class NanoKVMUSBBackend(ReportKeyboard, ReportMouse, Backend):
    name = "nanokvm-usb"
    device_name = "the NanoKVM-USB"
    mouse_max = MOUSE_MAX
    capabilities = frozenset((commands.SNAPSHOT, commands.KEYBOARD, commands.KEYBOARD_MEDIA,
                              commands.MOUSE, commands.KVM_RESET))

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.serial = settings.get_path("serial")
        self.video = settings.get_path("video")
        self.width = settings.get_int("width", 1920)
        self.height = settings.get_int("height", 1080)
        self.timeout = settings.get_float("timeout", 10.0)
        self.key_interval = settings.get_float("key_interval", KEY_INTERVAL)
        self.gst_launch = settings.get_str("gst_launch", "gst-launch-1.0")
        self._take_mouse_settings(settings)
        settings.finish()
        if self.width < 1 or self.height < 1:
            raise ConfigError("target %r: width and height must be positive" % target)
        if self.key_interval < 0:
            raise ConfigError("target %r: key_interval cannot be negative" % target)

        self._fd: int | None = None
        self._buffer = b""
        # The chip's settings, read once: they only change when someone
        # reprograms it, and reading them takes four round trips.
        self._chip: dict | None = None

    @property
    def resource(self) -> str:
        return "nanokvm-usb:%s" % self.serial

    def describe(self) -> dict:
        description = super().describe()
        description["serial"] = str(self.serial)
        description["video"] = str(self.video)
        description["mouse"] = self.mouse_mode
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
            self.close()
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
                self.close()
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
                self.close()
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
            "capture": {"width": self.width, "height": self.height},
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
        if not os.access(self.video, os.F_OK):
            raise BackendError("%s does not exist" % self.video)
        if not os.access(self.video, os.R_OK | os.W_OK):
            raise BackendError("cannot open %s: permission denied (is koid in the "
                               "group that owns it, often video?)" % self.video)
        with tempfile.TemporaryDirectory(prefix="koid-") as directory:
            command = [
                self.gst_launch, "-q",
                "v4l2src", "device=%s" % self.video, "num-buffers=%d" % SNAPSHOT_FRAMES,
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
            data = frames[-1].read_bytes()
        size = jpeg_size(data)
        if size is None:
            return Snapshot("jpeg", data)
        return Snapshot("jpeg", data, size[0], size[1])

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------

    def _write_keys(self, report: bytes) -> None:
        self._checked(CMD_KEYBOARD, report)
        time.sleep(self.key_interval)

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

    def _write_absolute(self, buttons: int, x: int, y: int, wheel: int) -> None:
        self._checked(CMD_MOUSE_ABSOLUTE, bytes([0x02, buttons]) + x.to_bytes(2, "little")
                      + y.to_bytes(2, "little") + bytes([wheel & 0xFF]))

    def _write_relative(self, buttons: int, dx: int, dy: int, wheel: int) -> None:
        self._checked(CMD_MOUSE_RELATIVE,
                      bytes([0x01, buttons, dx & 0xFF, dy & 0xFF, wheel & 0xFF]))
