# GL.iNet Comet X

The GL.iNet Comet X (GL-RM4PE) is a KVM with four ports. It runs
GL.iNet's fork of PiKVM's kvmd (it reports kvmd 4.82), so koid drives it
with the [`pikvm`](pikvm.md) backend.

Other Comets have one port and no `/api/switch`; leave `port` out for
them.

## Configuration

One target per port, all with the same `url`:

```toml
[targets.board-a]
backend = "pikvm"
url = "https://192.0.2.40"
password_file = "/run/secrets/comet"
verify_tls = false                   # or ca_file, as for a PiKVM
port = "1.1"                         # "1.1" to "1.4"
switch_settle = 3.0
```

kvmd takes `"1.N"` as the Nth port and reports the active one the same
way. Switching takes the Comet X about four seconds, and the target then
finds the KVM's USB device again, so give `switch_settle` about 3
seconds rather than the default 1, or the first keys after a switch can
be lost.

## Cabling

Each port has three sockets:

- **HDMI**: the target's video.
- **USB-C**: the keyboard, mouse and USB storage. The KVM is a USB
  *device* here, so this goes to a USB *host* port on the target, such
  as a type-A socket.
- **USB type-A**: for GL.iNet's own peripherals, such as its ATX board.
  The KVM is the host here, so a target plugged in here sees nothing.

Switching ports moves the video and the USB-C link together; there is no
separate USB switch to set.

## Turn on virtual media

GL.iNet ships the Comet X with its mass storage function left out of
its USB device. Until it is turned on, kvmd's `/api/msd` gives
`"online": false` and koid refuses to insert an image, which the target
would never see. Turn on virtual media once in the Comet's web
interface, or with the API:

```sh
curl -sk -X POST -H "X-KVMD-User: admin" -H "X-KVMD-Passwd: $PASSWORD" \
    "https://192.0.2.40/api/system/otg_functions?start_cdrom=true"
```

`start_cdrom` is the image drive kvmd uses for both sticks and CDs,
despite its name. The setting is kept, but changing it makes the KVM's
USB device leave and come back on the active port's target, so do it
while nothing is running. `GET /api/system/otg_functions` shows it, and
`GET /api/msd` then gives `"online": true`.

## Checking the USB link

`GET /api/hid` on the Comet X has `connected`: whether a host has found
the KVM's USB device on the active port. False with a target on that
port means the cable is in the wrong socket, or the target's USB port is
not a working host. koid's `status` gives kvmd's `hid` view of the
keyboard and mouse.

`GET /api/switch` also has `usb_otg.links` and `video.links`, one per
port, but they can read false while the video works, so do not rely on
them.
