# nanokvm-usb

For the [Sipeed NanoKVM-USB](https://wiki.sipeed.com/hardware/en/kvm/NanoKVM_USB/introduction.html),
a KVM that plugs into the machine running koid rather than the network.
Its HDMI input comes in as a USB video capture device, and its keyboard and
mouse are driven through a serial port. koid talks to both directly, so
Sipeed's browser or desktop client is not needed (and must not hold the
serial port while koid uses it).

Tested on a Debian arm64 host with a NanoKVM-USB (CH9329 chip V1.8):

- in front of a Radxa Dragon Q8B: snapshots, and the keyboard in the
  board's UEFI setup menus and UEFI Shell, which has no pointer;
- in front of a Qualcomm RB3gen2 running Debian with GNOME, at the GDM
  login screen and in a session: snapshots at 1920x1080, 1280x720 and
  1024x768, with the target at 1920x1080, 1280x1024 and 1024x768;
  clicks, double clicks and drags, which land on the pixel aimed at in
  the snapshot; all five buttons and the wheel; shift held across a
  click; typing mixed-case text with shifted symbols; media and system
  keys; the relative mouse; and `kvm.reset`;
- in front of a Lenovo ThinkPad T14s Gen 7 (Snapdragon X2 Elite, BIOS
  N4PET33W 1.14), in ThinkPad Setup: snapshots, the keyboard, and
  the relative mouse with clicks. Setup ignores the absolute mouse;
- in front of a Radxa Dragon Q8B at a Debian 13 text console: typing
  mixed-case text with every shifted symbol, `release` letting go of a
  held key (its auto-repeat stops), typing a character whose key is
  held, and `kvm.reset` letting go of a held key.

| | |
|---|---|
| Keyboard | yes, at most 6 keys besides the modifiers held at once |
| Media keys | yes, all of `keyboard.media`'s |
| Mouse buttons | left, right, middle, back and forward |
| Mouse | yes, absolute pixels, or relative moves for targets that ignore an absolute mouse |
| Snapshot | yes, captured with GStreamer as JPEG, which koid turns into PNG unless asked not to |
| USB storage | no; the NanoKVM-USB has none |
| Reset | yes, the CH9329 chip |

## Configuration

```toml
[targets.nanokvm-usb-a]
backend = "nanokvm-usb"
serial = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5C82073351-if00"
video = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_87538134-video-index0"
width = 1920                       # optional; default 1920
height = 1080                      # optional; default 1080
timeout = 10                       # optional; seconds
key_interval = 0.05                # optional; seconds between key reports
mouse = "absolute"                 # optional; or "relative"
mouse_step = 16                    # optional; pixels per relative report, 1 to 127
gst_launch = "gst-launch-1.0"      # optional; GStreamer's command
```

The NanoKVM-USB shows up as two USB devices: a QinHeng serial port
(`1a86:55d3`) and a MacroSilicon MS2130 capture device (`345f:2131`).
Name them by their `/dev/serial/by-id/` and `/dev/v4l/by-id/` links, which
stay the same across reboots and replugging, unlike `ttyACM2` or `video0`.
The capture device has two nodes; use `video-index0`.

Give each NanoKVM-USB one target, and run one koid for it. koid keeps the
serial port open between commands, so two targets or two koids on the
same port can read each other's answers. Two targets on one NanoKVM-USB
were seen to fail as "did not answer" or with a wrong checksum.

`width` and `height` are the size koid asks the capture device for. The
MS2130 scales the target's picture to it, so it need not match the
target's resolution; mouse positions are pixels in this size, which is
also the snapshot's size.

## Setting up the host

koid needs GStreamer's command line tool and its V4L2 source:

```sh
apt install gstreamer1.0-tools gstreamer1.0-plugins-good
```

and the user koid runs as must be able to open both devices: usually by
being in the `video` group for the capture device and the group that owns
the serial port (`dialout` on most systems).

## How commands map to the device

The serial port takes the CH9329 chip's framed commands at 57600 baud,
8N1, as Sipeed's own client sends them: `57 AB`, an address (0), a
command, the length of the data, the data, and a checksum (the sum of
every byte before it). The chip answers every frame, and koid checks the
answer.

