# USB storage from another backend

A target's `backend` supplies everything it can. A `storage` table inside
the target has another backend supply its USB storage: because its own has
none, or in place of its own, if that proves unreliable, say, or to try
another.

```toml
# Any backend can be here; this one has no USB storage of its own.
[targets.board-a]
backend = "nanokvm-usb"
serial = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_XXXX-if00"
video = "/dev/v4l/by-id/usb-MACROSILICON_USB3_Video_XXXX-video-index0"

# The storage commands go to this backend.
[targets.board-a.storage]
backend = "usb-gadget"
```

The table takes the backend's settings, as a target's would. Only the
`storage.*` commands go to it. To clients it is still one target.

- Storage is replaced whole: if the table's backend has no CD drive, the
  target has none, even if its own backend does. koid leaves the backend's
  own storage alone then, so eject what is in it before adding the table.
- `release` covers both backends. If one fails, the other is still
  released, and the command then fails.
- `status` has the target's own backend's status, and the other's under
  `storage`. One that cannot be reached says `"online": false` with an
  `error`, rather than failing the command.
- `targets` has the storage backend and its settings under `storage`.

koid refuses a target with a `storage` table if either of its devices is
also used by another target, such as a port of a switch: the two could not
take turns together.
