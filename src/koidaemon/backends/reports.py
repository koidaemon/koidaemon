# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

"""A keyboard and a mouse worked with USB HID reports, for backends that
pass such reports on to the target.

Every report says the whole state of the keyboard, or of the mouse's
buttons, so what is held down is koid's to remember.  These classes do
that and make the reports; a backend inherits from them and sends them.
"""

from __future__ import annotations

import time

from koidaemon import keys
from koidaemon.backends.base import Settings
from koidaemon.errors import ConfigError, InvalidRequest

# A keyboard report has room for this many keys besides the modifiers.
MAX_KEYS = 6

# Wheel steps are signed bytes.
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


def to_mouse_range(position: int, size: int, maximum: int) -> int:
    """Scale a pixel position on a screen of this size to 0..maximum.

    Positions off the screen are pulled back onto its edge.
    """
    if size <= 1:
        return 0
    position = min(max(position, 0), size - 1)
    return round(position * maximum / (size - 1))


class ReportKeyboard:
    """The keyboard methods of a Backend."""

    # What to call the device in errors.
    device_name = ""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        # Modifier bits, and other keys in the order they were pressed.
        self._modifiers = 0
        self._keys: list[int] = []

    def _write_keys(self, report: bytes) -> None:
        """Send an 8-byte report, as a USB boot keyboard's: modifiers, a
        zero and six keys."""
        raise NotImplementedError

    def _send_keys(self, modifiers: int, pressed: list[int]) -> None:
        if len(pressed) > MAX_KEYS:
            raise InvalidRequest("%s can hold at most %d keys besides the modifiers"
                                 % (self.device_name, MAX_KEYS))
        self._write_keys(bytes([modifiers, 0] + pressed + [0] * (MAX_KEYS - len(pressed))))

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
                raise InvalidRequest("%s can hold at most %d keys besides the modifiers"
                                     % (self.device_name, MAX_KEYS))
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


class ReportMouse:
    """The mouse methods of a Backend, which has to set width and height:
    the size of the screen that positions are pixels of."""

    mouse_buttons = tuple(MOUSE_BUTTONS)
    width: int
    height: int
    # Absolute positions are sent as 0 to this, whatever the screen size.
    mouse_max = 0

    def __init__(self, *args) -> None:
        super().__init__(*args)
        # Button bits, and where the pointer was last sent.
        self._buttons = 0
        self._position = (0, 0)

    def _take_mouse_settings(self, settings: Settings) -> None:
        self.mouse_mode = settings.get_str("mouse", "absolute")
        self.mouse_step = settings.get_int("mouse_step", MOUSE_STEP)
        if self.mouse_mode not in MOUSE_MODES:
            raise ConfigError("%s: mouse must be %s"
                              % (settings.where, " or ".join(MOUSE_MODES)))
        if not 1 <= self.mouse_step <= MAX_MOUSE_STEP:
            raise ConfigError("%s: mouse_step must be from 1 to %d"
                              % (settings.where, MAX_MOUSE_STEP))

    def _write_absolute(self, buttons: int, x: int, y: int, wheel: int) -> None:
        """Send a report with a position, each way from 0 to mouse_max."""
        raise NotImplementedError

    def _write_relative(self, buttons: int, dx: int, dy: int, wheel: int) -> None:
        """Send a report with a move of at most MAX_MOUSE_STEP each way."""
        raise NotImplementedError

    def _send_mouse(self, wheel: int = 0) -> None:
        if self.mouse_mode == "relative":
            self._write_relative(self._buttons, 0, 0, wheel)
            return
        self._write_absolute(self._buttons,
                             to_mouse_range(self._position[0], self.width, self.mouse_max),
                             to_mouse_range(self._position[1], self.height, self.mouse_max),
                             wheel)

    def _move_relative(self, dx: int, dy: int, step: int) -> None:
        """Move by (dx, dy) in reports of at most step on each axis."""
        while dx or dy:
            x = max(-step, min(step, dx))
            y = max(-step, min(step, dy))
            self._write_relative(self._buttons, x, y, 0)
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
