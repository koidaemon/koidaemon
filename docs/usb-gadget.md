# usb-gadget

For a USB port of the machine running koid that can be a USB *device*, such
as the USB-C port of many Arm boards. With a cable from that port to the
target, Linux makes koid's machine look like a USB keyboard, mouse and
drive to the target. It can also be just the [storage](storage.md) of a
target with any other backend, if that has no USB storage or instead of
its own.

| | |
|---|---|
| Keyboard | yes, at most 6 keys besides the modifiers held at once |
| Media keys | no |
| Mouse | yes: absolute pixels, or relative moves |
| Mouse buttons | left, right, middle, back and forward |
| Snapshot | no: a screen cannot be read over USB, but [`v4l2`](v4l2.md) can add one |
| USB storage | as a stick, read-only or writable; no CD drive, see [below](#why-there-is-no-cd-drive) |

Tested so far:

- from one Radxa Dragon Q8B (Linux 7.3) to another, over the first one's
  USB-C port:
  - in the target's UEFI firmware and in GRUB: booting a 2.6 GiB Debian
    live image from the drive, menu keys, and typing a kernel command
    line. The firmware takes about 100 ms for each report, so a tenth to a
    fifth of a second a character;
  - in the live system, with Linux 7.4: typing (83 characters in half a
    second), combinations, held keys, the absolute and the relative mouse
    with the left, back and forward buttons and the wheel, writing to a
    pushed image, and ejecting and swapping images, which the target
    noticed by itself within a second or two;
  - switching an `otg` port to host and back;
  - power cycles of the target, restarting koid with an image inserted, and
    `release` after switching the target off with a key and a button held
    and an image inserted;
- with a Linux 7.3 target in a virtual machine, where the kernel's
  `dummy_hcd` stands in for the cable: every command, in both mouse modes.

## Configuration

As the keyboard, mouse and USB drive of a target:

```toml
[targets.board-a]
backend = "usb-gadget"
udc = "a600000.usb"                        # optional; the USB device controller
image_dir = "/var/lib/koidaemon/images"    # optional; for copies of images
timeout = 5                                # optional; seconds the target may take to read a key
width = 1920                               # optional; the size mouse positions are in
height = 1080                              # optional
mouse = "absolute"                         # optional; or "relative"
mouse_step = 16                            # optional; pixels per relative report, 1 to 127
```

As the USB drive of a target with another backend, here `nanokvm-usb`:

```toml
[targets.board-b]
backend = "nanokvm-usb"
serial = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5C82073351-if00"
video = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_87538134-video-index0"

[targets.board-b.storage]
backend = "usb-gadget"                     # also takes udc and image_dir
```

The target only sees the devices koid uses. The second one sees a drive, but
no keyboard or mouse besides those of its own backend. A target like the
first with a `storage` table for another backend sees a keyboard and mouse,
but no drive.

`udc` is only needed if the machine has several USB device controllers;
`ls /sys/class/udc` lists them. Each serves one target, and a target has one
gadget. If several targets use this backend, each must set `udc`.

## Setting up the host

The machine needs:

- a port that is a USB device, not a host: `/sys/class/udc` must not be
  empty. A port that can be either may be set to host, see
  [below](#if-sysclassudc-is-empty);
- a kernel with configfs gadgets and the mass storage and HID functions
  (`CONFIG_USB_CONFIGFS_MASS_STORAGE`, `CONFIG_USB_CONFIGFS_F_HID`), Linux
  6.0 or later for `forced_eject`;
- a cable to a USB host port of the target. Take care with cables that
  connect two ports that both supply power: a USB-A to USB-A cable does.

Only root can make a USB gadget, so a command of its own does that from
the same `koid.toml`, and gives the few files and devices koid writes to
the user koid runs as. koid stays without privileges.

| Command | Does |
|---|---|
| `koid-gadget up` | makes a gadget for every target that uses this backend, replacing the ones made before |
| `koid-gadget run` | connects them to their controllers, and keeps them connected |
| `koid-gadget down` | removes them |

[examples/koid-gadget.service](../examples/koid-gadget.service) runs them
under systemd. `--user` names koid's user, if it is not `koid`. Restart the
service after changing which targets use the backend, what for, or their
`mouse`; this ejects what is inserted. Restarting koid does not.

`run` keeps trying because some controllers cannot be started while the
target is off, and so gives the target its USB device within about a second
of power coming on. The kernel may log each failed attempt.

koid's user must be able to write to `image_dir`, which needs room for a
copy of the largest image that is pushed or presented writable. With
systemd, `StateDirectory=koidaemon` in koid's own unit provides the
default one.

### If /sys/class/udc is empty

The port may be set to host in the firmware or, on boards that have one,
in the device tree. There, `dr_mode` says what each controller is set to:

```sh
find /proc/device-tree/ -name dr_mode -print -exec cat {} \; -exec echo \;
```

- `peripheral`: it is a device already, so look for a missing driver.
- `otg`: it can be either, and change while running if its node also has
  `usb-role-switch`. The `role` file of the port in `/sys/class/usb_role`
  says which it is, and takes `device` or `host` from root.
- `host`: set it to `peripheral`, or to `otg` and add `usb-role-switch`.
  This is best done with a device tree overlay, as a changed copy of the
  whole device tree misses kernel updates. Then reboot.

USB devices cannot be plugged into the port while it is a device itself.

On a Radxa Dragon Q8B it is the `usb@a600000` controller that has to be
changed. Both ways work there, and with `otg` the port starts as a device.

## Keyboard and mouse

koid writes the reports of a USB keyboard and mouse to `/dev/hidgN`. The
kernel holds one until the target asks for it, and koid waits for that
before sending the next, so nothing is lost on a target that is slow to
read its keyboard. The target sets the pace.

A target that reads nothing for `timeout` seconds is off, asleep or still
starting: the command fails, and koid takes nothing to be held any more.
`release` waits at most a second for the keyboard and another for the
mouse, and does not fail then. The kernel drops the report that was never
read when the target finds the keyboard again. If the target was only
asleep, it may still read it on waking and take a key to be held until the
next keyboard command.

Mouse positions are pixels of the snapshot if a [`video` table](v4l2.md)
adds a picture. Without one, they are pixels of a screen of `width` x
`height`; those cannot be set as well as a `video` table. The absolute mouse
sends a position as a fraction of the screen, so its middle is the middle
of a target at any resolution. For the relative mouse, set the size to the
target's resolution.

The keyboard says it is a boot keyboard, which firmware needs. Most firmware
that takes a mouse only takes a relative one, for which set
`mouse = "relative"`; see
[Relative mouse](nanokvm-usb.md#relative-mouse) for what to expect of it.

Media keys would need another device on the target's USB, and are left out
for now.

## How images are presented

- An image given by path is presented where it is, read-only: no copy is
  made, however large it is. koid's user must be able to read it. Do not
  change or shorten it while it is inserted. Deleting it is safe: the target
  can still read it, and its space is freed once it is ejected.
- A pushed image, or one inserted `writable`, is copied to `image_dir`
  first. The target's writes go to the copy and are lost when it is
  ejected; the client's file is never changed. The copy is deleted as soon
  as the kernel has it open, so nothing is left behind.
- The size is rounded down to a whole 512-byte sector.

What is inserted is asked of the kernel every time, so it survives a
restart of koid.

`storage.eject` and `release` pull the drive out whether or not the target
is using it. The kernel's polite eject is refused for as long as the
target has the drive locked, and it stays locked after the target has
been switched off, so koid does not use it. Unmount a writable drive on
the target first. If a partition of the old image is still mounted when a
read-only one is inserted, Linux 7.4 rescans the drive about 30 times a
second for as long as it is in.

The drive stays on the target's USB bus when nothing is inserted, as an
empty card reader does.

**Send `release` at the end of a job.** Many targets boot from USB before
their own disk, so an image left inserted takes over the next boot.

## Status

`online` says whether the gadget is connected to its controller. It is
false while the port is switched to host.
`usb_state` is what the kernel says of the connection: `configured` once
the target has found the device, but do not take it to mean that the
target is on: some controllers still say `configured` after the target has
lost power.

If koid-gadget has not been run, every command but `release` fails and says
so.

## Why there is no CD drive

The kernel's mass storage function can be a CD drive, but it limits a CD's
size to 256 x 60 x 75 sectors, less one: 2,359,293,952 bytes, about
2.2 GiB. A larger image is cut off there with no error, only a line in the
kernel log, and the target finds out when it reads past the end. Many
installer and live images are larger than that.

Nor can a drive change between the two while the target watches: whether
it is a CD has to be settled when the target finds it, so a CD drive would
have to be a second one that is always there.

Nearly all such images are hybrids, made to boot from a stick as well as a
CD, so insert them as a stick.
