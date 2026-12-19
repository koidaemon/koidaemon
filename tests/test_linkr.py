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

# ----------------------------------------------------------------------
# USB storage
# ----------------------------------------------------------------------

import hashlib
import io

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
    assert storage_backend.capabilities >= {commands.STORAGE_STICK}
    assert commands.STORAGE_CDROM not in storage_backend.capabilities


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


def test_mounting_lets_go_of_what_was_held(tmp_path, device, storage_backend):
    storage_backend.key_down(keys.usage_for_name("shift"))
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    # Mounting re-plugs the Linkr's keyboard, so the target let go of it.
    storage_backend.storage_eject()
    assert not storage_backend.holding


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


def test_insert_read_only_is_refused(tmp_path, device, storage_backend):
    with pytest.raises(InvalidRequest, match="--writable"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "stick", False)
    assert device.images == {}


def test_insert_as_a_cd_is_refused(tmp_path, storage_backend):
    with pytest.raises(Unsupported, match="USB stick"):
        storage_backend.storage_insert(local_image(tmp_path, 100), "cdrom", False)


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
    assert "sent nothing for 0.3 seconds" in message
    assert "the Linkr has 10240 MB free" in message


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


def test_login_again_when_the_token_expires(device, storage_backend):
    storage_backend.storage_status()
    device.expire_tokens()
    assert storage_backend.storage_status()["inserted"] is False
    assert device.logins == 2


def test_eject(tmp_path, device, storage_backend):
    storage_backend.storage_insert(local_image(tmp_path, 100), "stick", True)
    storage_backend.storage_eject()
    assert device.mounted == ""
    assert storage_backend.storage_status() == {"inserted": False, "image": None,
                                                "mode": "stick", "writable": True}


def test_delete(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    storage_backend.storage_insert(image, "stick", True)
    device.images["other.iso"] = b"x"
    assert storage_backend.storage_delete(image) == {"deleted": True}
    # Unmounted first, and nothing else touched.
    assert device.mounted == "" and list(device.images) == ["other.iso"]
    assert ("DELETE", "/api/storage/file", {"filename": stored_name(image), "md5": ""}) \
        in device.storage_calls


def test_delete_an_upload_that_stopped_part_way(tmp_path, device, storage_backend):
    image = local_image(tmp_path, 100)
    device.partial[stored_name(image)] = {0: b"x" * 50}
    assert storage_backend.storage_delete(image) == {"deleted": True}
    assert device.partial == {}
    assert ("POST", "/api/storage/unmount", None) not in device.storage_calls


def test_delete_an_image_that_is_not_there(tmp_path, device, storage_backend):
    assert storage_backend.storage_delete(local_image(tmp_path, 100)) == {"deleted": False}
    assert [call for call in device.storage_calls if call[0] != "GET"] == []


def test_delete_a_described_image_reads_nothing(device, storage_backend):
    def receive(size):
        raise AssertionError("the contents were asked for")
    image = PushedImage("pushed.img", 3, hashlib.sha256(b"abc").hexdigest(), receive)
    device.images[stored_name(image)] = b"abc"
    assert storage_backend.storage_delete(image) == {"deleted": True}
    assert device.images == {}


def test_eject_with_nothing_mounted(device, storage_backend):
    storage_backend.storage_eject()
    assert ("POST", "/api/storage/unmount", None) not in device.storage_calls


# ----------------------------------------------------------------------
# Watching the video
# ----------------------------------------------------------------------

import time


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
