# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

"""koid's configuration file.

A TOML file with an optional [daemon] table and one [targets.NAME] table
per machine:

    [daemon]
    socket = "/run/koidaemon/koid.sock"     # default
    socket_mode = "0660"                    # default
    socket_group = "koid"                   # optional
    queue_timeout = 600                     # default; seconds a command waits for its KVM
    hold_timeout = 7200                     # default; seconds before a hold others wait on ends

    [http]                                  # optional; see httpapi.py
    enabled = false                         # default

    [targets.raritan-legacy-a]
    backend = "raritan-legacy"
    ...

Each target's other settings belong to its backend; see the backend modules.
A storage or video table in a target has another backend supply its USB
storage or its picture; see koidaemon.backends.parts:

    [targets.board-a.storage]
    backend = "usb-gadget"

Relative paths are relative to the configuration file.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from dataclasses import dataclass, field

from koidaemon.backends import backend_class
from koidaemon.backends.base import Backend, Settings
from koidaemon.backends.parts import PARTS, PartsBackend, check_video
from koidaemon.backends.usb_gadget import USBGadgetBackend
from koidaemon.commands import ALL_CAPABILITIES
from koidaemon.daemon import DEFAULT_HOLD_TIMEOUT, DEFAULT_QUEUE_TIMEOUT
from koidaemon.errors import ConfigError

DEFAULT_CONFIG = pathlib.Path("/etc/koidaemon/koid.toml")
DEFAULT_SOCKET = pathlib.Path("/run/koidaemon/koid.sock")
DEFAULT_SOCKET_MODE = 0o660
DEFAULT_HTTP_LISTEN = "127.0.0.1:8470"

TARGET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass
class HTTPConfig:
    enabled: bool = False
    listen: str = DEFAULT_HTTP_LISTEN
    token: str = ""
    cert_file: pathlib.Path | None = None
    key_file: pathlib.Path | None = None


@dataclass
class Config:
    socket: pathlib.Path = DEFAULT_SOCKET
    socket_mode: int = DEFAULT_SOCKET_MODE
    socket_group: str | None = None
    queue_timeout: float = DEFAULT_QUEUE_TIMEOUT
    hold_timeout: float = DEFAULT_HOLD_TIMEOUT
    http: HTTPConfig = field(default_factory=HTTPConfig)
    targets: dict[str, Backend] = field(default_factory=dict)


def _socket_mode(value) -> int:
    """socket_mode as a string of octal digits, e.g. "0660"."""
    if not isinstance(value, str) or not re.fullmatch(r"0?[0-7]{3}", value):
        raise ConfigError('socket_mode must be octal digits in quotes, such as "0660"')
    return int(value, 8)


def _seconds(key: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError("[daemon]: %s must be a number of seconds more than 0" % key)
    return float(value)


def _daemon_settings(config: Config, table: dict, config_dir: pathlib.Path) -> None:
    table = dict(table)
    if "socket" in table:
        config.socket = config_dir / table.pop("socket")
    if "socket_mode" in table:
        config.socket_mode = _socket_mode(table.pop("socket_mode"))
    if "socket_group" in table:
        config.socket_group = str(table.pop("socket_group"))
    for key in ("queue_timeout", "hold_timeout"):
        if key in table:
            setattr(config, key, _seconds(key, table.pop(key)))
    if table:
        raise ConfigError("[daemon]: unknown settings %s" % ", ".join(sorted(table)))


def _http_settings(config: Config, table: dict, config_dir: pathlib.Path) -> None:
    # The [http] table is read like a target's settings, for the same type
    # checks and relative paths.
    settings = Settings("http", table, config_dir, where="[http]")
    http = config.http
    http.enabled = settings.get_bool("enabled", False)
    http.listen = settings.get_str("listen", DEFAULT_HTTP_LISTEN)
    token_file = settings.get_path("token_file", None)
    http.cert_file = settings.get_path("cert_file", None)
    http.key_file = settings.get_path("key_file", None)
    settings.finish()

    if not http.enabled:
        return
    if token_file is None:
        raise ConfigError("[http]: an enabled HTTP API needs a token_file")
    try:
        http.token = token_file.read_text().strip()
    except OSError as error:
        raise ConfigError("[http]: cannot read %s: %s" % (token_file, error.strerror)) from error
    if not http.token:
        raise ConfigError("[http]: %s is empty" % token_file)
    if (http.cert_file is None) != (http.key_file is None):
        raise ConfigError("[http]: give both cert_file and key_file, or neither")


def _target(name: str, table: dict, config_dir: pathlib.Path) -> Backend:
    if not TARGET_NAME.match(name):
        raise ConfigError("target name %r: use letters, digits, '.', '_' and '-'" % name)
    if not isinstance(table, dict):
        raise ConfigError("targets.%s must be a table" % name)

    values = dict(table)
    tables = {part: values.pop(part) for part in PARTS if isinstance(values.get(part), dict)}
    if not tables:
        return _backend(Settings(name, values, config_dir))

    # Tell each what the target uses it for.
    unused = frozenset().union(*(PARTS[part] for part in tables))
    main = Settings(name, values, config_dir, wanted=frozenset(ALL_CAPABILITIES) - unused)
    settings = {part: Settings(name, table, config_dir, where="target %r: %s" % (name, part),
                               wanted=PARTS[part])
                for part, table in tables.items()}
    main_class = _backend_class(main)
    classes = {part: _backend_class(settings[part]) for part in tables}
    if "video" in tables:
        check_video(name, main_class, classes["video"])

    parts = {part: classes[part](name, settings[part]) for part in tables}
    if "video" in parts:
        main.picture_size = parts["video"].picture_size
    return PartsBackend(name, main_class(name, main), parts)


def _backend(settings: Settings) -> Backend:
    return _backend_class(settings)(settings.target, settings)


def _backend_class(settings: Settings) -> type[Backend]:
    name = settings.get_str("backend", None)
    if name is None:
        raise ConfigError("%s needs a backend" % settings.where)
    return backend_class(name)


def _check_gadgets(targets: dict[str, Backend]) -> None:
    """Refuse USB gadgets that would get in each other's way, which their
    resources alone do not show."""
    users: dict[str, USBGadgetBackend] = {}
    for name, target in targets.items():
        for backend in target.backends:
            if not isinstance(backend, USBGadgetBackend):
                continue
            if name in users:
                # A gadget is named after its target.
                raise ConfigError("target %r uses %s twice: a target has one USB gadget"
                                  % (name, backend.name))
            users[name] = backend
    for name, backend in users.items():
        if len(users) > 1 and backend.udc is None:
            # It might be given the controller another one names.
            raise ConfigError("target %r: %s needs udc, as targets %s all use USB gadgets"
                              % (name, backend.name, ", ".join(map(repr, users))))


def _check_sharing(targets: dict[str, Backend]) -> None:
    """Refuse targets that share a device they cannot take turns on."""
    users: dict[str, str] = {}
    for name, target in targets.items():
        for resource in (backend.resource for backend in target.backends):
            other = users.setdefault(resource, name)
            if other == name:
                continue
            for sharer in (target, targets[other]):
                if sharer.one_target:
                    raise ConfigError("targets %r and %r both use %s, but %s serves one "
                                      "target only" % (other, name, resource, sharer.name))


def load(path: pathlib.Path) -> Config:
    """Read the configuration and create a backend for every target."""
    try:
        with open(path, "rb") as config_file:
            document = tomllib.load(config_file)
    except OSError as error:
        raise ConfigError("cannot read %s: %s" % (path, error.strerror)) from error
    except tomllib.TOMLDecodeError as error:
        raise ConfigError("%s: %s" % (path, error)) from error

    config = Config()
    config_dir = path.resolve().parent
    document = dict(document)
    _daemon_settings(config, document.pop("daemon", {}), config_dir)
    _http_settings(config, document.pop("http", {}), config_dir)

    targets = document.pop("targets", {})
    if document:
        raise ConfigError("unknown sections %s" % ", ".join(sorted(document)))
    if not targets:
        raise ConfigError("%s defines no targets" % path)

    for name, table in targets.items():
        config.targets[name] = _target(name, table, config_dir)
    _check_gadgets(config.targets)
    _check_sharing(config.targets)
    return config
