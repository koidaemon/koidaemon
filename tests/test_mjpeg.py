# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import io
import sys
import threading
import time

import pytest

from koidaemon.errors import BackendError
from koidaemon.mjpeg import FrameSource, MJPEGSource, read_part

PART = b"\r\n--koid\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s"

# Writes frames JPEG_START + "frame0", "frame1" ... then waits to be stopped.
SCRIPT = """
import sys, time
%(before)s
for number in range(%(count)d):
    body = b"\\xff\\xd8frame%%d" %% number
    sys.stdout.buffer.write(b"\\r\\n--koid\\r\\nContent-Type: image/jpeg\\r\\n"
                            b"Content-Length: %%d\\r\\n\\r\\n%%s" %% (len(body), body))
    sys.stdout.buffer.flush()
%(after)s
"""


def make_source(tmp_path, count=3, after="time.sleep(60)", before=""):
    script = tmp_path / "frames.py"
    script.write_text(SCRIPT % {"count": count, "after": after, "before": before})
    return MJPEGSource([sys.executable, str(script)], "board")


def test_read_part():
    stream = io.BytesIO(PART % (3, b"abc") + PART % (2, b"de"))
    assert read_part(stream) == b"abc"
    assert read_part(stream) == b"de"
    assert read_part(stream) is None


def test_read_part_with_a_short_body():
    assert read_part(io.BytesIO(PART % (10, b"abc"))) is None


@pytest.mark.parametrize("length", [0, 99999999999])
def test_read_part_with_a_bad_length(length):
    with pytest.raises(ValueError, match="length"):
        read_part(io.BytesIO(PART % (length, b"")))


def test_viewers_share_one_process(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    try:
        assert source.viewers == 1
        assert source.join()
        assert source.viewers == 2
        assert source.latest(1) == b"\xff\xd8frame0"
        assert next(source.frames()) == b"\xff\xd8frame0"
        source.release()
        # One viewer is left, so it still runs.
        assert source.viewers == 1
        assert source.running
    finally:
        source.release()
    assert not source.running
    assert not source.join()


def test_frames_end_with_the_process(tmp_path):
    source = make_source(tmp_path, count=3, after="")
    source.start(5)
    frames = list(source.frames())
    assert frames[-1] == b"\xff\xd8frame2"
    assert frames == sorted(frames)
    assert not source.join()
    source.release()


def test_frames_that_are_not_whole_jpegs_are_dropped(tmp_path):
    # As the MS2130's first frame: the tail of one.
    torn = (r'sys.stdout.buffer.write(b"\r\n--koid\r\nContent-Length: 4\r\n\r\n'
            r'\x14\x00\xff\xd9"); sys.stdout.buffer.flush()')
    source = make_source(tmp_path, count=0, after="", before=torn)
    with pytest.raises(BackendError, match="no video frame"):
        source.start(5)


def test_the_last_viewer_stops_the_process(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    process = source._process
    source.release()
    assert process.poll() is not None


def slow_to_exit(tmp_path) -> MJPEGSource:
    """A source whose process ends its output as soon as it is told to
    stop, but takes a while to exit."""
    return make_source(tmp_path, count=1, before="""
import os, signal
def stop(*args):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.close(1)
    time.sleep(0.5)
    os._exit(0)
signal.signal(signal.SIGTERM, stop)
""")


@pytest.mark.parametrize("stop", ["release", "shutdown"])
def test_a_source_runs_until_its_process_has_gone(tmp_path, stop):
    source = slow_to_exit(tmp_path)
    source.start(5)
    process = source._process
    stopping = threading.Thread(target=getattr(source, stop))
    stopping.start()
    # However it notices, whoever sees it stopped can use the device.
    deadline = time.monotonic() + 5
    while source.running:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert process.poll() is not None
    stopping.join(5)
    assert not stopping.is_alive()


def test_start_fails_without_a_frame(tmp_path):
    source = make_source(tmp_path, count=0, after="")
    with pytest.raises(BackendError, match="no video frame"):
        source.start(5)
    assert not source.running


def test_start_fails_without_the_command(tmp_path):
    source = MJPEGSource([str(tmp_path / "missing")], "board")
    with pytest.raises(BackendError, match="cannot run"):
        source.start(1)



def test_a_frame_source_gives_its_newest_frames_until_it_finishes():
    source = FrameSource("board")
    source.publish(b"\xff\xd8one")
    frames = source.frames(timeout=1)
    assert next(frames) == b"\xff\xd8one"
    source.publish(b"\xff\xd8two")
    assert next(frames) == b"\xff\xd8two"
    source.finish()
    assert list(frames) == []


def test_a_viewer_of_a_quiet_source_gives_up():
    source = FrameSource("board")
    with pytest.raises(BackendError, match="no video frame from board"):
        source.latest(0.05)
    assert list(source.frames(timeout=0.05)) == []
    assert source.running


def test_a_viewer_gets_at_most_fps_frames_a_second():
    source = FrameSource("board")
    stop = threading.Event()

    def publish():
        number = 0
        while not stop.is_set():
            source.publish(b"%d" % number)
            number += 1
            time.sleep(0.002)

    thread = threading.Thread(target=publish)
    thread.start()
    times, frames = [], []
    try:
        for frame in source.frames(timeout=1, fps=20):
            times.append(time.monotonic())
            frames.append(int(frame))
            if len(frames) == 11:
                break
    finally:
        stop.set()
        thread.join()
    # Ten gaps of a twentieth of a second, each to the newest frame.
    assert 0.45 <= times[-1] - times[0] < 0.7
    assert frames == sorted(frames)
    assert frames[-1] - frames[0] > 50


def test_a_slowed_viewer_stops_with_its_source():
    source = FrameSource("board")
    source.publish(b"\xff\xd8one")
    frames = source.frames(timeout=5, fps=1)
    assert next(frames) == b"\xff\xd8one"
    started = time.monotonic()
    threading.Timer(0.1, source.finish).start()
    assert list(frames) == []
    # Not after the rest of the second.
    assert time.monotonic() - started < 0.5


def command(tmp_path, name, count=3, after="time.sleep(60)", before=""):
    script = tmp_path / name
    script.write_text(SCRIPT % {"count": count, "after": after, "before": before})
    return [sys.executable, str(script)]


def test_a_restart_keeps_the_viewers(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    frames = source.frames(timeout=5)
    assert next(frames) == b"\xff\xd8frame0"
    old = source._process
    source.restart(command(tmp_path, "new.py", count=1), 5)
    assert old.poll() is not None
    assert source.running and source.viewers == 1
    assert next(frames) == b"\xff\xd8frame0"
    assert source._process is not old
    source.release()
    assert not source.running


def test_a_restart_that_sends_nothing_ends_the_video(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    with pytest.raises(BackendError, match="of starting it again"):
        source.restart(command(tmp_path, "quiet.py", count=0), 0.5)
    assert not source.running


def test_a_restart_that_cannot_run_ends_the_video(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    with pytest.raises(BackendError, match="cannot run"):
        source.restart([str(tmp_path / "missing")], 1)
    assert not source.running


def test_no_restart_once_the_video_has_ended(tmp_path):
    source = make_source(tmp_path, count=1)
    source.start(5)
    source.shutdown()
    with pytest.raises(BackendError, match="has ended"):
        source.restart(command(tmp_path, "new.py"), 1)
