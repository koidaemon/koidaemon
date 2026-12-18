# Writing a backend

A backend drives one target: one machine behind a KVM. koid creates one
per configured target and calls its methods with arguments already
checked, so a backend never sees malformed input.
`src/koidaemon/backends/base.py` defines the interface.
`dummy.py`, which pretends to be a KVM, is the smallest complete backend;
`pikvm.py` is a real one to follow.

## The class

Subclass `Backend`, set `name` and `capabilities`, and add it to
`BACKENDS` in `src/koidaemon/backends/__init__.py`. Backends are only
imported when a target uses them, so a backend with heavy dependencies
costs other users nothing; make those an optional extra in
`pyproject.toml`.

### Settings

`__init__` gets the target's table from the configuration as `Settings`.
Take each value with `get_str`, `get_int`, `get_float`, `get_bool` or
`get_path` (relative to the configuration file), then call `finish()`,
which reports anything nobody asked for as a mistake.

Passwords and tokens are only read from files: `get_password()` reads
`password_file`, and `get_password("token_file", None)` an optional one.

### Capabilities

List the capabilities the backend has, not `commands.ALL_CAPABILITIES`,
so that a capability added later is not claimed before the backend has
it. Each capability needs its methods implemented
(`CAPABILITY_METHODS` in `tests/test_backend_base.py` checks this):

| Capability | Methods |
|---|---|
| `snapshot` | `snapshot` |
| `keyboard` | `type_text`, `press`, `key_down`, `key_up` |
| `keyboard.media` | `media_press` |
| `mouse` | `mouse_move`, `mouse_click`, `mouse_down`, `mouse_up`, `mouse_scroll` |
| `storage.stick`, `storage.cdrom` | `storage_insert`, `storage_eject`, `storage_status` |
| `kvm.reset` | `kvm_reset` |
| `video.view` | `view_open` |

`storage_delete` is optional: without it, `storage.delete` is refused as
unsupported.

A command a backend cannot do in a particular case raises `Unsupported`;
a KVM that fails raises `BackendError`.

A mouse has `left`, `right` and `middle`; a backend whose KVM can also
press `back` and `forward` lists them in `mouse_buttons`, and koid
refuses the others before the backend sees them.

### Sharing a KVM

Calls are serialised per `resource`: give targets that share a KVM
device, such as the ports of a switch, the same one.

- `select()` makes the KVM serve this target, before every call but
  `status`; a switch changes port here.
- `holding` is true while the target keeps something on the KVM between
  calls: keys or buttons held down, or an image it inserted. Other
  targets then wait.
- `release()` lets go of all of that. A client such as a LAVA job sends
  `release` when it is finished, and koid only calls it while `holding`
  is true, so a backend without `holding` leaves held keys and inserted
  images behind.

### status

`status` is polled, so keep it cheap: no new sessions or logins, nothing
that disturbs someone using the KVM's own interface, and no switching
port. Return `{"online": ..., "video": ...}`, with `video` null when the
KVM cannot tell without looking, not a configured or remembered size.

## Shared helpers

- `koidaemon.tls.client_context(ca_file, verify)`: checking a KVM's
  certificate, as the `ca_file` and `verify_tls` settings describe.
- `koidaemon.uploads.image_name()` and `MIN_CD_SIZE`: naming images
  stored on a KVM by their contents, so they are not uploaded twice. An
  image the target can write to is no longer what its name says, so do
  not reuse one that was presented writable.
- `koidaemon.images.jpeg_size()`: a JPEG's size without decoding it.
- `koidaemon.mjpeg.FrameSource`: the video's frames, shared by everyone
  watching, for `view_open()`. `MJPEGSource` is one fed by a process,
  such as GStreamer with `multipartmux`. `view_open()` is called
  alongside the target's other calls, not in turn with them, so that a
  viewer never waits for a long command; the backend keeps the video
  from clashing with `snapshot` itself. Watching neither selects the
  target nor holds the KVM, so only a KVM that serves one target can
  have `video.view`.
- `koidaemon.websocket.WebSocket`: a small client with `send_text`,
  `send_binary`, messages to `on_message`, or kept for `receive()` with
  `keep_messages`.

## Tests and documentation

Test against a fake of the device that runs in the test process, as
`tests/fake_kvmd.py` does for pikvm, so that the suite needs no
hardware. CI runs it on every pull request.

Add `docs/<backend>.md` with its settings, what it can do, and what has
been tested on real hardware, and a row in the README's table.

## Pull requests

- Put your own name in the copyright line of new files.
- Use one author identity for all your commits.
- Squash notes about testing into the commits they describe.
