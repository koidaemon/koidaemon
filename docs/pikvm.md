# pikvm

For [PiKVM](https://pikvm.org), and other devices running its kvmd daemon
and HTTP API. Tested with a PiKVM V4 Mini running kvmd 4.61, on a board
running Debian with a 1920x1080 console: every command, with USB storage
checked from the board as a stick and from the PiKVM as a CD. kvmd 4.10
(a PiKVM v2) has the same API for everything koid uses; `status`,
`storage.status` and the video check were run against one.

`storage.list`, `storage.delete`, inserting an image by its stored name
and deleting one the target could write to have not been tried on a
PiKVM: they follow kvmd's source, and are tested against a fake kvmd.

| | |
|---|---|
| Keyboard | yes |
| Mouse | yes, absolute pixels |
| Snapshot | yes; the PiKVM sends JPEG, which koid turns into PNG unless asked not to |
| USB storage | yes, as a stick or a CD drive |

## Configuration

```toml
[targets.pikvm-a]
backend = "pikvm"
url = "https://192.0.2.20"
user = "admin"                       # optional; default admin
password_file = "/run/secrets/pikvm-b"
ca_file = "pikvm-b.pem"              # optional; trust this certificate
verify_tls = true                    # optional; default true
keymap = "en-us"                     # optional; kvmd's default otherwise
timeout = 30                         # optional; seconds per request
```

A PiKVM's certificate is self-signed. Give it to koid as `ca_file`: koid
then trusts that certificate whatever name the PiKVM is reached by.
`verify_tls = false` turns checking off altogether.

### Switches

A PiKVM Switch, or a kvmd KVM with ports of its own such as a GL.iNet
one, serves a target per port. Give each target the same `url` and its
`port` as kvmd names it, unit and channel (the first port is `"1.1"`):

```toml
[targets.pikvm-switch-a]
backend = "pikvm"
url = "https://192.0.2.30"
password_file = "/run/secrets/switch"
port = "1.2"
switch_settle = 1.0                  # optional; seconds to wait after switching
```

The keyboard, mouse, video and USB storage follow the switch's active
port. Before each command but `status`, koid switches to the target's
port if it is not already there (`POST /api/switch/set_active`), waits
until kvmd says it has, then waits `switch_settle` seconds for the target
to find its keyboard and drive. The targets of one switch share a queue,
and a target with keys held or an image inserted keeps the switch on its
port until it lets them go: see "Sharing a KVM" in
[protocol.md](protocol.md). For a GL.iNet Comet X, see also
[gl-inet.md](gl-inet.md).

Only one koid may drive a KVM: two would switch ports under each other.

## How commands map to kvmd

Every request carries the `X-KVMD-User` and `X-KVMD-Passwd` headers.

| Command | kvmd API |
|---|---|
| `status` | `GET /api/streamer` and `GET /api/hid` |
| `snapshot` | `GET /api/streamer/snapshot` |
| `keyboard.type` | `POST /api/hid/print` (kvmd turns text into keys with `keymap`) |
| `keyboard.press` | `POST /api/hid/events/send_key`: each key down in order, then up in reverse |
| `keyboard.down`, `.up` | `POST /api/hid/events/send_key` with a state |
| `mouse.move` | `POST /api/hid/events/send_mouse_move` |
| `mouse.click`, `.down`, `.up` | `POST /api/hid/events/send_mouse_button` |
| `mouse.scroll` | `POST /api/hid/events/send_mouse_wheel`, at most 127 per request |
| `storage.*` | `/api/msd` and its `write`, `remove`, `set_params` and `set_connected` |

kvmd's `send_shortcut` would press a whole combination in one request,
but older kvmd versions do not have it, so koid sends the keys one by one.

kvmd takes mouse positions scaled to -32768..32767 whatever the screen
size, so koid converts pixels using the video resolution.

## Video

kvmd only runs its video streamer while a client watches through its
WebSocket (`/api/ws`), such as an open web interface. While the streamer
is stopped, kvmd has no snapshot and no screen size to give. So for
`snapshot` koid connects to the WebSocket itself, waits up to 10 seconds
for the streamer to see a signal, does its work, and disconnects. kvmd
stops the streamer again a little later.

Mouse commands with a position need the screen size. koid uses the
streamer's when it is running, and otherwise the last size it saw, so it
only has to watch for the first move after koid starts.

When a WebSocket client leaves, kvmd releases every key and mouse button
held down. So after its own WebSocket closes, koid presses again whatever
it holds with `keyboard.down` and `mouse.down`. A program on the target
sees the button go up and down again; a drag carries on, but from where
the pointer was. Closing the PiKVM's web interface releases them too,
and koid does not notice that.

With no signal from the target, such as when it is off, these commands
fail with "no video signal from the target" after those 10 seconds.
`status` reports video only while the streamer happens to be running,
since starting it just to look would make `status` slow.

`status` also gives `hid`: whether the target takes keyboard and mouse
reports, as kvmd last found. It turns false once a report cannot be
sent or the target drops the USB link, such as when it is off or the
cable is not in a host port, and only true again when a report gets
through, so it can lag until the next key or mouse command. A GL.iNet
KVM also gives `connected`: whether a host has found its USB device at
all, which is false when the cable is in the wrong port. On a switch
these are only given for the active port.

To keep the streamer running all the time, at the cost of some CPU on the
PiKVM, set this in its `/etc/kvmd/override.yaml`:

```yaml
kvmd:
  streamer:
    forever: true
```

## USB storage

`storage.insert` uploads the image to the PiKVM's storage, then presents
it:

1. disconnects the drive if something is connected, and deletes the image
   it had if the target could write to it (see below);
2. uploads the image, named `koid-<first 12 hex digits of its SHA-256>-<file name>`,
   unless an image with that name is already there, and waits for kvmd to
   list it (kvmd finds new images by watching its storage, so cannot use
   one for a moment after it is uploaded). A pushed image
   (`koictl storage insert --push-file`) goes straight from the client
   through koid to the PiKVM, and only if the PiKVM does not have it; if
   its contents do not match its SHA-256, the upload is cut short and
   kvmd drops it;
3. sets it as a stick or CD, read-only or writable;
4. connects the drive, and checks that kvmd did what was asked.

With `stored`, the image is one the PiKVM has, so koid skips step 2, and
checks that the image is there and complete before it disconnects
anything.

kvmd quietly ignores settings it cannot honour, such as presenting an
image too big for a CD as one; koid checks the result and reports a
failure rather than presenting something else. (koid itself refuses a
writable CD before asking kvmd.)

A CD image must be at least 600 KiB (300 sectors): Linux's USB gadget
refuses anything smaller, so koid refuses it first.

**The target sees the drive as whichever kind it was when the target
found the PiKVM's USB device**, normally at boot. Switching between stick
and CD is not noticed until the target finds the device again: insert the
image before powering the target on, or make the target re-enumerate it
(on Linux, write 0 and then 1 to the device's `authorized` file in
`/sys/bus/usb/devices/`). A target also needs a driver for the kind of
drive: on Linux, `CONFIG_BLK_DEV_SD` for a stick and `CONFIG_BLK_DEV_SR`
for a CD.

kvmd's drive is only seen by the target while its mass storage function
is part of the PiKVM's USB device; kvmd's `/api/msd` says so as
`online`. A GL.iNet KVM leaves it out until virtual media is turned on in
its settings (`start_cdrom` in `GET /api/system/otg_functions`), and
until then kvmd accepts an image the target never sees. koid refuses to
insert one while `online` is false.

`storage.list` gives every image in kvmd's storage, those uploaded in the
PiKVM's web interface too. One in a subdirectory, such as a mounted
network share, has the directory in its name.

An uploaded image the target could only read stays on the PiKVM, so
inserting it again is quick. One that was presented writable may no
longer be what its name says, so koid deletes it on `storage.eject`, on
`release` and when another image replaces it, and uploads it afresh the
next time. For the same reason it refuses to insert that copy again with
`stored`. It goes by what kvmd says of its drive, so this also covers an
image ejected in the web interface, as long as nothing else has been
selected there since. koid only ever does this to images it uploaded, by
their `koid-` names: any other is kept, written to or not.

koid does not delete the images it keeps; remove them with `koictl
storage delete`, which takes the image's file or, with `--stored`, its
name in the list, or in the PiKVM's web interface when its storage fills
up. Deleting one waits for kvmd to stop listing it, as until then
kvmd refuses to upload another under its name.
