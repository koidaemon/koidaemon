# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import ssl

import pytest

from koidaemon import keys
from koidaemon.backends import linkr, linkr_video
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
    backend._moved -= 1
    backend.mouse_move(2000, -3)
    assert device.snapshots == 1
    # First a nudge, in case the target's screen is asleep.
    assert unpaced(device.controls[0]) == [["mouse_rel", 0, 1, 0, 0, 0],
                                           ["mouse_rel", 0, -1, 0, 0, 0]]
    assert device.controls[1:] == [[["mouse_abs", 0, 0.5, 1.0, 0, 0]],
                                   [["mouse_abs", 0, 1.0, 0.0, 0, 0]]]


def test_moves_in_quick_succession_glide(device, backend, slept):
    device.screen = (1001, 501)
    backend.snapshot()
    backend.mouse_move(0, 500)
    backend.mouse_down("left")
    device.controls.clear()
    slept.clear()
    backend.mouse_move(1000, 0)
    # One request, which takes as long as the rate leaves for it.
    [events] = device.controls
    steps = unpaced(events)
    assert len(steps) == 10
    assert slept == [pytest.approx(0.2)]
    for number, step in enumerate(steps, 1):
        assert step == ["mouse_abs", 1, pytest.approx(number / 10),
                        pytest.approx(1 - number / 10), 0, 0]
    # It ends exactly where asked, and staying there takes one event.
    assert steps[-1] == ["mouse_abs", 1, 1.0, 0.0, 0, 0]
    backend.mouse_move(1000, 0)
    assert device.controls[-1] == [["mouse_abs", 1, 1.0, 0.0, 0, 0]]


def test_the_mouse_wakes_the_screen_to_learn_its_size(device, backend):
    device.asleep = True
    backend.mouse_move(0, 1079)
    assert device.controls[-1] == [["mouse_abs", 0, 0.0, 1.0, 0, 0]]


def test_the_mouse_wakes_the_screen_of_a_linkr_in_mjpeg(device, storage_backend):
    device.codec = 1
    device.asleep = True
    storage_backend.mouse_move(0, 1079)
    assert device.controls[-1] == [["mouse_abs", 0, 0.0, 1.0, 0, 0]]


def test_the_mouse_does_not_wait_long_for_a_picture(device, storage_backend, monkeypatch):
    # The target's other commands, such as a key press, wait for it.
    monkeypatch.setattr(linkr, "SCREEN_WAIT", 0.3)
    monkeypatch.setattr(linkr, "SCREEN_RETRY", 0.1)
    # A viewer waiting for a picture has the lock.
    with storage_backend._view_lock:
        started = time.monotonic()
        with pytest.raises(BackendError, match="no picture within"):
            storage_backend.mouse_move(5, 5)
    # Nor does it when it is the one asking for the video.
    device.codec = 1
    device.media_frames = [b"not a jpeg"]
    with pytest.raises(BackendError, match="no picture within"):
        storage_backend.mouse_move(5, 5)
    assert time.monotonic() - started < 5
    # Nothing but the nudges was sent, and a viewer still has its own try.
    assert len(device.controls) == 2
    device.media_frames = [make_jpeg(1920, 1080)]
    storage_backend.view_open().release()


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
    relative.snapshot()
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
    relative.snapshot()
    relative.mouse_move(1000, -5)
    moves = unpaced(device.controls[0])
    assert sum(event[2] for event in moves) == -300 + 299
    assert sum(event[3] for event in moves) == -200


def test_relative_drag_moves_on_from_the_last_position(device, relative):
    relative.snapshot()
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
    relative.snapshot()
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

# ----------------------------------------------------------------------
# USB storage
# ----------------------------------------------------------------------

import hashlib
import io
import struct
import threading
import time

from koidaemon import commands
from koidaemon.backends import linkr_storage
from koidaemon.uploads import LocalImage, PushedImage, image_name


def test_protobuf_round_trip():
    message = linkr_storage.encode([(1, 8), (2, "jwt"), (3, 0), (20, linkr_storage.encode(
        [(4, 300), (5, b"\x00\xff")]))])
    fields = linkr_storage.decode(message)
    assert fields[1] == 8 and fields[2] == b"jwt" and 3 not in fields
    assert linkr_storage.decode(fields[20]) == {4: 300, 5: b"\x00\xff"}


def test_protobuf_cut_short():
    with pytest.raises(ValueError):
        linkr_storage.decode(linkr_storage.encode([(2, "hello")])[:-1])


def test_password_hash():
    # As Radxa's harness-linkr hashes it.
    assert linkr_storage.hash_password("pw") == hashlib.sha256(
        b"RADXA_FIXED_SALT_v1pw").hexdigest()


@pytest.fixture
def storage_backend(tmp_path, device):
    (tmp_path / "password").write_text(device.password + "\n")
    return make_backend(tmp_path, device.url, password_file="password")


def local_image(tmp_path, size, name="disk.img") -> LocalImage:
    path = tmp_path / name
    path.write_bytes(bytes(index % 251 for index in range(size)))
    return LocalImage(path)


def stored_name(image) -> str:
    return image_name(image.name, image.digest())


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(linkr_storage, "CHUNK_SIZE", 1000)


def test_status_says_what_the_linkr_is_once_storage_has_logged_in(device, storage_backend):
    # status itself never logs in, to stay cheap.
    assert "device" not in storage_backend.status()
    assert device.logins == 0
    storage_backend.storage_status()
    calls = len(device.storage_calls)
    assert storage_backend.status()["device"] == {
        "model": "Radxa Linkr", "serial": "5980169cce5397d5", "firmware": "1.0.0"}
    # Read once, and remembered.
    storage_backend.storage_status()
    storage_backend.status()
    assert len([call for call in device.storage_calls[calls:]
                if call[1].startswith("/api/device/")]) == 0


def test_status_without_the_password_says_nothing_of_the_linkr(backend):
    assert "device" not in backend.status()


