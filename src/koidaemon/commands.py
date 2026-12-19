# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""The commands koid understands, the same for every kind of KVM.

This is the single definition of the command list: the daemon validates
requests against it, and koictl builds requests from it.  Each command needs
one capability; a backend lists the capabilities it has, and a command it
lacks is refused as unsupported before the backend is touched.

Positions are screen pixels from the top-left corner.  Key names are those
of koidaemon.keys.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from koidaemon import keys
from koidaemon.errors import InvalidRequest

# Capabilities a backend can have.
SNAPSHOT = "snapshot"
KEYBOARD = "keyboard"
KEYBOARD_MEDIA = "keyboard.media"
MOUSE = "mouse"
STORAGE_STICK = "storage.stick"
STORAGE_CDROM = "storage.cdrom"
KVM_RESET = "kvm.reset"
# Watching the video: JPEG frames on the socket, with video.view.
VIDEO_VIEW = "video.view"
ALL_CAPABILITIES = (SNAPSHOT, KEYBOARD, KEYBOARD_MEDIA, MOUSE, STORAGE_STICK, STORAGE_CDROM,
                    KVM_RESET, VIDEO_VIEW)

# Not a capability of its own: commands that work with either kind of drive.
ANY_STORAGE = "storage"

SNAPSHOT_FORMATS = ("png", "jpeg", "native")
# Every mouse has the first three; a backend lists the ones it has in
# Backend.mouse_buttons.
MOUSE_BUTTONS = ("left", "right", "middle", "back", "forward")
STORAGE_MODES = ("stick", "cdrom")
MAX_CLICKS = 10
MAX_SCROLL = 100
MAX_IMAGE_NAME = 255
UPLOAD_FIELDS = {"name": str, "size": int, "sha256": str}


@dataclass(frozen=True)
class Argument:
    name: str
    kind: type
    help: str
    required: bool = False
    default: Any = None
    choices: tuple = ()


@dataclass(frozen=True)
class Command:
    name: str
    summary: str
    # The capability needed, or None if every target can do it.
    capability: str | None
    arguments: tuple[Argument, ...] = ()


_X = Argument("x", int, "pixels from the left edge")
_Y = Argument("y", int, "pixels from the top edge")
_BUTTON = Argument("button", str, "mouse button", default="left", choices=MOUSE_BUTTONS)

COMMANDS = {command.name: command for command in (
    Command("status", "whether the target is reachable, and what it can do", None),
    Command("release", "let go of held keys and buttons and eject storage, so that other "
                       "targets on the KVM can use it", None),
    Command("snapshot", "a picture of the target's screen", SNAPSHOT, (
        Argument("format", str, "png, jpeg, or native for whatever the KVM sends",
                 default="png", choices=SNAPSHOT_FORMATS),
    )),

    Command("keyboard.type", "type text (US layout)", KEYBOARD, (
        Argument("text", str, "the text, taken literally; \\n is Enter", required=True),
    )),
    Command("keyboard.press", "press and release keys or combinations, in order", KEYBOARD, (
        Argument("keys", list, 'combinations such as "f2" or "ctrl+alt+delete"', required=True),
    )),
    Command("keyboard.down", "hold a key down until keyboard.up", KEYBOARD, (
        Argument("key", str, "key name", required=True),
    )),
    Command("keyboard.up", "release a key held with keyboard.down", KEYBOARD, (
        Argument("key", str, "key name", required=True),
    )),
    Command("keyboard.media", "press and release media and system keys, in order",
            KEYBOARD_MEDIA, (
        Argument("keys", list, 'KeyboardEvent.code names such as "AudioVolumeUp" or "Power"',
                 required=True),
    )),

    Command("mouse.move", "move the pointer", MOUSE, (
        Argument("x", int, "pixels from the left edge", required=True),
        Argument("y", int, "pixels from the top edge", required=True),
    )),
    Command("mouse.click", "click a button, optionally after moving", MOUSE, (
        _BUTTON,
        Argument("count", int, "2 for a double click", default=1),
        _X,
        _Y,
    )),
    Command("mouse.down", "hold a mouse button down", MOUSE, (_BUTTON,)),
    Command("mouse.up", "release a mouse button", MOUSE, (_BUTTON,)),
    Command("mouse.scroll", "turn the wheel; positive scrolls up", MOUSE, (
        Argument("notches", int, "how far; positive is up, negative down", required=True),
    )),

    # storage.insert needs storage.stick or storage.cdrom depending on its
    # mode; see required_capability().
    Command("storage.insert", "present a disk image to the target over USB", STORAGE_STICK, (
        Argument("image", str, "absolute path of the image, readable by koid"),
        Argument("upload", dict, "the image's name, size and sha256, for a client that "
                                 "sends its contents instead of a path"),
        Argument("mode", str, "as a USB stick or a CD drive", default="stick",
                 choices=STORAGE_MODES),
        Argument("writable", bool, "let the target write to it (sticks only)", default=False),
    )),
    Command("storage.eject", "disconnect the emulated USB drive", ANY_STORAGE),
    Command("storage.status", "what the emulated USB drive is presenting", ANY_STORAGE),
    Command("storage.delete", "delete the KVM's stored copy of a disk image", ANY_STORAGE, (
        Argument("image", str, "absolute path of the image, readable by koid"),
        Argument("upload", dict, "the image's name, size and sha256, for a client that "
                                 "cannot give a path koid can read"),
    )),

    Command("kvm.reset", "reset the KVM device itself, not the target", KVM_RESET),

    Command("video.view", "watch the target's video: JPEG frames on this connection until "
                          "it closes (socket only)", VIDEO_VIEW, (
        Argument("fps", int, "at most this many frames a second; by default every frame"),
    )),
)}


