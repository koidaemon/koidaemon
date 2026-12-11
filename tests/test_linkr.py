# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import ssl

import pytest

from koidaemon import keys
from koidaemon.backends import linkr
from koidaemon.backends.base import Settings
from koidaemon.errors import BackendError, ConfigError, InvalidRequest, Unsupported

from fake_kvmd import make_jpeg
from fake_linkr import FakeLinkr


def make_backend(tmp_path, url, token="radxa_linkr_secret", **settings) -> linkr.LinkrBackend:
    (tmp_path / "token").write_text(token + "\n")
    values = {"url": url, "token_file": "token", **settings}
    return linkr.LinkrBackend("board", Settings("board", values, tmp_path))


@pytest.fixture
def device():
    with FakeLinkr() as fake:
        yield fake


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    """What the backend slept, in seconds, without sleeping."""
    slept = []
    monkeypatch.setattr(linkr.time, "sleep", slept.append)
    return slept


@pytest.fixture
def backend(tmp_path, device):
    return make_backend(tmp_path, device.url)


def unpaced(events):
    """Several events without the delays between them, checking each is
    followed by one; a single event goes alone."""
    if len(events) == 1:
        return events
    assert events[1::2] == [["delay", linkr.EVENT_DELAY_MS]] * (len(events) // 2)
    return events[0::2]


# ----------------------------------------------------------------------
# Settings and connection
# ----------------------------------------------------------------------

def test_settings(tmp_path):
    backend = make_backend(tmp_path, "https://linkr.lab/", timeout=5)
    assert backend.url == "https://linkr.lab"
    assert backend.token == "radxa_linkr_secret"
    assert backend.resource == "linkr:https://linkr.lab"
    assert backend.describe()["url"] == "https://linkr.lab"
    assert "storage.cdrom" not in backend.describe()["capabilities"]
    assert backend._tls.verify_mode == ssl.CERT_REQUIRED


def test_plain_http_is_warned_about(tmp_path, caplog):
    make_backend(tmp_path, "http://linkr.lab")
    assert "plain http" in caplog.text
    caplog.clear()
    make_backend(tmp_path, "https://linkr.lab")
    assert "plain http" not in caplog.text


def test_bad_url(tmp_path):
    with pytest.raises(ConfigError, match="must start with https://"):
        make_backend(tmp_path, "linkr.lab")


def test_tls_check_can_be_turned_off(tmp_path):
    backend = make_backend(tmp_path, "https://linkr.lab", verify_tls=False)
    assert backend._tls.verify_mode == ssl.CERT_NONE


def test_unknown_setting(tmp_path):
    with pytest.raises(ConfigError, match="unknown settings colour"):
        make_backend(tmp_path, "https://linkr.lab", colour="red")


def test_wrong_token(tmp_path, device):
    backend = make_backend(tmp_path, device.url, token="radxa_linkr_wrong")
    with pytest.raises(BackendError, match="refused the access token"):
        backend.status()


def test_unreachable(tmp_path):
    backend = make_backend(tmp_path, "http://127.0.0.1:1")
    with pytest.raises(BackendError, match="cannot reach"):
        backend.status()


def test_command_fails(device, backend):
    device.control_answer = {"code": 1, "data": None, "message": "HID not ready"}
    with pytest.raises(BackendError, match="HID not ready"):
        backend.key_down(keys.usage_for_name("a"))


# ----------------------------------------------------------------------
# Status and snapshot
# ----------------------------------------------------------------------

def test_status(device, backend):
    assert backend.status() == {"online": True, "video": None}
    assert device.controls == [[["delay", 0]]]
    assert device.snapshots == 0
    # The last snapshot's size may be out of date, so it is not reported.
    backend.snapshot()
    assert backend.status()["video"] is None


def test_snapshot(device, backend):
    device.screen = (1280, 720)
    snapshot = backend.snapshot()
    assert snapshot.format == "jpeg"
    assert snapshot.data == make_jpeg(1280, 720)
    assert (snapshot.width, snapshot.height) == (1280, 720)
    assert device.headers[0]["Authorization"] == "token radxa_linkr_secret"


def test_snapshot_that_is_not_a_jpeg(device, backend):
    device.snapshot_data = b"\x89PNG"
    with pytest.raises(BackendError, match="not a JPEG"):
        backend.snapshot()


def test_snapshot_with_no_video(device, backend):
    device.snapshot_data = b'{"code":1,"message":"snapshot failed"}'
    with pytest.raises(BackendError, match="snapshot failed"):
        backend.snapshot()


# ----------------------------------------------------------------------
# Keyboard
# ----------------------------------------------------------------------

def test_type_text(device, backend, slept):
    backend.type_text("root\n")
    assert device.controls == [[["text", "root\n"]]]
    # The Linkr answers before it types, so koid waits for it.
    assert slept == [linkr.TEXT_PAUSE_MS / 1000]


def test_type_long_text(device, backend, slept):
    text = "x" * 65
    backend.type_text(text)
    assert device.controls == [[
        ["text", "x" * 30], ["delay", 1000], ["text", "x" * 30], ["delay", 1000],
        ["text", "x" * 5],
    ]]
    # Both pauses, and one for the last chunk.
    assert slept == [3.0]


def test_type_very_long_text_in_several_requests(device, backend, slept):
    backend.type_text("y" * 300)
    assert len(device.controls) == 2
    typed = "".join(event[1] for events in device.controls for event in events
                    if event[0] == "text")
    assert typed == "y" * 300
    # Each request is typed before the next is sent.
    assert slept == [8.0, 2.0]


def test_type_text_it_cannot(device, backend):
    with pytest.raises(InvalidRequest, match="cannot type"):
        backend.type_text("café")
    assert device.controls == []


def test_press(device, backend, slept):
    backend.press([keys.parse_combination("ctrl+alt+delete"), [keys.usage_for_name("enter")]])
    # Spaced out, as a Linkr loses keys sent back to back.
    assert [unpaced(events) for events in device.controls] == [[
        ["keyboard", "ControlLeft", True], ["keyboard", "AltLeft", True],
        ["keyboard", "Delete", True], ["keyboard", "Delete", False],
        ["keyboard", "AltLeft", False], ["keyboard", "ControlLeft", False],
        ["keyboard", "Enter", True], ["keyboard", "Enter", False],
    ]]
    # koid waits for the Linkr to play them before it answers.
    assert slept == [8 * linkr.EVENT_DELAY_MS / 1000]


def test_down_and_up(device, backend):
    backend.key_down(keys.usage_for_name("rshift"))
    assert backend.holding
    backend.key_up(keys.usage_for_name("rshift"))
    assert not backend.holding
    assert device.controls == [[["keyboard", "ShiftRight", True]],
                               [["keyboard", "ShiftRight", False]]]


def test_release_lets_go_of_keys_and_buttons(device, backend):
    backend._screen = (1920, 1080)
    backend.key_down(keys.usage_for_name("ctrl"))
    backend.key_down(keys.usage_for_name("a"))
    backend.mouse_down("left")
    device.controls.clear()
    backend.release()
    assert not backend.holding
    assert [unpaced(events) for events in device.controls] == [
        [["keyboard", "KeyA", False], ["keyboard", "ControlLeft", False]],
        [["mouse_abs", 0, 0.0, 0.0, 0, 0]],
    ]


def test_release_with_nothing_held_sends_nothing(device, backend):
    backend.release()
    assert device.controls == []


def test_media_keys(device, backend):
    assert "keyboard.media" in backend.capabilities
    backend.media_press(["AudioVolumeUp", "Power"])
    assert [unpaced(events) for events in device.controls] == [[
        ["keyboard", "AudioVolumeUp", True], ["keyboard", "AudioVolumeUp", False],
        ["keyboard", "Power", True], ["keyboard", "Power", False],
    ]]


def test_media_keys_it_lacks_are_refused_before_any_is_pressed(device, backend):
    with pytest.raises(Unsupported, match="cannot press MediaPlayPause, Sleep"):
        backend.media_press(["AudioVolumeMute", "MediaPlayPause", "Sleep"])
    assert device.controls == []


# ----------------------------------------------------------------------
# Mouse
# ----------------------------------------------------------------------

def test_move_takes_a_snapshot_for_the_screen_size(device, backend):
    device.screen = (1001, 501)
    backend.mouse_move(500, 500)
    backend.mouse_move(2000, -3)
    assert device.snapshots == 1
    assert device.controls == [[["mouse_abs", 0, 0.5, 1.0, 0, 0]],
                               [["mouse_abs", 0, 1.0, 0.0, 0, 0]]]


def test_click(device, backend):
    backend.snapshot()
    backend.mouse_click("left", 2, 0, 1079)
    assert [unpaced(events) for events in device.controls] == [
        [["mouse_abs", 0, 0.0, 1.0, 0, 0]],
        [["mouse_abs", 1, 0.0, 1.0, 0, 0], ["mouse_abs", 0, 0.0, 1.0, 0, 0]],
        [["mouse_abs", 1, 0.0, 1.0, 0, 0], ["mouse_abs", 0, 0.0, 1.0, 0, 0]],
    ]


def test_click_where_the_pointer_is_needs_no_snapshot(device, backend):
    backend.mouse_click("right", 1, None, None)
    assert device.snapshots == 0
    assert [unpaced(events) for events in device.controls] == [[["mouse_abs", 2, 0.0, 0.0, 0, 0],
                                ["mouse_abs", 0, 0.0, 0.0, 0, 0]]]


def test_down_and_up_buttons(device, backend):
    backend.mouse_down("left")
    backend.mouse_down("middle")
    backend.mouse_up("left")
    backend.mouse_up("middle")
    assert [events[0][1] for events in device.controls] == [1, 5, 4, 0]


def test_back_and_forward_buttons(device, backend):
    assert backend.mouse_buttons == ("left", "right", "middle", "back", "forward")
    backend.mouse_down("back")
    backend.mouse_down("forward")
    backend.mouse_up("back")
    backend.mouse_up("forward")
    assert [events[0][1] for events in device.controls] == [8, 24, 16, 0]


def test_scroll(device, backend):
    # koid scrolls up for positive notches; the Linkr scrolls down for
    # positive wheelV, five notches a step.
    backend.mouse_scroll(-225)
    backend.mouse_scroll(15)
    assert [unpaced(events) for events in device.controls] == [[
        ["mouse_abs", 0, 0.0, 0.0, 20, 0], ["mouse_abs", 0, 0.0, 0.0, 20, 0],
        ["mouse_abs", 0, 0.0, 0.0, 5, 0],
    ], [["mouse_abs", 0, 0.0, 0.0, -3, 0]]]


def test_scroll_rounds_to_whole_steps_but_never_to_none(device, backend):
    for notches in (1, -2, 7, 8):
        backend.mouse_scroll(notches)
    assert [events[0][4] for events in device.controls] == [-1, 1, -1, -2]


def test_scroll_by_nothing_sends_nothing(device, backend):
    backend.mouse_scroll(0)
    assert device.controls == []


def test_requests_share_one_connection(tmp_path):
    # A TLS handshake with a Linkr takes about 0.7 seconds, long enough
    # between a key's press and release for the target to repeat it.
    with FakeLinkr(keep_alive=True) as device:
        backend = make_backend(tmp_path, device.url)
        backend.key_down(keys.usage_for_name("a"))
        backend.key_up(keys.usage_for_name("a"))
        backend.status()
        assert len(device.controls) == 3
        assert device.connections == 1
        backend.close()


def test_requests_keep_to_the_linkrs_rate(device, backend, slept):
    for _ in range(linkr.RATE_REQUESTS):
        backend.key_down(keys.usage_for_name("a"))
    assert slept == []
    # The sixth within a second waits for the first to be a second old.
    backend.key_up(keys.usage_for_name("a"))
    [wait] = slept
    assert 0 < wait <= linkr.RATE_WINDOW
    assert len(device.controls) == linkr.RATE_REQUESTS + 1


def test_a_request_refused_for_coming_too_fast_is_sent_again(device, backend, slept):
    device.too_many = 2
    backend.key_down(keys.usage_for_name("a"))
    assert slept == [linkr.RATE_WINDOW, linkr.RATE_WINDOW]
    assert len(device.controls) == 1


def test_a_linkr_that_keeps_refusing_fails_the_command(device, backend):
    device.too_many = linkr.RATE_RETRIES + 1
    with pytest.raises(BackendError, match="Too many requests"):
        backend.key_down(keys.usage_for_name("a"))


def test_a_connection_closed_while_idle_is_replaced(tmp_path):
    with FakeLinkr(keep_alive=True) as device:
        device.close_quietly = True
        backend = make_backend(tmp_path, device.url)
        backend.key_down(keys.usage_for_name("a"))
        backend.key_up(keys.usage_for_name("a"))
        # Each sent once, the second on a new connection.
        assert [events[0][2] for events in device.controls] == [True, False]
        assert device.connections == 2
        backend.close()


# Relative mouse

@pytest.fixture
def relative(tmp_path, device):
    backend = make_backend(tmp_path, device.url, mouse="relative", mouse_step=100)
    device.screen = (300, 200)
    return backend


def test_relative_settings(tmp_path):
    with pytest.raises(ConfigError, match="mouse must be absolute or relative"):
        make_backend(tmp_path, "https://linkr.lab", mouse="sideways")
    for step in (0, 128):
        with pytest.raises(ConfigError, match="mouse_step must be from 1 to 127"):
            make_backend(tmp_path, "https://linkr.lab", mouse="relative", mouse_step=step)


def test_relative_move_goes_by_the_corner(device, relative, slept):
    relative.mouse_move(250, 150)
    assert device.snapshots == 1
    [events] = device.controls
    assert unpaced(events) == [
        ["mouse_rel", 0, -127, -127, 0, 0], ["mouse_rel", 0, -127, -73, 0, 0],
        ["mouse_rel", 0, -46, 0, 0, 0],
        ["mouse_rel", 0, 100, 100, 0, 0], ["mouse_rel", 0, 100, 50, 0, 0],
        ["mouse_rel", 0, 50, 0, 0, 0],
    ]
    # koid waits for the Linkr to play the events before it answers.
    assert slept == [6 * linkr.EVENT_DELAY_MS / 1000]


def test_a_long_relative_move_is_sent_in_several_requests(tmp_path, device, slept):
    # Across a full HD screen a step at a time: more events than a Linkr
    # takes in one request, which it answers "control failed".
    backend = make_backend(tmp_path, device.url, mouse="relative", mouse_step=16)
    device.screen = (1920, 1080)
    backend.mouse_move(1900, 1000)
    assert len(device.controls) > 1
    assert all(len(events) <= linkr.MAX_EVENTS for events in device.controls)
    moves = [event for events in device.controls for event in unpaced(events)]
    assert sum(event[2] for event in moves) == -1920 + 1900
    assert sum(event[3] for event in moves) == -1080 + 1000
    # Each request is played before the next is sent.
    assert len(slept) == len(device.controls)
    assert sum(slept) == pytest.approx(len(moves) * linkr.EVENT_DELAY_MS / 1000)


def test_relative_move_off_the_screen_stops_at_its_edge(device, relative):
    relative.mouse_move(1000, -5)
    moves = unpaced(device.controls[0])
    assert sum(event[2] for event in moves) == -300 + 299
    assert sum(event[3] for event in moves) == -200


def test_relative_drag_moves_on_from_the_last_position(device, relative):
    relative.mouse_move(10, 10)
    relative.mouse_down("left")
    relative.mouse_move(20, 5)
    relative.mouse_up("left")
    assert [unpaced(events) for events in device.controls[1:]] == [
        [["mouse_rel", 1, 0, 0, 0, 0]],
        [["mouse_rel", 1, 10, -5, 0, 0]],
        [["mouse_rel", 0, 0, 0, 0, 0]],
    ]


def test_relative_drag_by_nothing_sends_nothing(device, relative):
    relative.mouse_move(10, 10)
    relative.mouse_down("left")
    relative.mouse_move(10, 10)
    assert len(device.controls) == 2


def test_relative_click_and_scroll(device, relative):
    relative.mouse_click("left", 1, None, None)
    relative.mouse_scroll(10)
    assert [unpaced(events) for events in device.controls] == [
        [["mouse_rel", 1, 0, 0, 0, 0], ["mouse_rel", 0, 0, 0, 0, 0]],
        [["mouse_rel", 0, 0, 0, -2, 0]],
    ]