def test_status_survives_a_wrong_password(tmp_path, device):
    (tmp_path / "password").write_text("wrong\n")
    backend = make_backend(tmp_path, device.url, password_file="password")
    with pytest.raises(BackendError):
        backend.storage_status()
    status = backend.status()
    assert status["online"] is True
    assert "device" not in status


def test_no_storage_without_a_password(backend):
    assert commands.STORAGE_STICK not in backend.capabilities
    with pytest.raises(Unsupported, match="password_file"):
        backend.storage_status()


def test_storage_capability(storage_backend):
    assert storage_backend.capabilities >= {commands.STORAGE_STICK, commands.STORAGE_CDROM}


def test_unreadable_password_file(tmp_path, device):
    with pytest.raises(ConfigError, match="cannot read"):
        make_backend(tmp_path, device.url, password_file="missing")


def test_wrong_password(tmp_path, device):
    (tmp_path / "password").write_text("wrong\n")
    backend = make_backend(tmp_path, device.url, password_file="password")
    with pytest.raises(BackendError, match="password incorrect"):
        backend.storage_status()


def test_insert_uploads_and_mounts(tmp_path, device, storage_backend, small_chunks):
    image = local_image(tmp_path, 2500)
    status = storage_backend.storage_insert(image, "stick", True)
    name = stored_name(image)
    assert status == {"inserted": True, "image": name, "mode": "stick", "writable": True}
    assert device.images[name] == image.path.read_bytes()
    assert device.mounted == name
    chunks = [m["request"][4] if 4 in m["request"] else 0
              for m in device.ws_messages if m["type"] == linkr_storage.UPLOAD_CHUNK]
    assert chunks == [0, 1, 2]
    start = device.ws_messages[0]["request"]
    assert start[3].decode() == hashlib.md5(image.path.read_bytes()).hexdigest()
    assert start[4] == 2500 and start[5] == 3
    assert name.startswith("koid-" + image.digest()[:12])


@pytest.mark.parametrize("mass_storage", [None, True])
def test_insert_with_mass_storage_on_or_unknown(tmp_path, device, storage_backend,
                                                mass_storage):
    # Before firmware 1.8.0 there is no /api/usb/status, and mass storage
    # was always on.
    device.mass_storage = mass_storage
    image = local_image(tmp_path, 100)
    assert storage_backend.storage_insert(image, "stick", True)["inserted"] is True
    assert device.mounted == stored_name(image)


