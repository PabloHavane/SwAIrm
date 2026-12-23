"""The GitHub connector against a fake GitHub: no network (docs/hosting/forge.md)."""

import base64
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from swairm_server.forge import ForgeError
from swairm_server.github import PERMISSIONS, GitHub

REPO = "ada/project"
COMMIT = "a" * 40
BRANCH = f"swairm/task-{uuid.UUID(int=1)}"
TOKEN = "ghs_" + "x" * 40
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
).decode()


def _pull(**changes: Any) -> dict[str, Any]:
    side = {"sha": COMMIT, "repo": {"full_name": "Ada/Project"}}
    return {
        "number": 7,
        "state": "open",
        "merged": False,
        "mergeable": True,
        "head": {**side, "ref": BRANCH},
        "base": {**side, "ref": "develop"},
        **changes,
    }


class FakeGitHub:
    """Answers by method and path; keeps the requests."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.now = 1_000_000.0
        self.answers: dict[str, tuple[int, Any] | Callable[[httpx2.Request], Any]] = {
            f"GET /repos/{REPO}/installation": (200, {"id": 42}),
            "POST /app/installations/42/access_tokens": (201, {"token": TOKEN}),
        }
        self.github = GitHub("client-1", PEM, httpx2.MockTransport(self._answer), lambda: self.now)

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers[f"{request.method} {request.url.path}"]
        status, body = answer(request) if callable(answer) else answer
        return httpx2.Response(status, json=body)

    def on(self, call: str, status: int, body: Any) -> None:
        method, path = call.split(" ")
        self.answers[f"{method} /repos/{REPO}{path}"] = (status, body)

    def sent(self, call: str) -> list[Any]:
        method, path = call.split(" ")
        return [
            json.loads(r.content or b"null")
            for r in self.requests
            if r.method == method and r.url.path.endswith(path)
        ]


@pytest.fixture
def fake() -> FakeGitHub:
    return FakeGitHub()


def test_tokens_are_short_lived_and_limited_to_one_repository(fake: FakeGitHub) -> None:
    remote = fake.github.remote(REPO)
    fake.github.remote(REPO)
    app = fake.requests[0].headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(
        app,
        KEY.public_key(),
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims == {"iss": "client-1", "iat": 999_940, "exp": 1_000_540}
    # One exchange, for this repository and these permissions only.
    assert fake.sent("POST /access_tokens") == [
        {"repositories": ["project"], "permissions": PERMISSIONS}
    ]
    assert "workflows" not in PERMISSIONS
    assert remote.url == "https://github.com/ada/project.git"
    ((key, value),) = remote.config.items()
    assert key == "http.https://github.com/.extraHeader"
    assert base64.b64decode(value.split()[-1]).decode() == f"x-access-token:{TOKEN}"
    fake.now += 46 * 60
    fake.github.remote(REPO)
    assert len(fake.sent("POST /access_tokens")) == 2


def test_no_secret_shows_in_a_representation_or_an_error(fake: FakeGitHub) -> None:
    fake.on("GET /pulls/7", 500, {"message": TOKEN})
    with pytest.raises(ForgeError) as failure:
        fake.github.merge_pull(REPO, 7, COMMIT, "merge")
    for text in (repr(fake.github), str(failure.value), repr(fake.github.remote(REPO))):
        assert TOKEN not in text and "PRIVATE" not in text


@pytest.mark.parametrize("name", ["ada", "ada/../x", "ada/a/b", "", "ada/p?x=1"])
def test_odd_repository_names_go_nowhere(fake: FakeGitHub, name: str) -> None:
    with pytest.raises(ForgeError):
        fake.github.remote(name)
    assert fake.requests == []


def test_a_pull_request_targets_the_integration_branch(fake: FakeGitHub) -> None:
    fake.on("GET /pulls", 200, [_pull(base={**_pull()["base"], "ref": "main"})])
    fake.on("POST /pulls", 201, _pull(number=8))
    assert fake.github.open_pull(REPO, BRANCH, "Title", "Body") == 8
    assert fake.sent("POST /pulls") == [
        {"head": BRANCH, "base": "develop", "title": "Title", "body": "Body"}
    ]
    # Asked again after a lost answer: the same one.
    fake.on("GET /pulls", 200, [_pull(number=8)])
    assert fake.github.open_pull(REPO, BRANCH, "Title", "Body") == 8
    assert len(fake.sent("POST /pulls")) == 1
    with pytest.raises(ForgeError):
        fake.github.open_pull(REPO, "main", "Title", "Body")


@pytest.mark.parametrize(
    ("runs", "status", "expected"),
    [
        ([], ("pending", 0), "none"),
        ([("completed", "success"), ("completed", "skipped")], ("pending", 0), "passed"),
        ([("completed", "success"), ("in_progress", None)], ("pending", 0), "pending"),
        ([("completed", "failure"), ("queued", None)], ("pending", 0), "failed"),
        ([("completed", "timed_out")], ("success", 1), "failed"),
        ([("completed", "stale")], ("success", 1), "failed"),
        ([], ("success", 2), "passed"),
        ([("completed", "success")], ("failure", 1), "failed"),
        ([("completed", "success")], ("error", 1), "failed"),
        ([("completed", "success")], ("pending", 1), "pending"),
    ],
)
def test_checks(
    fake: FakeGitHub, runs: list[tuple[str, str | None]], status: tuple[str, int], expected: str
) -> None:
    listed = [{"status": s, "conclusion": c} for s, c in runs]
    page = {"total_count": len(runs), "check_runs": listed}
    fake.on(f"GET /commits/{COMMIT}/check-runs", 200, page)
    fake.on(f"GET /commits/{COMMIT}/status", 200, {"state": status[0], "total_count": status[1]})
    assert fake.github.checks(REPO, COMMIT) == expected


def test_checks_that_cannot_all_be_read_are_pending(fake: FakeGitHub) -> None:
    run = {"status": "completed", "conclusion": "success"}
    page = {"total_count": 5000, "check_runs": [run] * 100}
    fake.on(f"GET /commits/{COMMIT}/check-runs", 200, page)
    fake.on(f"GET /commits/{COMMIT}/status", 200, {"state": "success", "total_count": 1})
    assert fake.github.checks(REPO, COMMIT) == "pending"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"mergeable": False}, "conflict"),
        ({"state": "closed"}, "moved"),
        ({"merged": True, "state": "closed"}, "merged"),
        ({"head": {**_pull()["head"], "sha": "b" * 40}}, "moved"),
        # Someone aimed it at the approved branch: never merged from here.
        ({"base": {**_pull()["base"], "ref": "main"}}, "moved"),
        ({"base": {**_pull()["base"], "ref": "main"}, "merged": True}, "moved"),
        ({"base": {**_pull()["base"], "repo": {"full_name": "eve/project"}}}, "moved"),
    ],
)
def test_a_pull_request_is_read_again_before_the_merge(
    fake: FakeGitHub, changes: dict[str, Any], expected: str
) -> None:
    fake.on("GET /pulls/7", 200, _pull(**changes))
    assert fake.github.merge_pull(REPO, 7, COMMIT, "merge") == expected
    assert fake.github.was_merged(REPO, 7, COMMIT) is (expected == "merged")
    assert fake.sent("PUT /merge") == []


@pytest.mark.parametrize(
    ("status", "expected"), [(200, "merged"), (405, "refused"), (409, "moved")]
)
def test_the_merge_names_the_commit(fake: FakeGitHub, status: int, expected: str) -> None:
    fake.on("GET /pulls/7", 200, _pull(mergeable=None))
    fake.on("PUT /pulls/7/merge", status, {})
    assert fake.github.merge_pull(REPO, 7, COMMIT, "squash") == expected
    assert fake.sent("PUT /merge") == [{"sha": COMMIT, "merge_method": "squash"}]


def test_an_unexpected_answer_stops_everything(fake: FakeGitHub) -> None:
    fake.on("GET /pulls/7", 200, {"number": 7})
    with pytest.raises(ForgeError, match="not the one expected"):
        fake.github.merge_pull(REPO, 7, COMMIT, "merge")
    # Redirects are not followed: they would carry the token elsewhere.
    fake.on("GET /pulls/7", 302, {})
    with pytest.raises(ForgeError, match="302"):
        fake.github.merge_pull(REPO, 7, COMMIT, "merge")


def test_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWAIRM_GITHUB_CLIENT_ID", raising=False)
    assert GitHub.from_env() is None
    monkeypatch.setenv("SWAIRM_GITHUB_CLIENT_ID", "client-1")
    monkeypatch.delenv("SWAIRM_GITHUB_PRIVATE_KEY_FILE", raising=False)
    with pytest.raises(RuntimeError, match="PRIVATE_KEY_FILE"):
        GitHub.from_env()
    key = tmp_path / "key.pem"
    monkeypatch.setenv("SWAIRM_GITHUB_PRIVATE_KEY_FILE", str(key))
    with pytest.raises(RuntimeError, match="cannot be read"):
        GitHub.from_env()
    key.write_text("not a key")
    with pytest.raises(RuntimeError, match="not valid"):
        GitHub.from_env()
    key.write_text(PEM)
    assert GitHub.from_env() is not None