| Command | Frame |
|---|---|
| `status` | `0x01` GET_INFO: chip version, whether the target has found the USB keyboard and mouse, and its lock lights; the first time, also `0x08` GET_PARA_CFG and `0x0A` GET_USB_STRING for `chip` |
| `keyboard.*` | `0x02`: an 8-byte keyboard report, sent for every key going down or up |
| `keyboard.media` | `0x03`: report 2, three bytes of media and browser key bits, or report 1, one byte of system key bits (`Power`, `Sleep`, `WakeUp`); each key is sent pressed and then released |
| `mouse.*` | `0x04`: buttons, a position scaled to 0..4095, and a wheel step of at most 127 |
| `mouse.*`, with `mouse = "relative"` | `0x05`: buttons, a move of at most 127 on each axis, and a wheel step |
| `kvm.reset` | `0x0F` RESET, then GET_INFO until the chip answers |
| `snapshot` | `gst-launch-1.0 v4l2src io-mode=mmap ! image/jpeg ! multifilesink`, or the newest frame while anyone watches |
| `video.view` | `gst-launch-1.0 v4l2src io-mode=mmap ! image/jpeg,framerate=R ! multipartmux ! fdsink`, shared by everyone watching |

Every report the chip takes gives the whole state of the keyboard or
mouse, so koid keeps what is held down with `keyboard.down` and
`mouse.down` and sends it with every report. `keyboard.type` lets go
of a held key before typing its character, so that the target sees it
go down, and holds it again after. `status` says
`usb_connected: false` while the target is off or has not found the
NanoKVM-USB's USB device; keyboard and mouse commands are then accepted
but go nowhere.

The chip passes each keyboard report to the target as soon as it gets
it, and a target that is slow to read its keyboard misses keys pressed
and released too quickly: the Dragon Q8B's UEFI lost most of a run of
arrow keys sent back to back, and some at 20 ms apart. So koid leaves
`key_interval` (50 ms) after every report, which makes typing take about
a tenth of a second a character. Raise it if keys still go missing.

Linux does not need the pause: in a GNOME session on the RB3gen2, text
typed with `key_interval = 0` came through whole, at about 13 ms a
character instead of 110 ms. Set it to 0 for a target that will only
be driven once Linux is running.

Not every firmware needs it either: ThinkPad Setup on the T14s took
runs of arrow keys whole with `key_interval = 0`.

## Holding the KVM and release

While a key, modifier or mouse button is held with `keyboard.down` or
`mouse.down`, the target holds its KVM, as the protocol describes.
`release` sends an empty keyboard report and a mouse report with no
button down, whatever koid thinks is held, and forgets what was held;
`kvm.reset` lets go of everything too. If the chip refuses either
report, the target still holds the KVM, and `release` can be tried
again.

## Status

