"""Authentication building blocks that need no database."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from swairm_server import operators, passwords
from swairm_server.app import create_app
from swairm_server.auth import (
    AuthSettings,
    Registration,
    client_key,
    csrf_token,
    normalize_email,
    token_hash,
)
from swairm_server.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    HashingBusy,
    hash_password,
    needs_rehash,
    verify_password,
)
from swairm_server.ratelimit import SlidingWindowLimiter

GOOD = "correct horse battery staple"


def test_passwords_are_hashed_with_argon2id() -> None:
    hashed = hash_password(GOOD)

    assert hashed.startswith("$argon2id$")
    assert GOOD not in hashed
    assert verify_password(hashed, GOOD)
    assert not verify_password(hashed, GOOD + "!")
    assert not needs_rehash(hashed)


@pytest.mark.parametrize("length", [MIN_PASSWORD_LENGTH - 1, MAX_PASSWORD_LENGTH + 1])
def test_password_length_rules(length: int) -> None:
    with pytest.raises(ValueError, match="characters long"):
        hash_password("x" * length)


def test_unknown_account_and_bad_hash_never_verify() -> None:
    assert not verify_password(None, GOOD)
    assert not verify_password("not-a-hash", GOOD)
    assert not verify_password(hash_password(GOOD), "x" * (MAX_PASSWORD_LENGTH + 1))


def test_session_token_helpers() -> None:
    assert token_hash("abc") != "abc"
    assert len(token_hash("abc")) == 64
    assert csrf_token("a") != csrf_token("b")
    assert csrf_token("a") != token_hash("a")
    assert normalize_email("  Ada@Example.ORG ") == "ada@example.org"


def test_limiter_counts_per_key_in_a_sliding_window() -> None:
    now = [0.0]
    limiter = SlidingWindowLimiter(limit=2, window_seconds=10, clock=lambda: now[0])

    assert limiter.hit("a")
    assert limiter.hit("a")
    assert not limiter.hit("a")
    assert limiter.blocked("a")
    assert limiter.hit("b")
    now[0] = 10.5
    assert not limiter.blocked("a")
    assert limiter.hit("a")
    limiter.reset("b")
    assert not limiter.blocked("b")


def test_limiter_memory_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("swairm_server.ratelimit.MAX_KEYS", 3)
    limiter = SlidingWindowLimiter(limit=1, window_seconds=60)

    for key in "abcde":
        limiter.hit(key)

    assert len(limiter._events) <= 3
    assert not limiter.blocked("a")


def test_registration_is_closed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWAIRM_REGISTRATION", raising=False)
    assert AuthSettings.from_env().registration == "closed"
    monkeypatch.setenv("SWAIRM_REGISTRATION", "open")
    assert AuthSettings.from_env().registration == "open"
    monkeypatch.setenv("SWAIRM_REGISTRATION", "invite")
    with pytest.raises(RuntimeError, match="SWAIRM_REGISTRATION"):
        AuthSettings.from_env()


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_cross_site_state_changes_are_refused(site: str) -> None:
    client = TestClient(create_app(settings=AuthSettings()))

    response = client.post("/api/auth/login", headers={"Sec-Fetch-Site": site}, json={})

    assert response.status_code == 403


def test_every_route_is_rate_limited() -> None:
    client = TestClient(create_app(settings=AuthSettings(requests_per_minute=3)))

    codes = [client.get("/health").status_code for _ in range(4)]

    assert codes == [200, 200, 200, 429]


def test_closed_registration_route_does_not_exist() -> None:
    client = TestClient(create_app(settings=AuthSettings()))

    response = client.post(
        "/api/auth/register", json={"email": "a@b.c", "password": GOOD, "display_name": "A"}
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:bbbb::9", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("testclient", "testclient"),
    ],
)
def test_ipv6_clients_are_limited_per_64_block(host: str, key: str) -> None:
    assert client_key(host) == key


def test_limiter_is_safe_under_concurrent_hits() -> None:
    limiter = SlidingWindowLimiter(limit=50, window_seconds=60)

    with ThreadPoolExecutor(max_workers=16) as pool:
        allowed = sum(pool.map(lambda _: limiter.hit("account"), range(500)))

    assert allowed == 50


def test_hashing_is_refused_when_every_slot_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("swairm_server.passwords._SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr("swairm_server.passwords.HASH_WAIT_SECONDS", 0.01)
    passwords._SLOTS.acquire()

    with pytest.raises(HashingBusy):
        hash_password(GOOD)
    with pytest.raises(HashingBusy):
        verify_password(None, GOOD)


def test_an_untrusted_proxy_is_reported_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("swairm_server.auth._warned_untrusted_proxy", False)
    client = TestClient(create_app(settings=AuthSettings()))

    for _ in range(2):
        client.get("/health", headers={"X-Forwarded-For": "198.51.100.4"})

    assert len([r for r in caplog.records if "FORWARDED_ALLOW_IPS" in r.getMessage()]) == 1


def test_api_answers_are_never_cached() -> None:
    client = TestClient(create_app(settings=AuthSettings()))

    assert client.get("/api/unknown").headers["Cache-Control"] == "no-store"


def test_the_command_line_refuses_a_name_on_several_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SWAIRM_DATABASE_URL", "postgresql+psycopg://unused")
    for email, name in (("a@example.org", "Ada\nBob"), ("a\x1b[2J@example.org", "Ada")):
        assert operators.main(["create", "--email", email, "--name", name]) == 2
        assert "Invalid" in capsys.readouterr().err


def test_the_terminal_gets_no_escape_sequence() -> None:
    assert operators._printable("a\x1b[2J\n@example.org") == "a\ufffd[2J\ufffd@example.org"
    with pytest.raises(ValidationError):
        Registration(email="a\n@example.org", password="x", display_name="Ada")  # noqa: S106
