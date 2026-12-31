# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""A backend that records its calls, for testing everything above backends."""

from __future__ import annotations

import atexit
import datetime
import io
import ipaddress
import pathlib
import shutil
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from PIL import Image

from koidaemon import commands
from koidaemon.backends.base import Backend, Snapshot
from koidaemon.uploads import LocalImage

def make_picture(width: int, height: int, picture_format: str = "PNG") -> bytes:
    """A picture with something on it: a gradient with a block of white."""
    picture = Image.new("RGB", (width, height))
    for x in range(width):
        for y in range(height):
            picture.putpixel((x, y), (x * 255 // width, y * 255 // height, 64))
    picture.paste((255, 255, 255), (width // 4, height // 4, width // 2, height // 2))
    output = io.BytesIO()
    picture.save(output, picture_format)
    return output.getvalue()


FAKE_PNG = make_picture(64, 48)


class RecordingBackend(Backend):
    name = "fake"
    mouse_buttons = commands.MOUSE_BUTTONS

    def __init__(self, target: str = "board", capabilities=commands.ALL_CAPABILITIES,
                 resource: str | None = None) -> None:
        super().__init__(target, None)
        self.capabilities = frozenset(capabilities)
        self._resource = resource or "fake:%s" % target
        self.calls: list[tuple] = []
        # Set to an exception to make every call raise it.
        self.error: Exception | None = None
        # For pushed images: whether the KVM already has them, and how
        # much to read at a time.
        self.has_image = False
        self.read_size = 4096
        # What storage_list answers.
        self.stored: list[dict] = []

    @property
    def resource(self) -> str:
        return self._resource

    def _record(self, *call) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(call)

    def status(self) -> dict:
        self._record("status")
        return {"online": True, "video": {"width": 640, "height": 480}}

    def snapshot(self) -> Snapshot:
        self._record("snapshot")
        return Snapshot("png", FAKE_PNG, 64, 48)

    def type_text(self, text):
        self._record("type_text", text)

    def press(self, combinations):
        self._record("press", combinations)

    def key_down(self, usage):
        self._record("key_down", usage)

    def key_up(self, usage):
        self._record("key_up", usage)

    def media_press(self, names):
        self._record("media_press", names)

    def kvm_reset(self):
        self._record("kvm_reset")

    def mouse_move(self, x, y):
        self._record("mouse_move", x, y)

    def mouse_click(self, button, count, x, y):
        self._record("mouse_click", button, count, x, y)

    def mouse_down(self, button):
        self._record("mouse_down", button)

    def mouse_up(self, button):
        self._record("mouse_up", button)

    def mouse_scroll(self, notches):
        self._record("mouse_scroll", notches)

    def storage_insert(self, image, mode, writable):
        """Records a local image by its path; reads a pushed one, unless
        has_image says the KVM already has it, and records its contents."""
        if isinstance(image, LocalImage):
            seen = image.path
        elif self.has_image:
            seen = ("pushed", image.name, None)
        else:
            reader = image.open()
            contents = b""
            while True:
                chunk = reader.read(self.read_size)
                if not chunk:
                    break
                contents += chunk
            seen = ("pushed", image.name, contents)
        self._record("storage_insert", seen, mode, writable)
        return {"inserted": True, "image": image.name, "mode": mode, "writable": writable}

    def storage_insert_stored(self, name, mode, writable):
        self._record("storage_insert_stored", name, mode, writable)
        return {"inserted": True, "image": name, "mode": mode, "writable": writable}

    def storage_eject(self):
        self._record("storage_eject")

    def storage_list(self):
        self._record("storage_list")
        return self.stored

    def storage_delete(self, image):
        if isinstance(image, LocalImage):
            seen = image.path
        else:
            seen = ("described", image.name, image.size, image.digest())
        self._record("storage_delete", seen)
        return {"deleted": True}

    def storage_delete_stored(self, name):
        self._record("storage_delete_stored", name)
        return {"deleted": True}

    def storage_status(self):
        self._record("storage_status")
        return {"inserted": False, "image": None, "mode": "stick", "writable": False}


def make_certificate(directory: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """A self-signed certificate for 127.0.0.1, and its key, as PEM files."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "koid-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    certificate = (x509.CertificateBuilder()
                   .subject_name(name)
                   .issuer_name(name)
                   .public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now)
                   .not_valid_after(now + datetime.timedelta(days=1))
                   .add_extension(x509.SubjectAlternativeName([address]), critical=False)
                   .sign(key, hashes.SHA256()))

    cert_file = directory / "test.pem"
    key_file = directory / "test.key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_file, key_file


def short_socket_path() -> pathlib.Path:
    """A socket path short enough for AF_UNIX (about 107 bytes at most).

    Its directory is removed when the tests finish.
    """
    directory = tempfile.mkdtemp(prefix="koid-", dir="/tmp")
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    return pathlib.Path(directory) / "koid.sock"
