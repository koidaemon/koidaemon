# usb-gadget

For a USB port of the machine running koid that can be a USB *device*, such
as the USB-C port of many Arm boards. With a cable from that port to the
target, Linux makes koid's machine look like a USB drive to the target. It
can be the [storage](storage.md) of a target with any other backend, if
that has no USB storage or instead of its own.

| | |
|---|---|
| Keyboard, mouse | no |
| Snapshot | no |
| USB storage | as a stick, read-only or writable; no CD drive, see [below](#why-there-is-no-cd-drive) |

Tested so far:

- from one Radxa Dragon Q8B (Linux 7.3) to another, over the first one's
  USB-C port: booting a 2.6 GiB Debian live image from the target's UEFI
  firmware, writing to a pushed image, ejecting and swapping images, which
  Linux 7.4 on the target noticed by itself within a second or two, power
  cycles of the target, restarting koid with an image inserted, and
  `release` after switching the target off with an image inserted;
- with a Linux 7.3 target in a virtual machine, where the kernel's
  `dummy_hcd` stands in for the cable: every storage command.

## Configuration

As the USB drive of a target with another backend, here `nanokvm-usb`:

```toml
[targets.board-a]
backend = "nanokvm-usb"
serial = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5C82073351-if00"
video = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_87538134-video-index0"

[targets.board-a.storage]
backend = "usb-gadget"
udc = "a600000.usb"                        # optional; the USB device controller
image_dir = "/var/lib/koidaemon/images"    # optional; for copies of images
```

`udc` is only needed if the machine has several USB device controllers;
`ls /sys/class/udc` lists them. Each serves one target, and a target has one
gadget. If several targets use this backend, each must set `udc`.

## Setting up the host

The machine needs:

- a port that is a USB device, not a host: `/sys/class/udc` must not be
  empty. A port that can be either may be set to host, see
  [below](#if-sysclassudc-is-empty);
- a kernel with configfs gadgets and the mass storage function
  (`CONFIG_USB_CONFIGFS_MASS_STORAGE`), Linux 6.0 or later for
  `forced_eject`;
- a cable to a USB host port of the target. Take care with cables that
  connect two ports that both supply power: a USB-A to USB-A cable does.

Only root can make a USB gadget, so a command of its own does that from
the same `koid.toml`, and gives the few files koid writes to the user
koid runs as. koid stays without privileges.

| Command | Does |
|---|---|
| `koid-gadget up` | makes a gadget for every target that uses this backend, replacing the ones made before |
| `koid-gadget run` | connects them to their controllers, and keeps them connected |
| `koid-gadget down` | removes them |

[examples/koid-gadget.service](../examples/koid-gadget.service) runs them
under systemd. `--user` names koid's user, if it is not `koid`. Restart the
service after changing which targets use the backend; this ejects
what is inserted. Restarting koid does not.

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

If koid-gadget has not been run, `status` and the storage commands fail
and say so.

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
