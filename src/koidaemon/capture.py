# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""The picture from a V4L2 capture device, such as a USB HDMI grabber, for
backends whose target's screen is plugged into one.

GStreamer captures it, as MJPEG.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile

from koidaemon.backends.base import Settings, Snapshot
from koidaemon.errors import BackendError, ConfigError
from koidaemon.images import jpeg_size

# The MS2130's first frames after it is opened can be dark or torn, so
# this many are captured and the last with a picture kept.
SNAPSHOT_FRAMES = 5

JPEG_START = b"\xff\xd8"
# A start and an end marker with nothing between them.
JPEG_EMPTY = b"\xff\xd8\xff\xd9"


def has_picture(frame: bytes) -> bool:
    """False for what capture devices send besides pictures.  The MS2130's
    first frame after it is opened is the tail of one, without its start.
    An MS2109 that offers 60 frames a second but captures 30 sends an
    empty JPEG in place of every other one."""
    return frame.startswith(JPEG_START) and not frame.startswith(JPEG_EMPTY)


class V4L2Capture:
    def __init__(self, settings: Settings, key: str, timeout: float) -> None:
        """Takes the capture device from the setting called key, and width,
        height and gst_launch."""
        self.timeout = timeout
        self.device = settings.get_path(key)
        self.width = settings.get_int("width", 1920)
        self.height = settings.get_int("height", 1080)
        self.gst_launch = settings.get_str("gst_launch", "gst-launch-1.0")
        if self.width < 1 or self.height < 1:
            raise ConfigError("%s: width and height must be positive" % settings.where)

    def status(self) -> dict:
        """What koid asks the device for: not what the target sends, which
        it cannot tell without capturing a frame."""
        return {"width": self.width, "height": self.height}

    def snapshot(self) -> Snapshot:
        if not os.access(self.device, os.F_OK):
            raise BackendError("%s does not exist" % self.device)
        if not os.access(self.device, os.R_OK | os.W_OK):
            raise BackendError("cannot open %s: permission denied (is koid in the "
                               "group that owns it, often video?)" % self.device)
        with tempfile.TemporaryDirectory(prefix="koid-") as directory:
            command = [
                self.gst_launch, "-q",
                "v4l2src", "device=%s" % self.device, "num-buffers=%d" % SNAPSHOT_FRAMES,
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
                                   % (self.timeout, self.device)) from error
            frames = sorted(pathlib.Path(directory).glob("frame-*.jpg"))
            frames = [frame for frame in frames if frame.stat().st_size]
            if result.returncode != 0 or not frames:
                output = result.stdout.decode("utf-8", "replace").strip()
                raise BackendError("cannot capture %s: %s"
                                   % (self.device, output or "GStreamer wrote no frame"))
            pictures = filter(has_picture, (frame.read_bytes() for frame in reversed(frames)))
            data = next(pictures, None)
            if data is None:
                raise BackendError("%s sent no picture in %d frames"
                                   % (self.device, len(frames)))
        size = jpeg_size(data)
        if size is None:
            return Snapshot("jpeg", data)
        return Snapshot("jpeg", data, size[0], size[1])