def test_insert_with_mass_storage_off_is_refused_before_uploading(tmp_path, device,
                                                                  storage_backend):
    device.mass_storage = False
    with pytest.raises(BackendError, match="Virtual CD-ROM and disk"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    assert device.ws_messages == []
    assert device.images == {}
    assert ("POST", "/api/storage/mount") not in [
        (method, path) for method, path, _ in device.storage_calls]


def test_insert_reports_progress(tmp_path, device, storage_backend, small_chunks):
    image = local_image(tmp_path, 2500)
    heard = []
    image.progress = lambda done, total: heard.append((done, total))
    storage_backend.storage_insert(image, "stick", True)
    assert heard == [(0, 2500), (1000, 2500), (2000, 2500), (2500, 2500)]


def test_progress_starts_where_an_upload_carries_on(tmp_path, device, storage_backend,
                                                    small_chunks):
    image = local_image(tmp_path, 2500)
    device.partial[stored_name(image)] = {0: image.path.read_bytes()[:1000]}
    heard = []
    image.progress = lambda done, total: heard.append(done)
    storage_backend.storage_insert(image, "stick", True)
    assert heard == [1000, 2000, 2500]


def test_eject_deletes_the_image(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    storage_backend.storage_insert(image, "stick", True)
    assert storage_backend.holding
    storage_backend.storage_eject()
    assert not storage_backend.holding
    # The target could write to it, so it is not used again.
    assert stored_name(image) not in device.images


def test_a_stick_is_deleted_whether_or_not_writable_was_asked(tmp_path, device,
                                                              storage_backend):
    device.mass_storage = True
    for take_out in (storage_backend.storage_eject, storage_backend.release):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", False)
        take_out()
        assert device.mounted == "" and device.images == {}


def test_a_cd_is_kept_and_used_again(tmp_path, device, storage_backend):
    device.mass_storage = True
    image = local_image(tmp_path, 100, "disk.iso")
    storage_backend.storage_insert(image, "cdrom", False)
    device.ws_messages.clear()
    for take_out in (storage_backend.storage_eject, storage_backend.release):
        take_out()
        assert device.mounted == "" and list(device.images) == [stored_name(image)]
        assert not storage_backend.holding
        # The target could not write to it, so it needs no upload.
        status = storage_backend.storage_insert(image, "cdrom", False)
        assert status == {"inserted": True, "image": stored_name(image), "mode": "cdrom",
                          "writable": False}
    assert device.ws_messages == []


def test_a_cd_and_a_stick_of_an_image_are_kept_apart(tmp_path, device, storage_backend):
    device.mass_storage = True
    image = local_image(tmp_path, 100, "disk.iso")
    as_cd, as_stick = stored_name(image), stored_name(image) + ".img"
    storage_backend.storage_insert(image, "cdrom", False)
    storage_backend.storage_insert(image, "stick", True)
    assert device.mounted == as_stick and set(device.images) == {as_cd, as_stick}
    # What the target writes to the stick goes with it.
    device.images[as_stick] = b"w" * 100
    storage_backend.storage_insert(image, "cdrom", False)
    assert device.mounted == as_cd
    assert device.images == {as_cd: image.path.read_bytes()}


@pytest.mark.parametrize("mass_storage", [None, True])
def test_replacing_a_stick_deletes_it(tmp_path, device, storage_backend, mass_storage):
    device.mass_storage = mass_storage
    storage_backend.storage_insert(local_image(tmp_path, 100, "first.img"), "stick", True)
    second = local_image(tmp_path, 200, "second.img")
    storage_backend.storage_insert(second, "stick", True)
    assert device.mounted == stored_name(second)
    assert list(device.images) == [stored_name(second)]


def test_replacing_a_stick_with_an_image_already_there_deletes_it(tmp_path, device,
                                                                  storage_backend):
    device.mass_storage = True
    disc = local_image(tmp_path, 100, "disk.iso")
    device.images[stored_name(disc)] = disc.path.read_bytes()
    storage_backend.storage_insert(local_image(tmp_path, 200), "stick", True)
    storage_backend.storage_insert(disc, "cdrom", False)
    assert device.mounted == stored_name(disc)
    assert list(device.images) == [stored_name(disc)]


def test_replacing_a_cd_keeps_it(tmp_path, device, storage_backend):
    device.mass_storage = True
    disc = local_image(tmp_path, 100, "disk.iso")
    storage_backend.storage_insert(disc, "cdrom", False)
    disk = local_image(tmp_path, 200)
    storage_backend.storage_insert(disk, "stick", True)
    assert set(device.images) == {stored_name(disc), stored_name(disk)}


def test_a_stick_about_to_be_replaced_counts_as_free_space(tmp_path, device,
                                                           storage_backend):
    device.mass_storage = True
    device.space = 1000
    storage_backend.storage_insert(local_image(tmp_path, 800, "first.img"), "stick", True)
    second = local_image(tmp_path, 900, "second.img")
    storage_backend.storage_insert(second, "stick", True)
    assert list(device.images) == [stored_name(second)]
    # A CD is kept, so it does not.
    storage_backend.storage_eject()
    disc = local_image(tmp_path, 800, "disk.iso")
    storage_backend.storage_insert(disc, "cdrom", False)
    with pytest.raises(BackendError, match="200 bytes free"):
        storage_backend.storage_insert(second, "stick", True)
    assert device.mounted == stored_name(disc)


def test_eject_leaves_images_koid_did_not_upload(device, storage_backend):
    device.images["other.iso"] = b"x"
    device.mounted = "other.iso"
    storage_backend.storage_eject()
    assert device.mounted == "" and list(device.images) == ["other.iso"]


def test_insert_uploads_a_copy_left_from_before_afresh(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    # As a koid stopped before it could eject would leave it, written to.
    device.images[stored_name(image)] = b"w" * 100
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert any(m["type"] == linkr_storage.UPLOAD_START for m in device.ws_messages)


def test_a_stick_left_presented_from_before_is_uploaded_afresh(tmp_path, device,
                                                               storage_backend):
    device.mass_storage = True
    image = local_image(tmp_path, 100)
    device.images[stored_name(image)] = b"w" * 100
    device.mounted = stored_name(image)
    storage_backend.storage_insert(image, "stick", False)
    assert device.images == {stored_name(image): image.path.read_bytes()}
    assert device.mounted == stored_name(image)


def test_replacing_leaves_images_koid_did_not_upload(tmp_path, device, storage_backend):
    device.mass_storage = True
    device.images["other.img"] = b"x"
    device.mounted = "other.img"
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    assert device.images["other.img"] == b"x"


def test_release_ejects_and_deletes_the_image(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    storage_backend.storage_insert(image, "stick", True)
    storage_backend.release()
    assert not storage_backend.holding
    assert device.mounted == ""
    assert stored_name(image) not in device.images


def test_keep_images(tmp_path, device):
    (tmp_path / "password").write_text(device.password + "\n")
    backend = make_backend(tmp_path, device.url, password_file="password", keep_images=True)
    image = local_image(tmp_path, 100)
    backend.storage_insert(image, "stick", True)
    backend.storage_eject()
    assert stored_name(image) in device.images
    device.ws_messages.clear()
    backend.storage_insert(image, "stick", True)
    assert device.ws_messages == []
    assert device.mounted == stored_name(image)
    # Nor does replacing it delete it.
    other = local_image(tmp_path, 200, "other.img")
    backend.storage_insert(other, "stick", True)
    assert set(device.images) == {stored_name(image), stored_name(other)}


def test_mounting_lets_go_of_what_was_held(tmp_path, device, storage_backend):
    storage_backend.key_down(keys.usage_for_name("shift"))
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    # Mounting re-plugs the Linkr's keyboard, so the target let go of it.
    storage_backend.storage_eject()
    assert not storage_backend.holding


def test_mounting_leaves_keys_held_from_firmware_1_8(tmp_path, device, storage_backend):
    device.mass_storage = True
    storage_backend.key_down(keys.usage_for_name("shift"))
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    storage_backend.storage_eject()
    assert storage_backend.holding
    device.controls.clear()
    storage_backend.release()
    assert unpaced(device.controls[0]) == [["keyboard", "ShiftLeft", False]]


def test_an_image_unmounted_elsewhere_is_no_longer_held(tmp_path, device, storage_backend):
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    device.mounted = ""
    storage_backend.storage_status()
    assert not storage_backend.holding


def test_insert_unmounts_another_image_first(tmp_path, device, storage_backend):
    device.images["other.iso"] = b"x"
    device.mounted = "other.iso"
    image = local_image(tmp_path, 100)
    storage_backend.storage_insert(image, "stick", True)
    calls = [(method, path) for method, path, _ in device.storage_calls]
    assert ("POST", "/api/storage/unmount") in calls
    assert calls.index(("POST", "/api/storage/unmount")) < calls.index(
        ("POST", "/api/storage/mount"))
    assert device.mounted == stored_name(image)


def test_insert_the_mounted_image_again(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    storage_backend.storage_insert(image, "stick", True)
    device.storage_calls.clear()
    storage_backend.storage_insert(image, "stick", True)
    # Re-plugging the Linkr's USB gadget for nothing would drop the keyboard.
    assert not [call for call in device.storage_calls if call[0] == "POST"]


def test_insert_without_writable_is_writable_all_the_same(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    status = storage_backend.storage_insert(image, "stick", False)
    assert status == {"inserted": True, "image": stored_name(image), "mode": "stick",
                      "writable": True}


def test_insert_as_a_cd_is_refused_before_firmware_1_8(tmp_path, device, storage_backend):
    with pytest.raises(Unsupported, match="only as a USB stick"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "cdrom", False)
    assert device.ws_messages == []


@pytest.mark.parametrize("name, mode, extension", [
    ("disk.img", "stick", ""), ("disk.iso", "stick", ".img"), ("disk.ISO", "stick", ".img"),
    ("disk.iso", "cdrom", ""), ("disk.img", "cdrom", ".iso")])
def test_the_stored_name_picks_the_drive(tmp_path, device, storage_backend, name, mode,
                                         extension):
    device.mass_storage = True
    image = local_image(tmp_path, 100, name)
    stored = stored_name(image) + extension
    status = storage_backend.storage_insert(image, mode, False)
    assert status == {"inserted": True, "image": stored, "mode": mode,
                      "writable": mode == "stick"}
    assert device.mounted == stored
    # It is found under that name again.
    device.ws_messages.clear()
    storage_backend.storage_insert(image, mode, False)
    assert device.ws_messages == []


def test_an_iso_keeps_its_name_before_firmware_1_8(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100, "disk.iso")
    assert storage_backend.storage_insert(image, "stick", False) == {
        "inserted": True, "image": stored_name(image), "mode": "stick", "writable": True}


def test_status_of_a_cd_mounted_elsewhere(device, storage_backend):
    device.mass_storage = True
    device.images["other.iso"] = b"x"
    device.mounted = "other.iso"
    assert storage_backend.storage_status() == {
        "inserted": True, "image": "other.iso", "mode": "cdrom", "writable": False}


def test_a_locked_cd_says_how_to_unlock_it(tmp_path, device, storage_backend):
    device.mass_storage = device.cd_locked = True
    image = local_image(tmp_path, 100, "disk.iso")
    storage_backend.storage_insert(image, "cdrom", False)
    for take_out in (storage_backend.storage_eject, storage_backend.release):
        with pytest.raises(BackendError, match="locked the drive.*eject -i off /dev/sr0"):
            take_out()
    # Still presented, so still held, and ejected once it is unlocked.
    assert storage_backend.holding
    device.cd_locked = False
    storage_backend.release()
    assert device.mounted == "" and list(device.images) == [stored_name(image)]
    assert not storage_backend.holding


def test_a_locked_cd_is_found_before_uploading_another_image(tmp_path, device,
                                                             storage_backend):
    device.mass_storage = device.cd_locked = True
    device.images["other.iso"] = b"x"
    device.mounted = "other.iso"
    with pytest.raises(BackendError, match="locked the drive"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    assert device.ws_messages == []


def test_a_busy_linkr_is_asked_again(tmp_path, device, storage_backend):
    device.busy = 3
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    device.busy = 3
    storage_backend.storage_eject()
    assert device.mounted == ""
    device.images["koid-left.img"] = b"x"
    device.busy = 3
    storage_backend.storage.delete("koid-left.img")
    assert device.images == {}


def test_a_linkr_that_stays_busy_is_given_up_on(tmp_path, device, storage_backend,
                                                monkeypatch):
    monkeypatch.setattr(linkr_storage, "BUSY_WAIT", 0.05)
    device.busy = 10 ** 9
    with pytest.raises(BackendError, match="another USB operation"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)


def test_a_private_request_refused_for_coming_too_fast_is_sent_again(device, storage_backend,
                                                                     slept):
    device.mass_storage = True
    device.storage_too_many = linkr_storage.RATE_RETRIES
    # Without an answer koid would take a CD for a stick, and delete it.
    assert storage_backend.storage.drives() != []
    assert slept == [linkr_storage.RATE_WAIT] * linkr_storage.RATE_RETRIES


def test_a_linkr_that_keeps_refusing_private_requests_fails_the_command(device,
                                                                       storage_backend):
    device.storage_too_many = linkr_storage.RATE_RETRIES + 1
    with pytest.raises(BackendError, match="429"):
        storage_backend.storage_status()


def test_insert_a_pushed_image(tmp_path, device, storage_backend, small_chunks):
    data = bytes(range(256)) * 9
    digest = hashlib.sha256(data).hexdigest()
    image = PushedImage("pushed.img", len(data), digest, lambda size: io.BytesIO(data))
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[image_name("pushed.img", digest)] == data


def test_insert_a_pushed_image_that_is_not_what_it_said(tmp_path, device, storage_backend):
    data = b"a" * 100
    image = PushedImage("pushed.img", len(data), "0" * 64, lambda size: io.BytesIO(data))
    with pytest.raises(Exception, match="SHA-256"):
        storage_backend.storage_insert(image, "stick", True)
    assert device.images == {} and device.ws_messages == []


def test_upload_carries_on_after_the_token_expires(tmp_path, device, storage_backend,
                                                   small_chunks):
    device.expire_after_chunks = 2
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    chunks = [m["request"].get(4, 0) for m in device.ws_messages
              if m["type"] == linkr_storage.UPLOAD_CHUNK]
    # Two chunks, a refused third, then the rest after logging in again.
    assert chunks == [0, 1, 2, 2, 3, 4]
    assert device.logins == 2


def test_upload_with_no_space(tmp_path, device, storage_backend):
    device.no_space = True
    with pytest.raises(BackendError, match="no space"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)


def test_image_bigger_than_the_free_space(tmp_path, device, storage_backend):
    device.space = 50
    with pytest.raises(BackendError, match="50 bytes free"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    assert device.ws_messages == []


def test_what_an_upload_left_counts_as_free_space(tmp_path, device, storage_backend,
                                                  small_chunks):
    image = local_image(tmp_path, 2500)
    device.partial[stored_name(image)] = {0: image.path.read_bytes()[:1000]}
    # 1500 bytes free, and 1000 taken by the part of it already there.
    device.space = 2500
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()


@pytest.fixture
def impatient_backend(tmp_path, device, monkeypatch):
    (tmp_path / "password").write_text(device.password + "\n")
    monkeypatch.setattr(linkr_storage, "END_WAIT", 0.3)
    monkeypatch.setattr(linkr_storage, "CHUNK_WAIT", 0.3)
    return make_backend(tmp_path, device.url, password_file="password", timeout=0.3)


def test_a_stalled_upload_says_how_far_it_got(tmp_path, device, impatient_backend,
                                              small_chunks):
    device.stall_at_chunk = 3
    with pytest.raises(BackendError) as raised:
        impatient_backend.storage_insert(local_image(tmp_path, 4500), "stick", True)
    message = str(raised.value)
    assert "broke off at chunk 3 of 5 (0 MB of 0 MB)" in message
    assert "sent no answer for 0.3 seconds" in message
    # What the part of it already there takes up is not free.
    assert "the Linkr has 10239 MB free" in message


def test_other_messages_do_not_put_off_giving_up(tmp_path, device, impatient_backend,
                                                 small_chunks):
    device.stall_at_chunk = 3
    device.chatty = True
    started = time.monotonic()
    with pytest.raises(BackendError, match="broke off at chunk 3 of 5"):
        impatient_backend.storage_insert(local_image(tmp_path, 4500), "stick", True)
    assert time.monotonic() - started < 3


def test_a_stalled_upload_says_where_it_carried_on_from(tmp_path, device, impatient_backend,
                                                        small_chunks):
    image = local_image(tmp_path, 4500)
    device.partial[stored_name(image)] = {0: b"x" * 1000, 1: b"x" * 1000}
    device.stall_at_chunk = 3
    with pytest.raises(BackendError, match="at chunk 3 of 5 .*carried on from chunk 2"):
        impatient_backend.storage_insert(image, "stick", True)


def test_a_slow_chunk_is_waited_for_longer_than_the_timeout(tmp_path, device, monkeypatch,
                                                           small_chunks):
    (tmp_path / "password").write_text(device.password + "\n")
    monkeypatch.setattr(linkr_storage, "CHUNK_WAIT", 2.0)
    backend = make_backend(tmp_path, device.url, password_file="password", timeout=0.2)
    device.chunk_delay = 0.4
    image = local_image(tmp_path, 1500)
    backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()


def test_an_upload_that_stalls_once_every_chunk_is_in(tmp_path, device, impatient_backend,
                                                     small_chunks):
    device.stall_at_end = True
    with pytest.raises(BackendError, match="all 5 chunks sent, while the Linkr checked"):
        impatient_backend.storage_insert(local_image(tmp_path, 4500), "stick", True)


def test_a_ping_is_answered_while_waiting_for_a_chunk(tmp_path, device, storage_backend,
                                                      small_chunks):
    device.ping_at_chunk = 2
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert device.pongs == [{linkr_storage.MESSAGE_TYPE: linkr_storage.PONG,
                             linkr_storage.TOKEN: b"jwt-1",
                             linkr_storage.PONG_FIELD: linkr_storage.encode([(1, "ping")])}]
    # The Linkr's answer to the pong was not taken for the chunk's.
    chunks = [m["request"].get(4, 0) for m in device.ws_messages
              if m["type"] == linkr_storage.UPLOAD_CHUNK]
    assert chunks == [0, 1, 2, 3, 4]


def test_a_ping_is_answered_while_the_linkr_checks_the_image(tmp_path, device, storage_backend,
                                                             small_chunks):
    device.ping_at_end = True
    image = local_image(tmp_path, 2500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert len(device.pongs) == 1


def test_a_refused_pong_logs_in_again(tmp_path, device, storage_backend, small_chunks):
    device.ping_at_chunk = 2
    device.expire_at_ping = True
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert device.logins == 2


def sent_chunks(device) -> list[int]:
    return [m["request"].get(4, 0) for m in device.ws_messages
            if m["type"] == linkr_storage.UPLOAD_CHUNK]


def test_an_upload_carries_on_after_the_connection_drops(tmp_path, device, storage_backend,
                                                         small_chunks, slept):
    device.drop_at_chunks = [2, 4]
    image = local_image(tmp_path, 4500)
    heard = []
    image.progress = lambda done, total: heard.append(done)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert sent_chunks(device) == [0, 1, 2, 2, 3, 4, 4]
    assert heard == [0, 1000, 2000, 2000, 3000, 4000, 4000, 4500]
    assert slept.count(linkr_storage.RETRY_WAIT) == 2


def test_an_unanswered_ping_is_got_over(tmp_path, device, storage_backend, small_chunks,
                                        monkeypatch):
    monkeypatch.setattr(linkr_storage._Upload, "_answer_ping", lambda self, message: None)
    device.ping_at_chunk = 2
    device.ping_wait = 0.1
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.pongs == []
    assert device.images[stored_name(image)] == image.path.read_bytes()


def test_an_upload_that_keeps_dropping_is_given_up_on(tmp_path, device, storage_backend,
                                                      small_chunks, slept):
    device.drop_at_chunks = [2] * 100
    with pytest.raises(BackendError, match="broke off at chunk 2 of 5 .*connection closed"):
        storage_backend.storage_insert(local_image(tmp_path, 4500), "stick", True)
    assert sent_chunks(device) == [0, 1] + [2] * (linkr_storage.RETRIES + 1)
    assert slept.count(linkr_storage.RETRY_WAIT) == linkr_storage.RETRIES


def test_a_connection_cut_off_during_the_handshake_is_tried_again(
        tmp_path, device, storage_backend, small_chunks, monkeypatch):
    opened = []
    real_open = linkr_storage.WebSocket.open

    def cut_off_once(self):
        opened.append(self)
        if len(opened) == 2:
            raise ConnectionResetError("reset by peer")
        real_open(self)

    monkeypatch.setattr(linkr_storage.WebSocket, "open", cut_off_once)
    device.drop_at_chunks = [2]
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert len(opened) == 3
    assert device.images[stored_name(image)] == image.path.read_bytes()


def test_getting_further_allows_more_drops(tmp_path, device, storage_backend, small_chunks,
                                           monkeypatch):
    monkeypatch.setattr(linkr_storage, "RETRIES", 2)
    device.drop_at_chunks = [1, 1, 2, 2, 3, 3]
    image = local_image(tmp_path, 4500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()


def test_a_drop_while_the_linkr_checks_the_image(tmp_path, device, storage_backend,
                                                 small_chunks):
    device.drop_before_end = True
    image = local_image(tmp_path, 2500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert sent_chunks(device) == [0, 1, 2]


def test_a_drop_once_the_linkr_has_checked_the_image(tmp_path, device, storage_backend,
                                                     small_chunks):
    device.drop_after_end = True
    image = local_image(tmp_path, 2500)
    storage_backend.storage_insert(image, "stick", True)
    # It has the image, so nothing is sent again.
    assert [m["type"] for m in device.ws_messages].count(linkr_storage.UPLOAD_START) == 1
    assert device.mounted == stored_name(image)


def test_an_upload_the_linkr_cannot_finish_at_first(tmp_path, device, storage_backend,
                                                    small_chunks):
    device.fail_end = linkr_storage.END_TRIES - 1
    image = local_image(tmp_path, 2500)
    storage_backend.storage_insert(image, "stick", True)
    assert device.images[stored_name(image)] == image.path.read_bytes()
    assert sent_chunks(device) == [0, 1, 2]


def test_an_upload_the_linkr_never_finishes(tmp_path, device, storage_backend, small_chunks):
    device.fail_end = 100
    with pytest.raises(BackendError, match="upload file end failed"):
        storage_backend.storage_insert(local_image(tmp_path, 2500), "stick", True)
    assert device.fail_end == 100 - linkr_storage.END_TRIES


def test_login_again_when_the_token_expires(device, storage_backend):
    storage_backend.storage_status()
    device.expire_tokens()
    assert storage_backend.storage_status()["inserted"] is False
    assert device.logins == 2


def test_threads_logging_in_at_once_share_one_login(device, storage_backend):
    # Each login ends the last one's token, so a viewer and a command that
    # both logged in could keep getting each other refused.
    storage = storage_backend.storage
    device.hold_path = "/api/account/login"
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(storage.images()))
               for _ in range(3)]
    for thread in threads:
        thread.start()
    assert device.held.wait(5)
    device.let_go.set()
    for thread in threads:
        thread.join(5)
    assert answers == [([], "")] * 3
    assert device.logins == 1


def test_a_token_refused_late_is_not_replaced_twice(device, storage_backend):
    storage = storage_backend.storage
    old = storage._jwt_or_login()
    device.expire_tokens()
    new = storage._jwt_or_login(refused=old)
    # Another thread, refused with the old token, uses the new one.
    assert storage._jwt_or_login(refused=old) == new
    assert device.logins == 2


@pytest.fixture
def kept_open(tmp_path):
    """A Linkr that keeps connections open, and a backend for it."""
    with FakeLinkr(keep_alive=True) as device:
        (tmp_path / "password").write_text(device.password + "\n")
        backend = make_backend(tmp_path, device.url, password_file="password")
        yield device, backend
        device.let_go.set()
        backend.close()


def test_storage_requests_share_one_connection(kept_open):
    # boardswarm asks for the status every 18 seconds, and keys and the
    # mouse wait for the answer.
    device, backend = kept_open
    for _ in range(3):
        backend.storage_status()
    assert device.connections == 1
    assert device.logins == 1


def test_a_storage_connection_closed_while_idle_is_replaced(kept_open):
    device, backend = kept_open
    backend.storage_status()
    device.close_quietly = True
    backend.storage_status()
    before = device.connections
    calls = len(device.storage_calls)
    assert backend.storage_status()["inserted"] is False
    # Sent once, on a new connection, with the same login.
    assert len(device.storage_calls) == calls + 1
    assert device.connections == before + 1
    assert device.logins == 1


def test_a_viewer_does_not_wait_for_a_slow_mount(kept_open):
    device, backend = kept_open
    device.images["disk.img"] = b"disk"
    storage = backend.storage
    storage.images()
    device.hold_path = "/api/storage/mount"
    mounting = threading.Thread(target=storage.mount, args=("disk.img",))
    mounting.start()
    assert device.held.wait(5)
    assert storage.video_codec() == 0
    assert mounting.is_alive() and not device.mounted
    device.let_go.set()
    mounting.join(5)
    assert device.mounted == "disk.img"
    # The mount kept the first connection, so the viewer took a second.
    assert device.connections == 2


def test_closing_the_backend_closes_the_storage_connection(kept_open):
    _device, backend = kept_open
    backend.storage_status()
    [connection] = backend.storage._idle
    backend.close()
    assert connection.sock is None
    assert backend.storage._idle == []


def test_eject(tmp_path, device, storage_backend):
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    storage_backend.storage_eject()
    assert device.mounted == ""
    assert storage_backend.storage_status() == {"inserted": False, "image": None,
                                                "mode": "stick", "writable": True}


def test_eject_with_nothing_mounted(device, storage_backend):
    storage_backend.storage_eject()
    assert ("POST", "/api/storage/unmount", None) not in device.storage_calls


# ----------------------------------------------------------------------
# Watching the video
# ----------------------------------------------------------------------

def wait_until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_viewing_needs_the_password(tmp_path, device, storage_backend):
    assert commands.VIDEO_VIEW in storage_backend.capabilities
    assert commands.VIDEO_VIEW not in make_backend(tmp_path, device.url).capabilities


def test_viewers_share_the_linkrs_frames(device, storage_backend):
    first = storage_backend.view_open()
    second = storage_backend.view_open()
    assert first is second
    assert next(first.frames()) == device.media_frames[0]
    assert device.codec_writes == [1]
    assert device.media_subprotocols == ["ws-media"]
    first.release()
    assert first.running
    second.release()
    assert not first.running
    # The Linkr stays in MJPEG: switching back can hang it.
    assert device.codec_writes == [1]
    storage_backend.view_open().release()
    assert device.codec_writes == [1]


def test_a_viewer_asking_for_fewer_frames_shares_them(device, storage_backend):
    first = storage_backend.view_open(5)
    second = storage_backend.view_open()
    assert first is second
    assert next(first.frames(fps=5)) == device.media_frames[0]
    first.release()
    second.release()


def test_closing_the_backend_while_the_video_starts(device, storage_backend, monkeypatch):
    starting = threading.Event()
    start = linkr.LinkrView.start

    def slow_start(self):
        starting.set()
        time.sleep(0.3)
        start(self)

    monkeypatch.setattr(linkr.LinkrView, "start", slow_start)
    opened = []
    viewer = threading.Thread(target=lambda: opened.append(storage_backend.view_open()))
    viewer.start()
    assert starting.wait(5)
    storage_backend.close()
    viewer.join(5)
    assert not opened[0].running
    with pytest.raises(BackendError, match="koid is stopping"):
        storage_backend.view_open()


def test_snapshots_come_from_the_viewers_frames(device, storage_backend):
    view = storage_backend.view_open()
    snapshot = storage_backend.snapshot()
    assert (snapshot.format, snapshot.width, snapshot.height) == ("jpeg", 1920, 1080)
    assert snapshot.data == device.media_frames[0]
    assert device.snapshots == 0
    view.release()


def test_snapshots_come_from_the_video_once_the_linkr_is_in_mjpeg(device, storage_backend):
    storage_backend.view_open().release()
    # A new WebSocket may start with an old picture.
    old, new = make_jpeg(1280, 720), make_jpeg(1920, 1080)
    device.media_frames = [old, new]
    snapshot = storage_backend.snapshot()
    assert snapshot.data == new and (snapshot.width, snapshot.height) == (1920, 1080)
    assert device.snapshots == 0
    assert device.media_sockets == 2
    assert device.codec_writes == [1]


def test_a_linkr_left_in_mjpeg_before_koid_started(device, storage_backend):
    device.codec = 1
    snapshot = storage_backend.snapshot()
    assert snapshot.data == device.media_frames[0]
    # The public snapshot failed, and only then did koid ask the mode.
    assert device.snapshots == 1 and device.codec_writes == []
    storage_backend.snapshot()
    assert device.snapshots == 1


def test_snapshots_from_a_linkr_in_webrtc_use_the_public_api(device, storage_backend):
    assert storage_backend.snapshot().width == 1920
    assert device.snapshots == 1 and device.media_sockets == 0


def test_a_linkr_already_in_mjpeg_is_left_so(device, storage_backend):
    device.codec = 1
    storage_backend.view_open().release()
    assert device.codec_writes == []


def test_a_video_the_linkr_ends_stops_its_viewers(device, storage_backend):
    device.media_close_after_frames = True
    view = storage_backend.view_open()
    assert list(view.frames(timeout=5)) in ([], [device.media_frames[0]])
    assert not view.running
    view.release()
    assert device.codec_writes == [1]


def test_a_stalled_linkr_video_is_opened_again(device, storage_backend, monkeypatch):
    monkeypatch.setattr(linkr_video, "STALL", 0.2)
    monkeypatch.setattr(linkr_video, "START", 0.2)
    # Two WebSockets send one frame each and then nothing.
    device.media_stalls = 2
    view = storage_backend.view_open()
    frames = view.frames(timeout=5)
    for _ in range(10):
        next(frames)
    assert device.media_sockets == 3
    # The video mode was set once, not toggled.
    assert device.codec_writes == [1]
    view.release()


def test_linkr_viewers_wait_for_the_video_to_be_opened_again(device, storage_backend):
    view = storage_backend.view_open()
    assert view.frame_timeout > linkr_video.START + linkr_video.STALL
    view.release()


def test_a_viewer_gets_the_video_once_the_target_wakes_up(device, storage_backend, monkeypatch):
    monkeypatch.setattr(linkr_video, "START", 0.2)
    # A WebSocket opened while the target sends no video stays silent.
    device.media_silent = 2
    view = storage_backend.view_open()
    assert next(view.frames(timeout=5)) == device.media_frames[0]
    assert device.media_sockets == 3
    view.release()


def test_everyone_waiting_for_the_video_hears_that_it_failed(device, storage_backend,
                                                            monkeypatch):
    device.codec = 1
    starts = []
    starting, fail = threading.Event(), threading.Event()

    def failing_start(self):
        starts.append(self)
        starting.set()
        assert fail.wait(5)
        raise BackendError("no picture")

    monkeypatch.setattr(linkr.LinkrView, "start", failing_start)
    errors = []

    def ask(what):
        with pytest.raises(BackendError) as caught:
            what()
        errors.append(str(caught.value))

    # Know the Linkr is in MJPEG, so that the snapshot needs the video.
    storage_backend._mjpeg = True
    waiting = [threading.Thread(target=ask, args=(what,)) for what in (
        storage_backend.view_open, storage_backend.view_open, storage_backend.snapshot)]
    waiting[0].start()
    assert starting.wait(5)
    for thread in waiting[1:]:
        thread.start()
    # Not time.sleep(), which the tests replace: let them reach the lock.
    threading.Event().wait(0.3)
    fail.set()
    for thread in waiting:
        thread.join(5)
    assert errors == ["no picture"] * 3
    assert len(starts) == 1
    # Whoever asks later has another try.
    ask(storage_backend.view_open)
    assert len(starts) == 2


def test_viewing_a_linkr_with_no_picture_fails(tmp_path, device):
    (tmp_path / "password").write_text(device.password + "\n")
    backend = make_backend(tmp_path, device.url, password_file="password", timeout=1)
    device.media_frames = [b"not a jpeg"]
    with pytest.raises(BackendError, match="no picture"):
        backend.view_open()
    # The video mode stays MJPEG.
    assert device.codec_writes == [1]


def test_a_linkr_that_hangs_up_with_no_picture_says_so(device, storage_backend):
    # A Linkr with no HDMI signal sends nothing on its media WebSocket, and
    # may close it after 20 seconds or more.
    device.codec = 1
    device.media_frames = []
    device.media_close_after_frames = True
    with pytest.raises(BackendError, match=r"no picture.*is the target sending video"):
        storage_backend.view_open()
    with pytest.raises(BackendError, match=r"no picture.*is the target sending video"):
        storage_backend.snapshot()


def test_closing_the_backend_stops_the_viewer(device, storage_backend):
    view = storage_backend.view_open()
    storage_backend.close()
    assert not view.running
    assert device.codec_writes == [1]


def media_input(device, count) -> list[bytes]:
    """The input messages that came on the media WebSocket, once there are
    count."""
    deadline = time.monotonic() + 5
    while len(device.media_input) < count and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    return device.media_input


def test_keys_go_with_the_video_while_anyone_watches(device, storage_backend, slept):
    view = storage_backend.view_open()
    storage_backend.press([keys.parse_combination("shift+a")])
    # Spaced out, as the Linkr loses events sent too close together.
    assert len(slept) >= 3
    storage_backend.key_down(keys.usage_for_name("b"))
    storage_backend.release()
    assert media_input(device, 6) == [
        b"\x01\x08\x01\x1a\x09ShiftLeft", b"\x01\x08\x01\x1a\x04KeyA",
        b"\x01\x08\x00\x1a\x04KeyA", b"\x01\x08\x00\x1a\x09ShiftLeft",
        b"\x01\x08\x01\x1a\x04KeyB", b"\x01\x08\x00\x1a\x04KeyB",
    ]
    assert device.controls == []
    view.release()
    # With nobody watching, through the public API.
    storage_backend.key_down(keys.usage_for_name("c"))
    assert device.controls == [[["keyboard", "KeyC", True]]]
    assert len(device.media_input) == 6


def test_keys_go_with_a_video_that_has_stalled(device, storage_backend):
    device.media_stalls = 1
    view = storage_backend.view_open()
    storage_backend.key_down(keys.usage_for_name("a"))
    assert len(media_input(device, 1)) == 1
    assert device.controls == []
    view.release()


def test_keys_do_not_wait_for_a_video_to_start(device, storage_backend):
    view = storage_backend.view_open()
    storage_backend.key_down(keys.usage_for_name("a"))
    assert len(media_input(device, 1)) == 1
    # While another WebSocket is opened, or a viewer waits for a video.
    with view._socket_lock, storage_backend._view_lock:
        storage_backend.key_up(keys.usage_for_name("a"))
    assert device.controls == [[["keyboard", "KeyA", False]]]
    assert len(device.media_input) == 1
    view.release()


def test_keys_carry_on_through_the_public_api_when_the_video_breaks(device, storage_backend):
    view = storage_backend.view_open()
    sent = []

    def send(message):
        sent.append(message)
        return len(sent) == 1

    view.send = send
    storage_backend.press([keys.parse_combination("a")])
    assert device.controls == [[["keyboard", "KeyA", False]]]
    view.release()


def mouse_input(buttons, x, y) -> bytes:
    held = bytes((0x10, buttons)) if buttons else b""
    return b"\x02\x08\x01" + held + b"\x19" + struct.pack("<d", x) + b"\x21" + struct.pack("<d", y)


def test_the_mouse_goes_with_the_video_while_anyone_watches(device, storage_backend):
    view = storage_backend.view_open()
    storage_backend._screen = (1001, 501)
    storage_backend.mouse_move(500, 0)
    # No gliding: every move gets there.
    storage_backend.mouse_move(1000, 500)
    storage_backend.mouse_click("right", 1, None, None)
    storage_backend.mouse_down("left")
    storage_backend.release()
    assert media_input(device, 6) == [
        mouse_input(0, 0.5, 0.0), mouse_input(0, 1.0, 1.0),
        mouse_input(2, 1.0, 1.0), mouse_input(0, 1.0, 1.0),
        mouse_input(1, 1.0, 1.0), mouse_input(0, 1.0, 1.0),
    ]
    assert device.controls == []
    # The Linkr's settings change what a wheel sent with the video does.
    storage_backend.mouse_scroll(5)
    assert device.controls == [[["mouse_abs", 0, 1.0, 1.0, -1, 0]]]
    # With nobody watching, through the public API, gliding on from there.
    view.release()
    storage_backend.mouse_move(0, 0)
    assert len(unpaced(device.controls[1])) == 10
    assert len(device.media_input) == 6


@pytest.mark.parametrize("mouse, coordinate_mode", [("absolute", 1), ("relative", 0)])
def test_the_mouse_stays_on_the_public_api(tmp_path, device, mouse, coordinate_mode):
    # In its relative mode the Linkr ignores positions sent with the video.
    device.coordinate_mode = coordinate_mode
    (tmp_path / "password").write_text(device.password + "\n")
    backend = make_backend(tmp_path, device.url, password_file="password", mouse=mouse)
    view = backend.view_open()
    backend._screen = (1001, 501)
    backend.mouse_move(500, 250)
    backend.mouse_down("left")
    assert len(device.controls) == 2
    assert device.media_input == []
    view.release()


def test_viewing_works_without_the_mouse_mode(device, storage_backend, monkeypatch):
    def fail():
        raise BackendError("no such page")

    monkeypatch.setattr(storage_backend.storage, "mouse_is_absolute", fail)
    storage_backend.view_open().release()
