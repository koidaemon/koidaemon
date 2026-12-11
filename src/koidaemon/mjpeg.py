# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""JPEG frames shared by everyone watching a target.

A KVM's capture device serves one reader, so everyone watching a target
has to share one source of frames.  A FrameSource keeps the latest frame
and hands every frame to each viewer, and stops when the last viewer
leaves.  MJPEGSource's frames come from a process that writes them as
multipart output (for GStreamer, "... ! multipartmux boundary=koid !
fdsink fd=1"); a backend can make its own FrameSource from another source.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time

from koidaemon.errors import BackendError

LOG = logging.getLogger(__name__)

# A part's headers are small; anything longer is not multipart output.
MAX_HEADERS = 4096
# The largest frame to accept, far above a 1080p JPEG.
MAX_FRAME = 32 * 1024 * 1024
# How long a viewer waits for a frame before giving up on the stream.
FRAME_TIMEOUT = 10.0
# Every JPEG starts with this (SOI, start of image).
JPEG_START = b"\xff\xd8"


def read_part(stream) -> bytes | None:
    """The body of the next part of multipart output with Content-Length
    headers, or None at its end."""
    length = None
    seen = 0
    while True:
        line = stream.readline(MAX_HEADERS)
        if not line:
            return None
        seen += len(line)
        if seen > MAX_HEADERS:
            raise ValueError("multipart headers too long")
        line = line.strip()
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
        elif not line and length is not None:
            break
        # Anything else is the boundary line, other headers, or the blank
        # line after the previous body.
    if not 0 < length <= MAX_FRAME:
        raise ValueError("bad frame length %d" % length)
    body = stream.read(length)
    if len(body) != length:
        return None
    return body


class FrameSource:
    """Frames for viewers.  A subclass gets them with publish() and
    finish(), and stops getting them in _stop().  It starts with one
    viewer, the one who opened it."""

    # How long viewers wait for a frame before giving up on the source.
    frame_timeout = FRAME_TIMEOUT

    def __init__(self, name: str) -> None:
        self._name = name
        self._changed = threading.Condition()
        self._frame: bytes | None = None
        self._sequence = 0
        self._done = False
        self._viewers = 1

    @property
    def running(self) -> bool:
        return not self._done

    @property
    def viewers(self) -> int:
        """How many are watching."""
        with self._changed:
            return self._viewers

    def publish(self, frame: bytes) -> None:
        with self._changed:
            self._frame = frame
            self._sequence += 1
            self._changed.notify_all()

    def finish(self) -> None:
        """No more frames will come."""
        with self._changed:
            self._done = True
            self._changed.notify_all()

    def join(self) -> bool:
        """Add a viewer.  False if the source has stopped, so a new
        one is needed."""
        with self._changed:
            if self._done or self._viewers == 0:
                return False
            self._viewers += 1
            return True

    def release(self) -> None:
        """A viewer has gone; stop after the last one."""
        with self._changed:
            self._viewers -= 1
            last = self._viewers <= 0
        if last:
            self._stop()

    def shutdown(self) -> None:
        """Stop now, whoever is still watching, and return once stopped."""
        self._stop()

    def latest(self, timeout: float) -> bytes:
        """The newest frame, waiting for the first if there is none."""
        with self._changed:
            self._changed.wait_for(lambda: self._frame is not None or self._done, timeout)
            if self._frame is None:
                raise BackendError("no video frame from %s within %g seconds "
                                   "(did it stop, or is nothing plugged in?)"
                                   % (self._name, timeout))
            return self._frame

    def frames(self, timeout: float | None = None, fps: int | None = None):
        """Yield each new frame, until the source stops or none comes
        within timeout seconds (frame_timeout by default).  With fps,
        yield at most that many a second, each the newest when its turn
        comes."""
        if timeout is None:
            timeout = self.frame_timeout
        interval = 1 / fps if fps else 0.0
        seen = 0
        # When the next frame may go, with fps.
        due = None
        while True:
            with self._changed:
                if due is not None:
                    self._changed.wait_for(lambda: self._done, due - time.monotonic())
                self._changed.wait_for(lambda: self._sequence != seen or self._done, timeout)
                if self._sequence == seen:
                    return
                seen = self._sequence
                frame = self._frame
            if interval:
                now = time.monotonic()
                # Keep to the beat while frames come faster than fps, but
                # after a pause start again from now, rather than sending
                # the frames missed in a burst.
                due = due + interval if due is not None and now < due + interval \
                    else now + interval
            yield frame

    def _stop(self) -> None:
        """Let go of whatever the frames come from, then finish(): once a
        source is no longer running, another may take its place."""
        self.finish()


class MJPEGSource(FrameSource):
    def __init__(self, command: list[str], name: str) -> None:
        super().__init__(name)
        self._command = command
        self._process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        # Held while the process is swapped or stopped.
        self._process_lock = threading.Lock()

    def start(self, timeout: float) -> None:
        """Run the process and wait for its first frame."""
        with self._process_lock:
            self._spawn()
        try:
            self.latest(timeout)
        except BaseException:
            self._stop()
            raise

    def restart(self, command: list[str], timeout: float) -> None:
        """Run command in place of the process, for the same viewers, and
        wait for its first frame.  The old process stops first, as a
        capture device serves one reader, so the viewers miss the frames
        in between.  If the new one sends none, the video ends."""
        with self._process_lock:
            if self._done:
                raise BackendError("the video of %s has ended" % self._name)
            # Its reader sees it is no longer the process, and leaves the
            # video running when it ends.
            old, self._process = self._process, None
            reader = self._reader
        self._end(old)
        if reader is not None:
            # Frames still in the pipe are not the new process's.
            reader.join(timeout=5)
        with self._changed:
            seen = self._sequence
        with self._process_lock:
            if self._done:
                raise BackendError("the video of %s has ended" % self._name)
            self._command = command
            try:
                self._spawn()
            except BaseException:
                self.finish()
                raise
        with self._changed:
            self._changed.wait_for(lambda: self._sequence != seen or self._done, timeout)
            if self._sequence != seen:
                return
        self.shutdown()
        raise BackendError("no video frame from %s within %g seconds of starting it again"
                           % (self._name, timeout))

    def _spawn(self) -> None:
        """Start the process, and a thread reading it.  The caller holds
        _process_lock."""
        try:
            process = subprocess.Popen(self._command, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise BackendError("cannot run %s: %s" % (self._command[0], error.strerror)) \
                from error
        self._process = process
        self._reader = threading.Thread(target=self._read, args=(process,),
                                        name="koid-mjpeg-%s" % self._name, daemon=True)
        self._reader.start()

    def _read(self, process: subprocess.Popen) -> None:
        stream = process.stdout
        try:
            while True:
                frame = read_part(stream)
                if frame is None:
                    break
                if not frame.startswith(JPEG_START):
                    # The MS2130's first frame after it is opened is the
                    # tail of one: a viewer would get a broken first
                    # picture, and a snapshot taken from it a torn one.
                    LOG.debug("%s: dropped a frame that is not a whole JPEG", self._name)
                    continue
                self.publish(frame)
        except (ValueError, OSError) as error:
            LOG.warning("%s: the video stream broke: %s", self._name, error)
        finally:
            with self._process_lock:
                replaced = process is not self._process
            if not replaced:
                # The end of its output is not yet the end of the process.
                self._end(process)
                self.finish()

    def _stop(self) -> None:
        # A process that is still exiting still has the capture device, so
        # the source runs until it has gone.
        with self._process_lock:
            process = self._process
        self._end(process)
        self.finish()

    @staticmethod
    def _end(process: subprocess.Popen | None) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
