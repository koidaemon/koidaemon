# koid's protocol

koid listens on a Unix socket (by default `/run/koidaemon/koid.sock`) and,
if enabled, an HTTP API. Both take the same JSON requests and give the
same JSON replies.

## On the socket

One JSON object per line in each direction. A client can send several
requests on one connection, waiting for each reply before sending the
next. Requests are limited to 64 KiB.

A request names a command, the target, and the command's arguments:

```json
{"command": "keyboard.press", "target": "board-a", "args": {"keys": ["ctrl+alt+delete"]}}
```

The reply is either a result or an error (with one exception: a pushed
storage image, below):

```json
{"ok": true, "result": {}}
{"ok": false, "error": {"code": "unsupported", "message": "board-a (raritan-legacy) cannot do storage.insert"}}
```

Error codes:

| Code | Meaning |
|---|---|
| `invalid` | the request or its arguments are wrong |
| `unknown-target` | no target has that name |
| `unsupported` | the target's KVM cannot do this command |
| `busy` | the KVM is in use elsewhere; trying again later can work |
| `failed` | the KVM could not do it |

### Pushing a storage image

A `storage.insert` with `upload` instead of `image` sends the image's
contents after the request, on the same connection. If the KVM needs
them, koid first answers

```json
{"ok": true, "send": 1048576}
```

and the client sends exactly that many bytes, raw, straight after it;
then koid sends the reply as usual. If the KVM already has the image,
koid sends the reply straight away and the client sends nothing.

koid checks the bytes against the SHA-256 as they arrive, and the KVM
does not keep an image that fails the check. If the KVM fails part way,
koid still reads the rest before replying. A client that stops sending
for 60 seconds is given up on, and its connection closed.

### Upload progress

A `storage.insert` request with `"progress": true` beside `command`,
`target` and `args` also hears how the upload to the KVM is going, if
there is one: before the reply, koid sends lines such as

```json
{"ok": true, "progress": {"done": 1953497088, "total": 3901751296}}
```

with how many bytes of the image the KVM has, at most once for each
percent. An upload that carries on from where an earlier one stopped
starts part way. Only the socket does this; over HTTP the reply comes
alone. koictl asks for it and prints `progress  45 % (1674 MB)` lines on
standard error, with a megabyte of 1,048,576 bytes as LAVA counts one.

### Watching the video

`video.view` hands the connection over to the target's video. For each
frame koid sends

```json
{"ok": true, "frame": 38123}
```

and then exactly that many bytes, raw: one JPEG. The client stops
watching by hanging up. If the video ends first, or sends no frame for
10 seconds (30 for a Linkr, whose video koid opens again when it
stalls), the reply follows the last frame, as a `failed` error. A
request koid refuses, such as one for a target with nothing to watch,
gets its reply straight away and no frames.