# How argument types are named in error messages.
KIND_NAMES = {str: "text", int: "a whole number", bool: "true or false", list: "a list",
              dict: "an object"}


def _check_type(argument: Argument, value: Any) -> None:
    # bool is a subclass of int in Python; do not let True pass as 1.
    if argument.kind is int and isinstance(value, bool):
        wrong = True
    else:
        wrong = not isinstance(value, argument.kind)
    if wrong:
        raise InvalidRequest("%s must be %s" % (argument.name, KIND_NAMES[argument.kind]))
    if argument.choices and value not in argument.choices:
        raise InvalidRequest("%s must be one of %s" % (argument.name, ", ".join(argument.choices)))


def validate(name: str, args: dict | None) -> dict:
    """Check a command's arguments, fill in defaults and parse key names.

    Returns the arguments a backend is called with.  Key names come back
    parsed: keyboard.press gets "combinations" (lists of HID usages), and
    keyboard.down/up get "usage".
    """
    if name not in COMMANDS:
        raise InvalidRequest("unknown command %r" % name)
    command = COMMANDS[name]
    args = dict(args or {})

    known = {argument.name for argument in command.arguments}
    unknown = sorted(set(args) - known)
    if unknown:
        raise InvalidRequest("%s does not take %s" % (name, ", ".join(unknown)))

    checked = {}
    for argument in command.arguments:
        if argument.name in args and args[argument.name] is not None:
            _check_type(argument, args[argument.name])
            checked[argument.name] = args[argument.name]
        elif argument.required:
            raise InvalidRequest("%s needs %s" % (name, argument.name))
        else:
            checked[argument.name] = argument.default

    _check_meaning(name, checked)
    return checked


def _check_meaning(name: str, args: dict) -> None:
    """Checks that need more than the type of one argument."""
    try:
        if name == "keyboard.press":
            if not args["keys"] or not all(isinstance(key, str) for key in args["keys"]):
                raise InvalidRequest("keys must be a list of key combinations")
            args["combinations"] = [keys.parse_combination(key) for key in args.pop("keys")]
        elif name in ("keyboard.down", "keyboard.up"):
            args["usage"] = keys.usage_for_name(args.pop("key"))
        elif name == "keyboard.media":
            if not args["keys"] or not all(isinstance(key, str) for key in args["keys"]):
                raise InvalidRequest("keys must be a list of media key names")
            args["keys"] = [keys.media_key(key) for key in args["keys"]]
    except ValueError as error:
        raise InvalidRequest(str(error)) from error

    for axis in ("x", "y"):
        if args.get(axis) is not None and args[axis] < 0:
            raise InvalidRequest("%s cannot be negative" % axis)

    if name == "mouse.click":
        if (args["x"] is None) != (args["y"] is None):
            raise InvalidRequest("give both x and y, or neither")
        if not 1 <= args["count"] <= MAX_CLICKS:
            raise InvalidRequest("count must be 1 to %d" % MAX_CLICKS)

    if name == "video.view" and args["fps"] is not None and args["fps"] < 1:
        raise InvalidRequest("fps must be at least 1")

    if name == "mouse.scroll" and abs(args["notches"]) > MAX_SCROLL:
        raise InvalidRequest("notches must be within ±%d" % MAX_SCROLL)

    if name in ("storage.insert", "storage.delete"):
        if (args["image"] is None) == (args["upload"] is None):
            raise InvalidRequest("%s needs either image or upload" % name)
        if args["image"] is not None and not os.path.isabs(args["image"]):
            raise InvalidRequest("image must be an absolute path (koid resolves it, not koictl)")
        if args["upload"] is not None:
            _check_upload(args["upload"])
    if name == "storage.insert":
        if args["mode"] == "cdrom" and args["writable"]:
            raise InvalidRequest("a CD drive cannot be writable")


def _check_upload(upload: dict) -> None:
    """The description of an image a client will send."""
    unknown = sorted(set(upload) - set(UPLOAD_FIELDS))
    if unknown:
        raise InvalidRequest("upload does not take %s" % ", ".join(unknown))
    for field, kind in UPLOAD_FIELDS.items():
        value = upload.get(field)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise InvalidRequest("upload needs %s, as %s" % (field, KIND_NAMES[kind]))

    name = upload["name"]
    if (not name or len(name) > MAX_IMAGE_NAME or name in (".", "..")
            or "/" in name or "\0" in name):
        raise InvalidRequest("upload name must be a file name, without a directory")
    if upload["size"] <= 0:
        raise InvalidRequest("upload size must be more than 0")
    if not re.match(r"^[0-9a-f]{64}$", upload["sha256"]):
        raise InvalidRequest("upload sha256 must be 64 lowercase hex digits")


def required_capability(name: str, args: dict) -> str | None:
    """The capability a validated command needs."""
    if name == "storage.insert" and args["mode"] == "cdrom":
        return STORAGE_CDROM
    return COMMANDS[name].capability


def has_capability(capabilities: frozenset, needed: str | None) -> bool:
    """Whether a target with these capabilities can run a command."""
    if needed is None:
        return True
    if needed == ANY_STORAGE:
        return bool(capabilities & {STORAGE_STICK, STORAGE_CDROM})
    return needed in capabilities