`status` asks the chip GET_INFO every time, a single round trip, and
reports it as `chip_version`, `usb_connected` and the three lock
lights. `video` is null: the MS2130 does not say what the target sends
without capturing a frame (see [Video](#video)). `capture` is the
`width` and `height` koid asks the capture device for.

## The chip's settings

`status` has a `chip` object with how the CH9329 is set up, as Sipeed
left it. It takes four more round trips to read, so koid reads it the
first time it succeeds and then reports the same:

```json
"chip": {"mode": 2, "serial_mode": 128, "address": 0, "baud": 57600, "usb_id": "359f:3102", "manufacturer": "Sipeed", "product": "NanoKVM-USB", "serial_number": "BA1422635QORFPJWT"}
```

`mode` and `serial_mode` are the chip's own numbers. `usb_id` and the
strings are what the chip is set to call its keyboard and mouse. The
strings and the vendor ID are what the target sees, but the RB3gen2
saw the product ID as `3302`, 0x200 more than the setting, presumably
changed by the chip's mode. If the chip cannot be asked, `chip` is
`{"error": "..."}` and the rest of `status` still stands; koid tries
again at the next `status`.

koid cannot change these settings or put the chip back to its factory
settings, on purpose. The chip's factory baud rate is 9600, and Sipeed
set the NanoKVM-USB's to 57600, so going back to factory settings would
leave koid, and Sipeed's own client, unable to talk to it until it was
set again. `kvm.reset` only restarts the chip, which keeps its settings.

On a running target, `kvm.reset` takes about 0.7 seconds, and the
target sees the keyboard and mouse unplugged and plugged in again. It
can take another second or two to find them again, so check `status`
for `usb_connected` before typing.

The chip has a few more media key bits than `keyboard.media` names: an
explorer, screen saver, minimise, record and rewind key. They have no
`KeyboardEvent.code`, so koid does not offer them.

The target sees the media keys and the system keys (`Power`, `Sleep`,
`WakeUp`) as two more input devices beside the keyboard. On the RB3gen2
the system keys' device has no `/dev/input/by-id/` link, only
`/dev/input/eventN`, presumably because its name would clash with
the media keys' one.

`Sleep` suspended the RB3gen2 (to `s2idle`, from GNOME), and nothing
the NanoKVM-USB sends woke it again: not `WakeUp`, other keys, the
mouse, nor `kvm.reset` followed by a key. While it slept, `status` said
`usb_connected: false`. Whether a target can be woken over USB at all
depends on the target, but plan on a power cycle after `Sleep`.

## Relative mouse

The NanoKVM-USB is an absolute mouse by default, which puts the pointer
exactly where asked, but some firmware and older operating systems only
follow a relative mouse. For those, set `mouse = "relative"`.

A relative mouse cannot say where the pointer is, only how far to move
it. So for every `mouse.move` and every click with a position, koid
first moves the pointer up and left by more than the whole screen, which
leaves it in the top-left corner, then moves it to the position in
`mouse_step` steps. Two things follow:

- The position is only right if the target moves its pointer one pixel
  for each unit and its screen is the capture's `width` x `height`; see
  [Video](#video) for a target at another resolution.
  Pointer acceleration breaks this: small steps keep it down, but turn it
  off on the target where possible (on GNOME,
  `gsettings set org.gnome.desktop.peripherals.mouse accel-profile flat`).
  On the RB3gen2, with GNOME's flat profile, moves landed within a pixel
  of the position asked for; with its default adaptive profile, a move
  to (300, 900) ended at the bottom edge, about (600, 1075).
- The pointer passes through the top-left corner on every move, which
  opens or closes the GNOME overview if its hot corner is on. Turn it
  off with
  `gsettings set org.gnome.desktop.interface enable-hot-corners false`.

ThinkPad Setup on the T14s shows a pointer but does not move it for
the absolute mouse at all, so it needs `mouse = "relative"`. It also
scales relative moves as if its 1920x1080 screen were 1280x1024: a move
to (650, 780) ended at about (974, 823), 1.5 times as far across and
1.055 times as far down. Dividing the position by those factors
(1920/1280 and 1080/1024) before moving put the pointer within about 25
pixels of the one aimed at, close enough to click a menu entry.

While a button is held, a move goes from where the last one left the
pointer instead, so that a drag does not drag to the corner. Clicks,
holds and the wheel without a position do not move the pointer.

## Video

koid opens the capture device for a snapshot, or while anyone watches
with `video.view`. Each snapshot starts GStreamer, captures 5 frames as
MJPEG at `width` x `height`, and keeps the last. That takes about 1.2
seconds.

**The first frame after the device is opened is corrupt.** It is the
tail end of a picture, without the start marker (`FF D8`) every JPEG
begins with: it started `14 00`, `51 40` and `80 0a` on three opens in
a row of a NanoKVM-USB whose MS2130 shows up as `USB2_Video`, and every
frame after it was whole. A snapshot never keeps the first frame, and
viewers never get it (see [Watching the video](#watching-the-video)).

**With no signal from the target**, such as while it is off, the MS2130
still sends frames. They show a flat, very dark grey (7 out of 255 in
every channel), all identical. So `snapshot` succeeds and returns that
picture, where the pikvm backend fails with "no video signal". koid
cannot tell this from a target showing a nearly black screen. Look at
`status` instead: `usb_connected: false` usually means the target is off.

`status` reports `video` as null and, as `capture`, the configured
`width` and `height` and the frame rates the capture device offers at
that size, fastest first (`"fps": [50, 30, 25, 20, 10]` for an MS2109 at
1920x1080), or an empty list if it does not say. `targets` lists the
same rates as the target's `fps`, so a client can offer them before
anyone watches. The MS2130 does not tell koid the target's own
resolution; it
scales whatever the target sends to fill the size koid asks for, without
keeping its shape. A 1024x768 or 1280x1024 picture captured at 1920x1080
comes out stretched sideways, with every part of the target's screen in
the snapshot.

The absolute mouse is not affected: it sends positions as a fraction
of the screen, which is a fraction of the snapshot too, so a click lands
on the pixel aimed at in the snapshot whatever the target's resolution.
This was checked on the RB3gen2 at 1024x768 and 1280x1024, captured at
1920x1080 and 1280x720.

The relative mouse moves the target's own pixels, so with a target at
1024x768 and a 1920x1080 capture, a move to (960, 540) ended at about
(1800, 760) in the snapshot. For the relative mouse, set `width` and
`height` to the target's resolution; the snapshot is then also
undistorted. The MS2130 captures 1920x1080, 1280x1024, 1024x768, 1280x720
and 800x600, and with a 1024x768 capture, relative moves landed within
a couple of pixels.

A laptop may only draw its firmware's screens on its own panel. On the
T14s, set Config > Display > Boot Display Device to the external
display in ThinkPad Setup to see them over the NanoKVM-USB.

The NanoKVM-USB tells the target it is a Philips 230C monitor, which
offers 1920x1080, 1280x1024, 1024x768 and 800x600, all at 60 Hz.

## Watching the video

`video.view` sends the target's video over koid's socket as JPEG
frames (see [protocol.md](protocol.md#watching-the-video)). The capture
device serves one reader, so everyone watching shares one GStreamer,
which writes the MS2130's own MJPEG frames as multipart output without
encoding them again, and stops when the last viewer leaves. Meanwhile
`snapshot` answers from the newest frame instead of opening the
device. koid drops any frame that does not start like a JPEG, which is
how the MS2130's corrupt first frame (see [Video](#video)) looks;
without that, the first viewer was handed it as the first picture.

**The viewers' frame rate.** koid asks the capture device for its frame
rates at the capture size, and runs GStreamer at the slowest that is at
least the fastest any viewer asked for with `fps`, or at its fastest for
a viewer who did not ask. A viewer who wants more than the capture gives
restarts it at the higher rate for everyone, which takes about a second;
the rate stays up when that viewer leaves, rather than restarting it again.
Each viewer still gets no more than the `fps` it asked for. Capturing
fewer frames costs less all the way down: GStreamer took 2.1% of a
NanoPi M4 core at 50 frames a second, 1.3% at 30 and 0.4% at 10 (with
`io-mode=mmap`, below).

**GStreamer reads the device with `io-mode=mmap`.** Left to choose,
v4l2src 1.26 exports each buffer as a DMABUF, and the kernel then maps
the buffer into GStreamer page by page, and unmaps it again, for every
frame. On a NanoPi M4 (RK3399) running Debian's GStreamer 1.26.2,
GStreamer alone took 17.6% of a core at the MS2130's 50 frames a second
that way, nearly all of it in the kernel's page table code, and 2.1% with
`io-mode=mmap`: at 30 frames a second, 10.6% against 1.3%. The device
refuses `io-mode=rw`.

Viewers do not wait for the KVM's other commands: the picture starts
while koid is, say, typing a long line.

With nothing on its HDMI input, the MS2130 sends black 1920x1080 frames
at about 50 a second. Two viewers on the socket shared one GStreamer at
that rate, and a snapshot taken meanwhile answered from their frames.

## Not yet tested

- Why ThinkPad Setup on the T14s ignores the absolute mouse, and
  whether other firmware with a pointer does the same.
