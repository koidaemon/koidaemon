# linkr

For the [Radxa Linkr](https://docs.radxa.com/en/linkr/linkr). The
keyboard, mouse and screen go through its public API.

Everything has been tried with a Linkr running firmware 1.6.0, on
Ethernet in front of a ThinkPad T14s Gen 7, in ThinkPad Setup and in a
Linux live system booted from the Linkr's virtual disk, except where the
absolute mouse lands on a target with more than one screen; see
[Tested on hardware](#tested-on-hardware). Radxa's
[developer documentation](https://docs.radxa.com/en/linkr/linkr/develop-guide)
covers less than the Linkr does: the media keys, the back and forward
buttons and the size of a wheel step below were found by trying them.

| | |
|---|---|
| Keyboard | yes; text only as ASCII, tab and newline |
| Media keys | `AudioVolumeUp`, `AudioVolumeDown`, `AudioVolumeMute` and `Power` only |
| Mouse | yes, absolute pixels, or relative moves for targets that ignore an absolute mouse; left, right, middle, back and forward buttons |
| Snapshot | yes; the Linkr sends JPEG, which koid turns into PNG unless asked not to |
| USB storage | not yet |

## Configuration

```toml
[targets.linkr-a]
backend = "linkr"
url = "https://192.0.2.50"
token_file = "/run/secrets/linkr"    # an access token
ca_file = "linkr.pem"                # optional; trust this certificate
verify_tls = true                    # optional; default true
timeout = 30                         # optional; seconds per request
mouse = "absolute"                   # optional; or "relative"
mouse_step = 16                      # optional; pixels per relative event, 1 to 127
```

The API takes an access token rather than the Linkr's password. Make one
in the Linkr's web interface, under System Settings, Access Token,
Generate; it starts with `radxa_linkr_` and is shown only once. Put it in
`token_file`. Deleting it in the same place stops koid at once.

As with a PiKVM, a Linkr's own certificate is best given to koid as
`ca_file`, which koid then trusts whatever name the Linkr is reached by.
koid warns when `url` is plain `http://`, as the access token then
crosses the network in clear.

## How commands map to the API

Every request carries `Authorization: token TOKEN`.

| Command | Linkr API |
|---|---|
| `status` | `POST /api/public/control` with a delay of 0, to check the Linkr answers and takes the token (it refuses an empty list of events) |
| `snapshot` | `GET /api/public/snapshot` |
| `keyboard.type` | `["text", ...]` events of at most 30 characters, with `["delay", 1000]` between them, at most eight to a request |
| `keyboard.press`, `.down`, `.up` | `["keyboard", code, pressed]`, with browser key codes |
| `keyboard.media` | the same, with `AudioVolumeUp`, `AudioVolumeDown`, `AudioVolumeMute` and `Power`: the Linkr has no consumer or system control device, but these four are on its keyboard's own page; it accepts other codes, such as `MediaPlayPause` or `WakeUp`, and sends nothing, so koid refuses them |
| `mouse.*` | `["mouse_abs", buttons, x, y, wheel, 0]`, with buttons left 1, right 2, middle 4, back 8 and forward 16 (Radxa document only the first three; a Linux target sees 8 and 16 as BTN_SIDE and BTN_EXTRA), with x and y from 0 to 1, and a wheel step of at most 20 that scrolls down when positive (the opposite of koid's notches) and is five notches on the target, so koid sends the nearest number of steps to the notches asked, and at least one |
| `mouse.*`, with `mouse = "relative"` | `["mouse_rel", buttons, dx, dy, wheel, 0]`, with a move of at most 127 pixels on each axis |

Every event goes to `POST /api/public/control` as `{"events": [...]}`.
When a request has more than one key or mouse event, each is followed by
`["delay", 20]`, and koid waits for them to play before it answers (see
below).
Radxa advise a pause of about a second after every 30 or so characters
typed, so typing long text is slow: about a second for every 30
characters. The Linkr answers before it has typed the text, so koid
waits for those pauses, and one more for the last 30 characters, before
`keyboard.type` answers; a snapshot straight after it shows the text
typed.

The Linkr takes mouse positions as fractions of the screen, so koid
converts pixels with the size of the last snapshot, taking one first if it
has none. `status` reports no video size: the Linkr cannot say what it
captures without a snapshot, and the last one's size may be out of date.
Each mouse event says which buttons are held and where the pointer is, so
koid keeps both.

Keys held with `keyboard.down` and buttons held with `mouse.down` hold the
KVM (see [protocol.md](protocol.md)); `release` lets go of them.

A target with more than one screen takes the Linkr's absolute positions
across all of them, not just the one the Linkr captures: in GNOME with a
laptop's own panel on beside HDMI, a move to the middle of the HDMI
screen landed near its left edge. Turn the other screens off (for Linux,
`video=eDP-1:d` on the kernel command line turns off a laptop's panel),
or use `mouse = "relative"`.

There is no `kvm.reset`: neither API can reset the Linkr's USB device.
The only reset the web interface makes, `POST /api/device/reset`, is a
factory reset. Mounting or unmounting an image re-plugs the device, but
that would also take away a disk the target may be running from.

## Relative mouse

A Linkr is an absolute mouse by default, which puts the pointer exactly
where asked, but some firmware only follows a relative mouse: ThinkPad
Setup on a T14s Gen 7 ignores the absolute mouse and follows the
relative one. For those, set `mouse = "relative"`.

As with the NanoKVM-USB, a relative mouse cannot say where the pointer
is, so for every `mouse.move` and every click with a position koid first
moves the pointer up and left by more than the whole screen, then moves
it to the position in `mouse_step` steps. The position is only right if
the target moves its pointer one pixel for each pixel asked (ThinkPad
Setup does) and has no pointer acceleration; while a button is held, a
move goes on from where the last one left the pointer, so that a drag
does not drag to the corner. See [nanokvm-usb.md](nanokvm-usb.md) for
more.

What a real Linkr does with relative events, tried in ThinkPad Setup:

- It cuts a move of more than 127 pixels on an axis short to 127, so
  koid never asks for more.
- It loses events sent closer together than about 10 ms: of 40 events
  sent with no delay or with 5 ms between them, some went missing, and
  with 10 ms or more none did. koid puts a delay of 20 ms after each.
  The same goes for keys: in ThinkPad Setup, of 40 presses of the down
  arrow sent five to a request with nothing between them, 14 arrived,
  and with 20 ms between them all 40 did, so koid spaces out the events
  of `keyboard.press` and of every mouse command too.
- It answers a request before playing its events, so koid waits for
  those delays before it answers too. Otherwise a snapshot taken straight
  after a move would catch the pointer on its way.

So a move across a 1280x800 screen in the default 16-pixel steps takes
about two seconds.

## Limits of the public API

**Slow to connect.** A TLS handshake with a 1.6.0 Linkr takes about 0.7
seconds (its certificate's key is 4096-bit RSA), and a request on an
open connection about 15 ms. koid keeps one connection to the public API
open: with a new one for each request, a key's release sent straight
after its press came 0.7 seconds later, long enough for the target to
repeat the key some ten times. If the Linkr closes the connection while
it is idle, koid sends the request again on a new one.

**At most five requests a second.** A 1.6.0 Linkr answers a sixth
request to its public API within a second with HTTP 429, "Too many
requests", and does nothing. koid waits before a request that would be
the sixth, and sends a refused one again after a second, up to three
times.

**At most 128 events a request.** A 1.6.0 Linkr answers a control
request of more than 128 events, delays included, with "control failed".
A relative move across the screen takes more, a step at a time with a
delay after each, so koid sends it as several requests, letting each
play before it sends the next.

**Video settings.** A 1.6.0 Linkr also answers `GET
/api/public/video/quality` (`{"bitrate_mode": 3}`) and `GET
/api/public/video/edid` (`{"edid_mode": 4}`, the EDID it gives the
target) with the access token, the same as `/api/video/quality` and
`/api/video/edid` of the private API. Radxa do not document them and
koid does not use them.

## Tested on hardware

Tried with a Linkr on Ethernet, with its own power supply, in front of a
ThinkPad T14s Gen 7 in ThinkPad Setup (drawn on HDMI at 1280x800), and
in the GNOME live system of a qcom-deb-images installer image booted
from the Linkr's own virtual disk (HDMI at 1920x1080, as a second
monitor beside the laptop's panel), reading the Linkr's input devices
with a small evdev reader. Over USB-C the host saw a "Realtek Linkr USB
LAN" adapter but received no packets and got no DHCP lease. The Linkr
ran firmware 1.0.0 at first and 1.6.0 once it was updated; the update
reset its user, password and access tokens, though not its images.

- Reaching the Linkr over Ethernet and HTTPS, with its self-signed
  certificate (CN localhost) as `ca_file`. The access token is accepted,
  and a wrong one refused with 403.
- `status`: the Linkr refuses an empty list of events ("control
  failed"), so koid sends a delay of 0.
- `snapshot`: JPEG, and the size koid reads from it (1280x800 in
  Setup). With no HDMI signal the Linkr answers "snapshot failed", which
  koid passes on.
- `keyboard.type`: text, Enter and tab; a 450-character script with
  quotes and newlines, typed into a terminal, ran as typed.
- `keyboard.press`, `.down` and `.up` with browser key codes, including
  ctrl+alt+delete (GNOME opened its log-out dialog). Of 40 presses of
  down sent five to a request with nothing between them in Setup, 14
  arrived; with 20 ms between events, as koid sends them, all 40 did.
- `keyboard.media`: AudioVolumeUp, AudioVolumeDown, AudioVolumeMute and
  Power arrive as KEY_VOLUMEUP, KEY_VOLUMEDOWN, KEY_MUTE and KEY_POWER on
  the keyboard. MediaPlayPause, MediaTrackNext, Eject, BrowserBack,
  LaunchApp2, WakeUp, F13 and Help send nothing, though the Linkr
  answers success; Sleep was not tried.
- Back and forward: button bits 0x08 and 0x10 arrive as BTN_SIDE and
  BTN_EXTRA, from both of the Linkr's mice; 0x20 sends nothing. Each
  mouse declares eight buttons.
- `mouse = "relative"` in ThinkPad Setup: moves are 1:1, clicks land on
  the pixel asked, a move of more than 127 is cut to 127, and events
  closer together than about 10 ms are lost. A move of more than 128
  events in one request fails, hence several requests.
- `mouse.scroll`: a positive `wheelV` scrolls down, as Radxa's own
  client says, and each step is five notches (REL_WHEEL -5 for 1, -15
  for 3, horizontally too), whatever the Linkr's `wheel_rate` and
  `wheel_mode` settings. ThinkPad Setup ignores the wheel.

Not yet tried:

- Whether `mouse.move` and clicks land where they should with the
  absolute mouse on a target whose only screen is the Linkr's. ThinkPad
  Setup ignores `mouse_abs`, as it does the NanoKVM-USB's absolute
  mouse, and in GNOME with the laptop's panel and HDMI both on, the
  absolute mouse spans the whole desktop: asked for the middle of HDMI,
  the pointer landed 190 pixels from its left edge.