With `fps`, the client gets at most that many frames a second, each the
newest when its turn comes. A backend may also capture fewer frames
for it (see the backend's page).

Everyone watching a target shares one capture. A client that reads
slowly misses frames rather than falling behind, and one that reads
nothing for 30 seconds is dropped. Commands for the target still run
while anyone watches, and watching does not hold the KVM. Only the
socket does this: over HTTP, `video.view` is refused as `invalid`.

## Over HTTP

`POST /v1/command` takes a request as its body and returns the reply.
`GET /v1/targets` is the `targets` command.

A pushed storage image takes two requests. `POST /v1/command` with the
`storage.insert` answers `{"ok": true, "send": SIZE}` if the KVM needs the
image. The client then sends `POST /v1/upload` with the same request,
as JSON, in a `Koid-Request` header, and the image as the body
(`Content-Length` must be the size). Its reply is the request's reply. Every request needs the
configured token as `Authorization: Bearer TOKEN`; without it the reply is
401 with the code `unauthorised`.

The HTTP status follows the reply: 200 for a result, and for errors 400
(`invalid`), 404 (`unknown-target`), 422 (`unsupported`), 503 (`busy`) or
500 (`failed`).

## Commands

Commands for one KVM device run one at a time, in the order they arrive;
commands for different devices run in parallel. Several targets can share
a device (all ports of a Raritan switch or a PiKVM Switch do).

### Sharing a KVM

On a switch, the keyboard, mouse, video and USB storage go to one port at
a time. A target holds its KVM while it has keys or mouse buttons held
down, or an image inserted, because changing port would take them away
from it. While it does, only its own commands run on that KVM; the other
targets' commands wait, in turn, until it lets go: `keyboard.up`,
`mouse.up`, `storage.eject` or `release`.

A command that waits longer than `queue_timeout` (in the `[daemon]` table;
600 seconds by default) fails as `busy`, saying who holds the KVM. A hold
that has lasted longer than `hold_timeout` (7200 seconds by default) is
ended, as `release` would, when another target needs the KVM: whoever held
it is assumed to have gone. A client that is finished with a target, such
as a LAVA job ending, should send `release`.

`status` waits for neither: it never changes port.

Arguments marked optional can be left out. Positions are screen pixels
from the top-left corner, and key names are as described in the README.

### targets

No target and no arguments. Returns the targets koid knows:

```json
{"targets": {"board-a": {"backend": "raritan-legacy", "capabilities": ["keyboard", "mouse", "snapshot"], "host": "192.0.2.10", "port": 1}}}
```

### status

Whether the target is reachable and powered, its video if the KVM knows
it, its capabilities and, with `mouse`, the mouse buttons it has:

```json
{"online": true, "video": {"width": 1920, "height": 1080}, "capabilities": ["keyboard", "mouse", "snapshot", "storage.cdrom", "storage.stick"], "mouse_buttons": ["left", "right", "middle"]}
```

`video` is null when there is no signal or the KVM cannot tell without
connecting. Backends may add fields of their own (raritan-legacy adds
`port_name`; pikvm adds `hid`, and on a switch `port`, and `active` for
whether the switch is on it, giving no video when not).

For a target that shares its KVM, `kvm` says who holds it, for how many
seconds, and how many commands are waiting:

```json
{"kvm": {"held_by": "pikvm-switch-b", "held_for": 312, "waiting": 1}}
```

### release

No arguments. Lets go of what holds the KVM: releases keys and mouse
buttons held down, and ejects an image the target inserted. Returns at
once if the target holds nothing.

### snapshot

Needs `snapshot`.

| Argument | Type | |
|---|---|---|
| `format` | string | `png` (the default), `jpeg`, or `native` for whatever the KVM sends |

Returns the screen:

```json
{"format": "png", "width": 1920, "height": 1080, "data": "<base64>"}
```

koid converts the picture when the KVM sends another format (a PiKVM
sends JPEG), so clients get PNG whatever the KVM. Converting JPEG to PNG
keeps JPEG's losses; it only changes the file format. With `native`,
`format` says which the KVM sent, `png` or `jpeg`, and `width` and
`height` can be null if the picture does not say.

### keyboard.type

Needs `keyboard`.

| Argument | Type | |
|---|---|---|
| `text` | string | typed literally; a newline is Enter, a tab is Tab |

### keyboard.press

Needs `keyboard`.

| Argument | Type | |
|---|---|---|
| `keys` | list of strings | combinations such as `"f2"` or `"ctrl+alt+delete"`, pressed one after the other |

Each combination's keys are pressed in the order given and released in
reverse.

### keyboard.down, keyboard.up

Needs `keyboard`.

| Argument | Type | |
|---|---|---|
| `key` | string | one key |

### keyboard.media

Needs `keyboard.media`.

| Argument | Type | |
|---|---|---|
| `keys` | list of strings | media or system keys, pressed and released one after the other |

These keys are not on a keyboard's key page, so they cannot be combined
with other keys or held down. They are named by their browser
[`KeyboardEvent.code`](https://www.w3.org/TR/uievents-code/),
matched case-insensitively:

- media: `AudioVolumeUp`, `AudioVolumeDown`, `AudioVolumeMute`,
  `MediaPlayPause`, `MediaStop`, `MediaTrackNext`, `MediaTrackPrevious`,
  `MediaSelect`, `Eject`
- browser and applications: `BrowserBack`, `BrowserForward`,
  `BrowserRefresh`, `BrowserStop`, `BrowserSearch`, `BrowserFavorites`,
  `BrowserHome`, `LaunchMail`, `LaunchApp1` ("My Computer"),
  `LaunchApp2` (calculator)
- system: `Power` (the target's power button, as its operating system
  sees it), `Sleep` and `WakeUp`

A KVM that cannot send one of the keys asked for refuses the request as
`unsupported`.

### mouse.move

Needs `mouse`.

| Argument | Type | |
|---|---|---|
| `x`, `y` | whole numbers, 0 or more | where to move to |

### mouse.click

Needs `mouse`.

| Argument | Type | |
|---|---|---|
| `button` | `left`, `right`, `middle`, `back` or `forward` | optional; default `left`; only those in the status's `mouse_buttons` |
| `count` | 1 to 10 | optional; default 1, 2 for a double click |
| `x`, `y` | whole numbers | optional, together: move here first |

### mouse.down, mouse.up

Needs `mouse`.

| Argument | Type | |
|---|---|---|
| `button` | `left`, `right`, `middle`, `back` or `forward` | optional; default `left`; only those in the status's `mouse_buttons` |

### mouse.scroll

Needs `mouse`.

| Argument | Type | |
|---|---|---|
| `notches` | whole number, -100 to 100 | positive scrolls up, negative down |

### storage.insert

Needs `storage.stick`, or `storage.cdrom` for a CD.

| Argument | Type | |
|---|---|---|
| `image` | string | absolute path of the image on the machine running koid |
| `upload` | object | instead of `image`: the image the client will send, as `{"name": "disk.img", "size": 1048576, "sha256": "<64 hex digits>"}` |
| `mode` | `stick` or `cdrom` | optional; default `stick` |
| `writable` | true or false | optional; default false; sticks only |

Give either `image` or `upload`. With `upload`, the `name` is a file name
only, with no directory; see "Pushing a storage image" above.

Replaces whatever was presented before. Returns the same as
`storage.status`.

### storage.eject

Needs `storage.stick` or `storage.cdrom`. Disconnects the drive; nothing
happens if nothing is presented.

### storage.status

Needs `storage.stick` or `storage.cdrom`:

```json
{"inserted": true, "image": "koid-0123456789ab-installer.iso", "mode": "cdrom", "writable": false}
```

### storage.delete

Needs `storage.stick` or `storage.cdrom`.

| Argument | Type | |
|---|---|---|
| `image` | string | absolute path of the image on the machine running koid |
| `upload` | object | instead of `image`: the image's `name`, `size` and `sha256`, as for `storage.insert` |

Give either `image` or `upload`; the image is named the same way as when
it was inserted. Deletes the copy of it that the KVM keeps after
`storage.insert`, and any upload of it that stopped part way, ejecting it
first if it is being presented. With `upload`, koid never asks for the
contents. Other images are left alone. Returns `{"deleted": true}`, or
`false` if the KVM had no copy.

A backend that does not keep images refuses it as `unsupported`.

### kvm.reset

Needs `kvm.reset`. Resets the KVM device itself, not the target, and
returns once it answers again. Anything held with `keyboard.down` or
`mouse.down` is let go. Use it when the KVM has stopped answering or
the target has lost its keyboard and mouse.

### video.view

Needs `video.view`. Sends the target's video as JPEG frames on the same
connection until the client hangs up; see "Watching the video" above.

| Argument | Type | |
|---|---|---|
| `fps` | whole number, at least 1 | optional; at most this many frames a second; by default every frame |

Socket only. While anyone watches, `snapshot` answers with the newest
frame rather than capturing one of its own.
