# koidaemon

koidaemon drives the keyboard, mouse, screen and USB storage of machines
behind KVM-over-IP devices, with the same commands whatever the device.
It was written for automated testing of boards, but works for anything
that needs to type into a machine it cannot otherwise reach.

- **`koid`** is the daemon. It owns the connections to the KVMs, keeps the
  passwords, and runs commands one at a time per device.
- **`koictl`** is the command line client; `koidaemon.client` is the same
  for Python.

The name is short for **K**VM **o**ver **I**P, and is said *koi*, like
the fish. Despite the name, KVMs reached in other ways, such as over USB
or a serial line, are meant to be supported too.

## Backends

| Backend | Devices | Keyboard | Mouse | KVM sends snapshots as | USB stick | USB CD |
|---|---|---|---|---|---|---|
| [`dummy`](docs/dummy.md) | none: a pretend KVM for trying koid | yes | yes | PNG | yes | yes |
| [`jetkvm`](docs/jetkvm.md) | JetKVM | yes | yes | PNG (koid decodes H.264) | yes, read-only | yes |
| [`linkr`](docs/linkr.md) | Radxa Linkr | yes | yes | JPEG | yes, always writable | yes, from firmware 1.8.0 |
| [`nanokvm-usb`](docs/nanokvm-usb.md) | Sipeed NanoKVM-USB, plugged into koid's machine | yes | yes | JPEG | no | no |
| [`pikvm`](docs/pikvm.md) | PiKVM, and devices running its kvmd | yes | yes | JPEG | yes | yes |
| [`raritan-legacy`](docs/raritan-legacy.md) | first-generation Raritan Dominion KX | yes | yes | PNG | no | no |

What has been tested on real hardware so far:

- **raritan-legacy:** keyboard and mouse, on a Dominion KX with firmware
  1.4.9.5.16 and a DCIM-USBG2; snapshots of a Linux text console and of
  test patterns at 640x480 and 800x600. These switches handle no
  widescreen modes; see [docs/raritan-legacy.md](docs/raritan-legacy.md)
  for the resolutions that work.
- **jetkvm:** `status`, `snapshot`, `keyboard`, `storage` and `release`,
  on a JetKVM with firmware 0.5.10 and a board with a 1920x1080 Linux
  console; mouse moves were accepted but not seen, and mouse clicks and
  scrolling were tried only against a fake JetKVM. See
  [docs/jetkvm.md](docs/jetkvm.md).
- **linkr:** every command it has, on a Linkr with firmware 1.6.0 in
  front of a ThinkPad T14s Gen 7, in ThinkPad Setup and in a Linux live
  system booted from the Linkr's own virtual disk; only where the
  absolute mouse lands on a target with more than one screen is still to
  try. Most of them again on firmware 1.8.0, in front of a GNOME laptop.
  See [docs/linkr.md](docs/linkr.md).
- **nanokvm-usb:** snapshots and the keyboard, on a NanoKVM-USB in
  front of a Radxa Dragon Q8B in its UEFI menus and shell; every
  command it has, in front of a Qualcomm RB3gen2 running GNOME at several
  resolutions; and the keyboard and relative mouse in ThinkPad Setup on
  a ThinkPad T14s Gen 7, which ignores the absolute mouse. See
  [docs/nanokvm-usb.md](docs/nanokvm-usb.md).
- **pikvm:** every command, on a PiKVM V4 Mini with kvmd 4.61 and a
  board with a 1920x1080 Linux console. See [docs/pikvm.md](docs/pikvm.md)
  for how a target sees the USB drive.

To add one, see [docs/backends.md](docs/backends.md).

## Install

Needs Python 3.11 or later.

```sh
python3 -m venv .venv
.venv/bin/pip install .
```

It needs `cryptography`, for the raritan-legacy backend's SSL 3.0
handshake, and Pillow, to convert snapshots between formats.

The jetkvm backend also needs aiortc and PyAV, for WebRTC:
`.venv/bin/pip install '.[jetkvm]'`.

The nanokvm-usb backend also needs GStreamer's `gst-launch-1.0` and
its V4L2 source; see [docs/nanokvm-usb.md](docs/nanokvm-usb.md).

## Configure

koid reads `/etc/koidaemon/koid.toml` (or the file given with `-c`). Each
`[targets.NAME]` table is one machine:

```toml
[daemon]
socket = "/run/koidaemon/koid.sock"    # default
socket_mode = "0660"                   # default
socket_group = "koid"                  # optional: who may use koid

[targets.raritan-legacy-a]
backend = "raritan-legacy"
host = "192.0.2.10"
port = 1
password_file = "/run/secrets/raritan"

[targets.pikvm-a]
backend = "pikvm"
url = "https://192.0.2.20"
password_file = "/run/secrets/pikvm-b"
ca_file = "pikvm-b.pem"
```

Passwords are only ever read from files, never written in the
configuration. Relative paths are relative to the configuration file. Each
backend's settings are described in its page under [docs](docs/), and
[examples/koid.toml](examples/koid.toml) is a starting point.

`koid --check` reads the configuration and lists the targets without
starting.

## Run

```sh
koid -c /etc/koidaemon/koid.toml
```

koid logs to standard error and stops cleanly on SIGTERM or Ctrl-C,
removing its socket. Anyone who can open the socket can use every target,
so `socket_mode` and `socket_group` decide who that is.

## Use

