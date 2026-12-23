"""The daemon's connection settings: the server address and the token file.

The daemon connects to the server over TLS only (``wss://``), and reads its token
from a file that only its operator's account can read (docs/internals/daemon-protocol.md).
"""

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

TOKEN_PREFIX = "swd_"  # noqa: S105 (a public prefix, not a secret)
MAX_TOKEN_LENGTH = 128
CONNECT_PATH = "/api/daemon/connect"


class ConfigError(ValueError):
    """A setting the daemon refuses to run with."""


def connect_url(server: str) -> str:
    """The WebSocket address of a server given as ``wss://host[:port]``."""
    parts = urlsplit(server.strip())
    if parts.scheme != "wss":
        raise ConfigError("The server address must start with wss://: TLS is required.")
    if not parts.hostname:
        raise ConfigError("The server address has no host.")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("The server address must not contain credentials.")
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ConfigError("Give the server address only, as wss://host[:port].")
    try:
        parts.port  # noqa: B018 (raises on an invalid port)
    except ValueError:
        raise ConfigError("The server address has an invalid port.") from None
    return f"wss://{parts.netloc}{CONNECT_PATH}"


def read_private_file(path: Path, what: str, max_chars: int) -> str:
    """A regular file of the current user that no other user can access, not a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise ConfigError(f"Cannot open the {what} {path}: {error.strerror}.") from None
    with os.fdopen(fd, "r", encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"The {what} {path} is not a regular file.")
        if info.st_uid != os.getuid():
            raise ConfigError(f"The {what} {path} must belong to the user running the daemon.")
        if info.st_mode & 0o077:
            raise ConfigError(f"Other users can access the {what} {path}: chmod 600 it.")
        try:
            content = file.read(max_chars + 1)
        except UnicodeDecodeError:
            raise ConfigError(f"The {what} {path} is not UTF-8 text.") from None
    if len(content) > max_chars:
        raise ConfigError(f"The {what} {path} is too large.")
    return content


def read_token(path: Path) -> str:
    """The daemon token, from a private file (see ``read_private_file``)."""
    token = read_private_file(path, "token file", MAX_TOKEN_LENGTH + 2).strip()
    if not token.startswith(TOKEN_PREFIX) or len(token) > MAX_TOKEN_LENGTH:
        raise ConfigError(f"The token file {path} does not hold a daemon token.")
    return token


@dataclass(frozen=True)
class Settings:
    url: str
    token: str = field(repr=False)
