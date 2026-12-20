"""The daemon connects over TLS only, with a token only its operator can read."""

import os
from pathlib import Path

import pytest

from swairm_daemon.config import ConfigError, connect_url, read_token

TOKEN = "swd_" + "a" * 43


@pytest.mark.parametrize(
    ("server", "url"),
    [
        ("wss://swairm.example.org", "wss://swairm.example.org/api/daemon/connect"),
        ("wss://swairm.example.org:8443/", "wss://swairm.example.org:8443/api/daemon/connect"),
    ],
)
def test_wss_addresses_are_accepted(server: str, url: str) -> None:
    assert connect_url(server) == url


@pytest.mark.parametrize(
    "server",
    [
        "ws://swairm.example.org",
        "https://swairm.example.org",
        "swairm.example.org",
        "wss://",
        "wss://user:secret@swairm.example.org",
        "wss://swairm.example.org/other",
        "wss://swairm.example.org/?next=x",
        "wss://swairm.example.org:99999",
    ],
)
def test_other_addresses_are_refused(server: str) -> None:
    with pytest.raises(ConfigError):
        connect_url(server)


def _token_file(tmp_path: Path, content: str = TOKEN, mode: int = 0o600) -> Path:
    path = tmp_path / "daemon-token"
    path.write_text(content + "\n")
    path.chmod(mode)
    return path


def test_a_private_token_file_is_read(tmp_path: Path) -> None:
    assert read_token(_token_file(tmp_path)) == TOKEN


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660])
def test_a_token_file_others_can_read_is_refused(tmp_path: Path, mode: int) -> None:
    with pytest.raises(ConfigError, match="chmod 600"):
        read_token(_token_file(tmp_path, mode=mode))


@pytest.mark.parametrize("content", ["", "not-a-token", "swd_" + "a" * 200])
def test_a_file_without_a_token_is_refused(tmp_path: Path, content: str) -> None:
    with pytest.raises(ConfigError):
        read_token(_token_file(tmp_path, content))


def test_a_symlinked_token_file_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "link"
    os.symlink(_token_file(tmp_path), link)
    with pytest.raises(ConfigError):
        read_token(link)


def test_a_missing_token_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot open"):
        read_token(tmp_path / "missing")
