# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""Backend for a capture device on koid's machine, such as a USB HDMI
grabber: a picture and nothing else.

Configuration, usually as the video of a target whose own backend has none
(see koidaemon.backends.parts):

    [targets.board-a.video]
    backend = "v4l2"
    device = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_XXXX-video-index0"
    width = 1920                        # optional; capture size
    height = 1080                       # optional
    timeout = 10                        # optional; seconds
    gst_launch = "gst-launch-1.0"       # optional; GStreamer's command
"""

from __future__ import annotations

import os

from koidaemon import commands
from koidaemon.backends.base import Backend, Settings, Snapshot
from koidaemon.capture import V4L2Capture


class V4L2Backend(Backend):
    name = "v4l2"
    capabilities = frozenset((commands.SNAPSHOT,))
    # A cable has one other end.
    one_target = True

    def __init__(self, target: str, settings: Settings) -> None:
        super().__init__(target, settings)
        self.capture = V4L2Capture(settings, "device", settings.get_float("timeout", 10.0))
        settings.finish()
        self.picture_size = (self.capture.width, self.capture.height)

    @property
    def resource(self) -> str:
        return "v4l2:%s" % self.capture.device

    def describe(self) -> dict:
        description = super().describe()
        description["device"] = str(self.capture.device)
        return description

    def status(self) -> dict:
        return {
            "online": os.path.exists(self.capture.device),
            # Unknown: see V4L2Capture.status().
            "video": None,
            "capture": self.capture.status(),
        }

    def snapshot(self) -> Snapshot:
        return self.capture.snapshot()