```sh
export KOI_TARGET=pikvm-a

koictl targets
koictl info
koictl status
koictl keyboard type --enter root
koictl keyboard press f2
koictl keyboard press ctrl+alt+delete
koictl mouse click --at 640 400 --count 2
koictl mouse scroll -3
koictl snapshot screen.png
koictl snapshot --format jpeg screen.jpg
koictl storage insert --cdrom installer.iso
koictl storage insert --push-file disk.img
koictl storage eject
koictl video view screen.mjpeg
```

`video view` writes the target's video as JPEG frames back to back
(MJPEG) until Ctrl-C, over the socket only; `--fps N` keeps it to at most
N frames a second. To record it as Matroska,
with each frame timed as it arrived:

```sh
koictl video view - | ffmpeg -use_wallclock_as_timestamps 1 -f mjpeg -i - -c copy screen.mkv
```

While `storage insert` uploads an image to the KVM, koictl prints its
progress on standard error, every 5 percent, unless given `--quiet`.

`-t NAME` picks the target instead of `KOI_TARGET`; `--socket` (or
`KOID_SOCKET`) points at a socket other than the default. Results such as
`status` are printed as JSON. `koictl info` gives koid's version, and
`koictl --version` koictl's own.

Exit status: 0 on success, 1 if the command failed, 2 for bad usage, 3 if
the target's KVM cannot do what was asked.

Keys can be named in two ways: short names (`enter`, `esc`, `f2`, `ctrl`,
`shift`, `alt`, `super`, `a`, `1`, `-`, ..., with `r` in front for the
right-hand modifiers) or browser key codes (`KeyA`, `ControlLeft`,
`NumpadEnter`). Join keys with `+` for a combination. Text is typed with a
US keyboard layout. Mouse positions are screen pixels from the top-left
corner.

### Commands

The same list for every backend; [docs/protocol.md](docs/protocol.md) has
the details.

| Command | Does |
|---|---|
| `status` | whether the target is reachable, its video, and what it can do |
| `release` | let go of held keys and buttons and eject storage, so other targets on the KVM can use it |
| `snapshot` | a picture of the screen, PNG unless asked for JPEG or the KVM's own format |
| `keyboard.type` | type text |
| `keyboard.press` | press and release keys or combinations, in order |
| `keyboard.down`, `keyboard.up` | hold and release a key |
| `keyboard.media` | press media and system keys, such as volume or power |
| `mouse.move` | move the pointer |
| `mouse.click` | click a button, optionally after moving |
| `mouse.down`, `mouse.up` | hold and release a button |
| `mouse.scroll` | turn the wheel; positive scrolls up |
| `storage.insert` | present a disk image as a USB stick or CD drive |
| `storage.eject` | disconnect it |
| `storage.status` | what is being presented |
| `kvm.reset` | reset the KVM device itself, not the target |
| `video.view` | watch the target's video as JPEG frames on the same connection, over the socket only |

A command the target's KVM cannot do is refused as unsupported before the
KVM is touched.

`storage.insert` gets the image to koid one of two ways:

* by default, as a path: koid opens the file itself, so it must see it at
  the same path as koictl (koictl turns relative paths into absolute
  ones);
* with `--push-file`, koictl sends the file's contents, over the socket or
  the HTTP API. It sends the name, size and SHA-256 first, and the
  contents only if the KVM does not already have that image. Use this
  when koid runs where it cannot read the client's files, such as in
  another container or on another machine.

### From Python

```python
from koidaemon.client import Client

koi = Client()
koi.call("keyboard.type", "pikvm-a", text="root\n")
koi.call("keyboard.press", "pikvm-a", keys=["ctrl+alt+delete"])
snapshot = koi.snapshot("pikvm-a")
```

## HTTP API

For clients that cannot reach the socket, koid can also serve the same
requests over HTTP. It is off unless enabled, because it puts the targets'
keyboards and USB drives on the network:

```toml
[http]
enabled = true
listen = "127.0.0.1:8470"            # default
token_file = "/etc/koidaemon/token"  # required
cert_file = "koid.pem"               # optional: HTTPS
key_file = "koid.key"
```

Every request needs the token as `Authorization: Bearer TOKEN`. koid will
not start the API without a token, and warns when it listens beyond
localhost without TLS. `koictl --url URL --token-file FILE` (or
`KOID_URL` and `KOID_TOKEN_FILE`) uses it; `--ca-file` trusts a
certificate for HTTPS.

## Security

- The Unix socket gives full control of every target to whoever can open
  it.
- The raritan-legacy protocol uses SSL 3.0 and RC4, both broken: treat the
  switch's password and everything typed as readable by anyone who can
  capture the traffic. See [docs/raritan-legacy.md](docs/raritan-legacy.md).
- A PiKVM's certificate is self-signed; give it to koid as `ca_file`
  rather than turning verification off.
- A JetKVM serves plain HTTP unless HTTPS is turned on in its
  settings, and then with a self-signed certificate; give that to koid
  as `ca_file`. Over `http://` the password and the session cookie are
  sent in clear.

## Tests

```sh
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest
```

No KVM is needed. The tests run the daemon, the HTTP API and koictl for
real, against a recording backend; the pikvm backend against a fake kvmd;
the jetkvm backend against a fake JetKVM, over real WebRTC, when aiortc
and PyAV are installed; the nanokvm-usb backend against a fake CH9329 on
a pseudo-terminal;
and the raritan-legacy backend against a fake switch, with protocol values
recorded from Raritan's own client talking to a real one.

## License

MIT; see [LICENSE](LICENSE).
