# dummy

A pretend KVM with nothing behind it, for trying koid and testing its
clients without hardware. It keeps everything in memory: what was typed,
where the pointer is, which keys and buttons are held and what image is
inserted. It logs every call, and its snapshots show all of that.

| | |
|---|---|
| Keyboard | yes |
| Mouse | yes, absolute pixels |
| Snapshot | yes, PNG, drawn by koid |
| USB storage | yes, as a stick or a CD drive; the image is never read |

## Configuration

```toml
[targets.dummy-a]
backend = "dummy"
width = 1024                         # optional; the screen's size
height = 768                         # optional
device = "desk"                      # optional; see below
```

Targets naming the same `device` share it, as the ports of a switch do:
while one holds keys or buttons down, or has an image inserted, the
others' commands wait. Without `device`, each target has its own.

## Behaviour

- `status` always says online, with the configured size as the video.
- `storage.insert` with a path checks that the file exists. With a
  pushed image, it behaves as a KVM that already has the image, so the
  contents are never sent.
- It remembers the name and size of each image inserted, as a KVM keeps
  a copy, until `storage.delete` or until koid stops, and `storage.list`
  gives them. The name is the file's own: a real KVM's has part of the
  image's SHA-256 in front. None is ever partial.
- Snapshots show the last 20 lines typed, the held keys and buttons, the
  inserted image, the time, and a red cross at the pointer.
