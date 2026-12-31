# linkr

For the [Radxa Linkr](https://docs.radxa.com/en/linkr/linkr). The
keyboard, mouse and screen go through its public API, and disk images
through the API its own web interface uses.

Everything has been tried with a Linkr running firmware 1.6.0, on
Ethernet in front of a ThinkPad T14s Gen 7, in ThinkPad Setup and in a
Linux live system booted from the Linkr's virtual disk, except where the
absolute mouse lands on a target with more than one screen, and most of
it again with firmware 1.8.0; see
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
| USB storage | yes, with the Linkr's password: as a USB stick the target can write to or, from firmware 1.8.0, a read-only CD |
| Video | `video.view`, with the Linkr's password |

## Configuration

```toml
[targets.linkr-a]
backend = "linkr"
url = "https://192.0.2.50"
token_file = "/run/secrets/linkr"    # an access token
user = "admin"                       # optional; for USB storage
password_file = "/run/secrets/linkr-password"   # optional; ditto
keep_images = false                  # optional; keep sticks too, see USB storage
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

USB storage needs more than the access token: the Linkr's own user and
password, the ones you log in to its web interface with. Without
`password_file` the target has no USB storage.

As with a PiKVM, a Linkr's own certificate is best given to koid as
`ca_file`, which koid then trusts whatever name the Linkr is reached by.
koid warns when `url` is plain `http://`, as the access token, and the
password's hash for USB storage, then cross the network in clear.

## How commands map to the API

Every request carries `Authorization: token TOKEN`.

| Command | Linkr API |
|---|---|
| `status` | `POST /api/public/control` with a delay of 0, to check the Linkr answers and takes the token (it refuses an empty list of events) |
| `status`, with `password_file` | also the Linkr's model, serial number and firmware version (`device`), read once with `GET /api/device/info` and `/api/device/version` of the private API the first time USB storage logs in, so that `status` itself never logs in |
| `snapshot` | `GET /api/public/snapshot` while the Linkr is in its WebRTC video mode; in MJPEG, the newest frame while anyone watches, or else a new frame from the video (see [Watching the video](#watching-the-video)) |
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

The five requests a second the Linkr takes would make a pointer that
follows someone's hand jump. So when an absolute move comes within half a
second of the last one, and it cannot go
[with the video](#watching-the-video), koid sends it as ten steps in one
request, which take a fifth of a second: the pointer glides, and arrives
that much later. A move on its own goes straight there.

Keys held with `keyboard.down` and buttons held with `mouse.down` hold the
KVM (see [protocol.md](protocol.md)), and so does an image koid has
mounted. `release` lets go of the keys and buttons and ejects the image.

koid learns the screen's size, which it needs to place the pointer, from
its first picture. If it has had none when the first mouse command comes,
it moves the pointer by a pixel and back, which wakes a target's screen,
and waits up to 20 seconds for a picture. If none comes, that command
fails.

A target with more than one screen takes the Linkr's absolute positions
across all of them, not just the one the Linkr captures: in GNOME with a
laptop's own panel on beside HDMI, a move to the middle of the HDMI
screen landed near its left edge. Turn the other screens off (for Linux,
`video=eDP-1:d` on the kernel command line turns off a laptop's panel),
or use `mouse = "relative"`.

There is no `kvm.reset`: neither API can reset the Linkr's USB device.
The only reset the web interface makes, `POST /api/device/reset`, is a
factory reset. Before firmware 1.8.0, mounting or unmounting an image
re-plugs the device, but that would also take away a disk the target may
be running from.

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

The private API's connections are kept open in the same way. On 1.8.0 a
handshake took 0.6 seconds, and 1.3 while someone watched the video. With
two new connections for each `storage.status`, keys and the mouse waited
2.5 to 2.7 seconds for it, and with one kept open, less than 0.1. A
request that finds every connection in use, for one by a mount, opens
another rather than wait.

**At most five requests a second.** A 1.6.0 Linkr answers a sixth
request to its public API within a second with HTTP 429, "Too many
requests", and does nothing. koid waits before a request that would be
the sixth, and sends a refused one again after a second, up to three
times. A 1.8.0 Linkr limits its private API in the same way, over all its
requests together; koid only sends a refused one again, as it seldom
makes that many.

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

## USB storage

`storage.insert` uploads the image to the Linkr, then presents it:

1. logs in with `user` and `password_file`;
2. unmounts whatever else is mounted;
3. uploads the image, named `koid-<first 12 hex digits of its SHA-256>-<file name>`,
   and mounts it.

Firmware 1.8.0 lets the Linkr's USB device go without mass storage, and
a Linkr updated to it from 1.7.0 had it off. It then takes an upload but
refuses to mount it ("enable and apply mass storage before inserting
media"), so koid asks first and refuses the insert before uploading
anything. Turn on "Virtual CD-ROM and disk" in the Linkr's web
interface, under Advanced settings, USB gadget, then save and apply the
configuration. Earlier firmware has no such setting.

From firmware 1.8.0 the Linkr has two drives, a read-only CD drive and a
disk, and picks one by the image's extension: `.iso` goes in the CD
drive and `.img` in the disk. koid presents an image as it is asked to,
whatever it is called, by storing it under a name that ends as the drive
needs: with `--cdrom`, `disk.img` is stored as `...-disk.img.iso`, and
without it `installer.iso` as `...-installer.iso.img`. Earlier firmware
presents everything as a disk, so there koid refuses `--cdrom`.

Though it has two drives, the Linkr presents only one image at a time,
and the old one has to come out before another goes in. koid does that
itself on an insert.

A Linux target locks a CD drive as soon as it sees a disc in it, even
when nothing uses it. The Linkr cannot take the disc out of a locked
drive, not from its own web interface either, so `storage.eject`,
`release` and an insert that replaces the CD fail and say so. Unlock the
drive on the target, then try again:

```sh
eject -i off /dev/sr0
```

The target locks it again when the next disc goes in. An image presented
as a USB stick has no such lock, unless the target has it mounted.

The target can always write to a USB stick the Linkr presents, so an
image inserted without `--writable` is writable all the same, as
`storage.status` says. Writes reach the image stored on the Linkr and stay
there, so a stored image is not what its name says once a target has had
it as a stick. A CD is read-only, and stays as it was uploaded.

So what koid does with its image once `storage.eject`, `release` or an
insert of another image takes it out goes by how the Linkr presented it,
whatever `--writable` said:

- **A CD is kept**, and inserting it as a CD again needs no upload. Kept
  images take up space on the Linkr until they are deleted in its web
  interface.
- **A stick is deleted**, and uploaded again the next time, so that every
  insert starts from a clean copy. An insert that finds a whole copy of a
  stick left from before, such as by a koid that stopped before it could
  eject, uploads it again too. Inserting the image koid presents already
  leaves it alone.

An image inserted both ways is stored twice, under the two names above,
so what a target writes to the stick never reaches the CD. Images koid
did not upload, without the `koid-` prefix, are never deleted.

`keep_images = true` keeps sticks as well, and inserting one again mounts
the stored copy without uploading it, which saves the upload but gives
the target whatever was written to it last time. Use it only for images
nothing writes to, or where that does not matter; to start afresh, delete
the image in the Linkr's web interface.

The Linkr wants an image's MD5 before any of it is sent, so koid reads a
file twice, once for the MD5 and once to send it. An image a client
pushes (`koictl storage insert --push-file`) is kept in a temporary file
on the machine running koid while it is sent, so that needs room for it.

An upload that stopped part way is kept as `NAME.incomplete`, and
inserting the same image again carries on from where it stopped: it was
never presented, so nothing wrote to it. koid never deletes it; the
Linkr's web interface can. koid waits up to two minutes (or the target's
`timeout`, if longer) for the Linkr to answer each chunk: part way
through a 3.9 GB upload, a 1.6.0 Linkr sometimes said nothing for more
than 30 seconds, at a different chunk each time, and the next upload
carried on. If the connection drops, koid waits five seconds, connects
again and carries on from the chunk the Linkr asks for, giving up after
five tries in a row that get no further. When it gives up, or the Linkr
does not answer a chunk in time, the error says at which chunk the
upload stopped, how fast it had been going and how much space the Linkr
has left. Uploads are slow: a 3.6 GB image took 16 minutes, about
3.3 MB/s.

A ThinkPad T14s Gen 7 booted from an installer image presented this way
(MBR and FAT32), listed in its F12 menu as "USB HDD Linkr Virtual
Media". It did not list Debian's arm64 live ISO, a hybrid ISO, presented
the same way.

Before firmware 1.8.0, mounting and unmounting re-plug the Linkr's whole
USB device, keyboard and mouse included, so the target sees them
disconnect for a couple of seconds, and anything held with
`keyboard.down` or `mouse.down` is let go; koid then counts them as
released. Firmware 1.8.0 leaves the USB device plugged in, so koid
counts them as still held. koid does not mount again an image that is
already mounted.

## Watching the video

With `password_file` set, the target has `video.view` (see
[protocol.md](protocol.md#watching-the-video)). For the first viewer
koid

1. reads the Linkr's video mode with `GET /api/video/codec`
   (`{"video_codec": N}`: 0 WebRTC, 1 MJPEG, 2 H.264, 3 H.265) and,
   unless it is already 1, sets it to 1 with `POST /api/video/codec`
   and waits 0.8 seconds for it to settle;
2. asks for a media token with `POST /api/rtc/whep {"offer": "ws_mjpeg"}`,
   which answers `{"answer": TOKEN, "stream_id": N}`;
3. opens `wss://LINKR/ws/media?authorization=TOKEN` with the subprotocol
   `ws-media`, on which the Linkr sends every frame as one JPEG in a
   binary message, and hands each to the viewers as it is.

It fails if the Linkr sends no picture within `timeout` seconds, for one
when the target sends no video: with no HDMI signal, a Linkr running
firmware 1.8.0 sends nothing on the media WebSocket, and may close it
after 20 seconds or more. When this was tried, it sent nothing on that
WebSocket, or on others opened beside it, once the signal was back either,
as when a key press wakes the target's screen. So koid opens another in
its place every 7 seconds until a picture comes. Everyone watching shares
the one media WebSocket.

A viewer's `fps` is not passed on to the Linkr, which sends 25 to 60
frames a second whatever is asked: koid knows of no frame rate setting
for its MJPEG. koid still reads every frame, and only sends each viewer
fewer.

**The Linkr's video stalls.** Now and then a new media WebSocket sends
one picture, or a few, and then nothing, while the connection stays
open; on a Linkr running firmware 1.6.0 this happened to a third to a
half of them. The Linkr's own web interface then tells the user to reload the
page. koid instead opens another WebSocket, with a new token, when the
frames stop for 2 seconds, or have not started 7 seconds after the
WebSocket opened: a new WebSocket may send the last picture the Linkr
has straight away, but the new frames took up to 6 seconds to come. It
keeps the video mode as it is and tries until the frames come again, so
viewers of a Linkr wait 30 seconds for a frame, not 10, before they are
told the video has stopped.

**Keys and the mouse go with the video.** The public API's five requests a
second are too few for typing. At 100 words a minute on a T14s, 8 of 44 keys were
held for more than half a second, so GNOME repeated them, and the last
arrived 6 seconds late. The Linkr's web interface sends its input on the
media WebSocket instead, which has no such limit, so koid does too while
anyone watches: `keyboard.press`, `.down` and `.up`, and letting go on
`release`. Each is a binary message: a byte 1, then protobuf with whether
the key is down (field 1) and its browser key code (field 3).

So do `mouse.move`, `.down`, `.up` and `.click` with `mouse = "absolute"`:
a byte 2, then protobuf with the kind of message (field 1, 1 for a move),
the buttons held (field 2) and the position from 0 to 1 (fields 3 and 4,
doubles). The pointer then follows up to 50 moves a second, without
gliding. This needs the mouse mode in the Linkr's web interface set to
absolute (`coordinate_mode` 0 in `/api/mouse`): in its relative mode the
Linkr ignores these positions, though not those sent through the public
API. koid reads the mode when the first viewer comes, and does not change
it; if it is relative, the mouse stays on the public API. Scrolling always
does, because the Linkr's wheel settings change what a wheel sent with
the video does.

The Linkr takes these even on a WebSocket whose video has stalled. While
koid opens another in its place, and when nobody watches, they go through
the public API. The target sees the same keyboard and mouse: a key held
one way can be let go of the other.

**koid leaves the Linkr in MJPEG.** The video mode is the Linkr's,
shared by everyone using it, so once anyone has watched through koid,
the Linkr's own web interface shows the MJPEG picture too. koid does
not switch it back when the last viewer leaves or when koid stops,
because on firmware 1.6.0 and 1.7.0 that can hang the Linkr: switching
back to WebRTC (`POST /api/video/codec {"video_codec": 0}`) after
MJPEG has been streamed made the Linkr's web server stop answering
within one to six tries. It still accepted connections and answered
ping, but only a power cycle brought it back. On 1.6.0 this happened
when the switch came straight after the media WebSocket closed; on
1.7.0, waiting 10 seconds first did not help. Staying in MJPEG, it did
not hang in 20 tries. On 1.8.0, 30 switches back did not hang it, viewers
killed part way included, but it hung once, on the first switch of a
test run started soon after another was killed part way, so koid leaves
it in MJPEG there too. This has been reported to Radxa. To put the
Linkr back in WebRTC, use its web interface, knowing that it may then
need a power cycle.

**Snapshots in MJPEG come from the video.** The public API's snapshot
answers "snapshot failed" in any mode but WebRTC. While anyone
watches, `snapshot` gives the newest frame. While nobody does, it
opens the media WebSocket as a viewer would, skips the first frame,
which may be an old picture the Linkr had, and gives the next one; this
takes a few seconds. If the public snapshot fails while koid does not
know the Linkr is in MJPEG, as after koid restarts, koid reads the
video mode and, unless it is WebRTC, does the same. The keyboard and
mouse are not affected.

Steps 1 to 3 were tried on a Linkr running firmware 1.6.0 in front of a
ThinkPad T14s Gen 7 at 1920x1080: the first frame came in under four
seconds, and snapshots taken meanwhile came from the frames.
`video.view` was tried through koid in front of a Radxa Dragon Q8B at
1920x1080, on firmware 1.6.0 and 1.7.0: about 60 frames a second, with
the stalls above, and a new WebSocket got the frames going again within
a few tries; through koid, one view stalled after its first frame and
got its frames again 8.5 seconds later. With the Linkr left in MJPEG on
1.7.0, `snapshot` with nobody watching took 4 seconds, and 6 seconds
straight after koid restarted, when it first had to ask the video mode.
On firmware 1.8.0, in front of a GNOME laptop at 1920x1080: the first
frame in about 2 seconds, about 53 frames a second for one viewer and
45 each for two sharing the video, `snapshot` in half a second while
watched and 3.5 seconds while not, and typing seen live while watched.
With HDMI unplugged, koid opened the video again about every 8 seconds,
got nothing, and ended the views after 30 seconds; a viewer that came
back once HDMI was plugged in again got its frames. A still screen, the
laptop's lock screen, came at the same rate as a changing one, but the
lock screen turned the laptop's display off after about 30 seconds,
which to the Linkr is the same as HDMI unplugged.

## The Linkr's private API

The public API has no virtual media, but the Linkr's own web interface
does: its Virtual Disk page uploads, mounts, unmounts and deletes `.iso`
and `.img` images. koid does what that page does, read from the
JavaScript a Linkr running firmware 1.6.0 serves. None of it is
documented by Radxa, and it may change between firmware versions.

**Login.** The private API does not take the access token. It takes a
login with the Linkr's own user and password, as Radxa's harness-linkr
client also does:

- `POST /api/account/login` with `{"username": ..., "passwd": ...}`,
  where `passwd` is the lowercase hex SHA-256 of `RADXA_FIXED_SALT_v1`
  followed by the password;
- the answer's `data.token` is a JWT, sent as `Authorization: Bearer
  JWT` on later requests (`/api/account/refresh` renews it);
- a login ends the token from the same user's last one (seen on 1.8.0),
  so koid's threads share a login, and koid logs in again if someone
  else has;
- answers are `{"code": 0, "message": ..., "data": ...}`, and HTTP 403
  means the token was refused.

**Managing images**, over HTTP:

| Request | Does |
|---|---|
| `GET /api/storage/list` | `{"list": [{"name", "md5", "size", "mod_time"}], "mounted": NAME or ""}` |
| `GET /api/storage/space` | `{"total", "used", "free"}` in bytes (13.5 GB on a 1.6.0 Linkr) |
| `GET /api/virtual/device` | `{"ncm", "uac", "ums"}`: which USB gadget functions are on |
| `GET /api/usb/status` | firmware 1.8.0: the USB device's functions as set (`desired`) and in use (`applied`), among them `mass_storage`, whether a change is still being applied (`phase`, `pending`), and under `observed.luns` each drive's `cdrom`, `read_only`, `file` and `media_present` |
| `POST /api/storage/mount` `{"filename": NAME}` | presents an image to the target |
| `POST /api/storage/unmount` | disconnects it (the page does this before every mount) |
| `DELETE /api/storage/file` `{"filename": NAME, "md5": MD5}` | deletes an image |

Firmware 1.8.0's web interface changes the USB device's functions with
`PUT /api/usb/config` and `POST /api/usb/apply`; koid only reads them.

Mounting takes only a file name: the page offers no choice of CD or
stick, and no read-only setting. A 1.8.0 Linkr refuses an unmount with
"host prevents medium removal" when the target has locked the drive, and
its page says media are never forcibly removed. It also refuses about
one mount, unmount or delete in twelve with "another USB operation is in
progress", and takes it a second or so later; koid asks again for up to
30 seconds. Deleting an `.incomplete` file needs the MD5 the list gives
for it: without, the Linkr answers success and deletes nothing. Each of
these answers `{"code": 0, "data": {}}` on success. The list's `md5` is
empty even for an image uploaded with one, so it cannot say whether an
image is already there.

**The Linkr itself.** With the same login, `GET /api/device/info` answers
the model, serial number (`sn`) and MAC addresses, and `GET
/api/device/version` the firmware version, which the web interface shows
next to the latest one Radxa offer. The Linkr in front of the T14s Gen 7
said 1.0.0 until it was updated, and now says 1.6.0. The update reset
it: its user and password had to be set up again and its access tokens
were gone, though its uploaded images were still there.

**Mouse settings.** `GET /api/mouse` answers how the Linkr sends mouse
events to the target, set on the web interface's Mouse page:
`queue_limit` (8), `send_interval` in ms (6) and `move_event_ttl` in ms
(32), among others. The page says a move left waiting longer than
`move_event_ttl`, or beyond `queue_limit` events, is thrown away. That
may be why relative moves sent back to back go missing; it does not
explain the lost keys. koid leaves these settings alone.

**How the target sees it**, tried with a Linux laptop as the target:

- The Linkr is one USB 2.0 device, "Radxa Linkr USB Gadget" (`1d6b:0104`),
  with three HID interfaces for the keyboard and mouse and, while an
  image is mounted, a mass storage interface.
- Before firmware 1.8.0 a mounted image is a removable disk ("Linkr
  Virtual Media", SCSI type 0), never a CD, and the target can write to
  it: writes reach the image stored on the Linkr and are still there
  after unmounting and mounting again. There is no read-only setting.
- With firmware 1.8.0 the target always sees both drives, empty when
  nothing is mounted: a CD drive (`/dev/sr0` on Linux), and a disk that
  it can write to.
- Before firmware 1.8.0, mounting and unmounting re-plug the whole
  gadget, keyboard and mouse included: the target sees the Linkr
  disconnect and come back about two seconds later, so anything held
  down is released.
- A mount usually reached the target within a few seconds, and the
  mount request itself took about four. Once, a mount sent less than a
  second after an unmount took about 90 seconds to show up on the
  target.
- `ums` in `/api/virtual/device` stayed false throughout, image mounted
  or not, so it says nothing about the virtual disk.
- The Linkr's clock went back to 2021 when it restarted, so `mod_time`
  in the list cannot be trusted.

**Uploading** goes over the WebSocket at `/ws`, as protobuf `WsMessage`
messages. Each carries the JWT in its `Token` field (2), a
`MessageType` (field 1) and one request:

Every answer has `Message` (field 4) `success` when it worked.

1. `UploadFileStart` (type 8, request in field 20): upload type
   `VirtualDisk` (0), file name, the file's MD5 as hex, its size, and the
   number of 2 MiB chunks. The answer (field 21) has `NextChunkIndex`,
   where to start, so an interrupted upload can carry on.
2. `UploadFileChunk` (type 9, field 22): upload type, name, MD5, chunk
   index and up to 2 MiB of data. Each answer (field 23) gives the next
   chunk index wanted.
3. `UploadFileEnd` (type 10, field 24) once every chunk is sent. The
   Linkr then checks the MD5, which takes a while for large files. About
   one time in twelve a 1.8.0 Linkr answers "upload file end failed", and
   succeeds when asked again a second later; koid asks up to five times.
4. `UploadFileCancel` (type 11, field 26) gives up.

An answer with `MessageCode` 1 and `Message` `no_space` means the Linkr
is full; `MessageCode` 403 means the token has expired.

Once a minute the Linkr sends a `Ping` (type 0, field 5, holding the
text `ping` in its field 1), whether or not an upload is going on. If it
has no answer by the next one it closes the connection, without a close
frame, so uploads used to break off after about 100 seconds. The answer
is a `pong` (type 888) with the JWT in `Token` and the ping's text in
field 1 of field 6. A 1.8.0 Linkr refuses one without the JWT, with
`MessageCode` 403, `Message` `no permission` and no `MessageType`, and
it does not count; it takes one with the JWT without a word. koid
answers each ping as it comes, whatever the upload is waiting for. The
web page also sends a `Ping` of its own every minute; koid does not.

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
  failed"), so koid sends a delay of 0. With the password, the model
  (Radxa Linkr) and firmware version.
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
- USB storage over the private API: login, list, space, upload over
  `/ws`, mount, unmount and delete; what a wrong password gets (HTTP 200
  with code 1, "password incorrect"); and how a target sees a mounted
  image on 1.6.0, a writable removable disk, never a CD.
- `storage.insert`, `.eject` and `.status` through koid. A
  3.6 GB image took 16 minutes to upload, including koid hashing it on a
  worker with an SD card, about 3.3 MB/s; with koid stopped at 1.08 GB
  of 3.9 GB, inserting again carried on from there.
- Booting the target from a Linkr image: the qcom-deb-images installer
  image (MBR and FAT32, 3.9 GB) showed up in the T14s's F12 menu as "USB
  HDD Linkr Virtual Media" and booted to GRUB and a live system, where
  Linux saw it as a removable USB disk.

Retried through koid with firmware 1.8.0, in front of a Linux laptop
running GNOME (HDMI at 1920x1080, `mouse = "relative"`): `status`,
`snapshot`, typing every printable ASCII character (a snapshot straight
after showed all of it), a key held down until `release`, the volume
keys, and `storage.insert`, `.eject` and `release`, the target seeing
the image's files; eject and release deleted koid's image each time.
Mass storage had to be turned on first (see [USB storage](#usb-storage)).
Each relative move passed GNOME's top-left hot corner, which opened its
overview, and pointer acceleration put the pointer elsewhere than asked.

Also on 1.8.0, a 1 GB ISO went up through koid on one connection in three
and a half minutes, about 5 MB/s, with three pings answered on the way.
A Linux target then read back exactly what was sent.
Another upload of it carried on from a part left by an earlier koid, and
again from the chunk it had got to after the connection was cut on
purpose; that copy read back intact too.

On 1.8.0 a Linux target saw an ISO and a FAT disk image each as a CD
and as a USB stick, as asked, and what it wrote to the disk image was
there when it mounted it again. With the CD drive locked, `storage.eject`
and an insert were refused, and worked once it was unlocked.

What koid keeps was tried on 1.8.0 as well, with images of a few
megabytes. A CD stayed on the Linkr after `storage.eject`, `release` and
an insert of another image; inserting it again uploaded nothing, also
with `--push-file` and after koid restarted, and the target read it back
intact. A stick was gone after each of the three. One the target had
written to, still mounted when koid was killed, was uploaded afresh by
the next koid and read back clean. With `keep_images = true` a stick
stayed, with what the target had written to it. A key held down across an
insert and an eject stayed down on the target until `release`.

Not yet tried:

- Whether `mouse.move` and clicks land where they should with the
  absolute mouse on a target whose only screen is the Linkr's. ThinkPad
  Setup ignores `mouse_abs`, as it does the NanoKVM-USB's absolute
  mouse, and in GNOME with the laptop's panel and HDMI both on, the
  absolute mouse spans the whole desktop: asked for the middle of HDMI,
  the pointer landed 190 pixels from its left edge.
- What happens to the viewers when the target's picture changes size.
- Why one mount sent straight after an unmount took about 90 seconds to
  reach the target (not seen through koid).
- Why Debian's testing arm64 live GNOME ISO (a hybrid ISO, 3.6 GB),
  mounted the same way, was not in the F12 menu, even after a restart.
