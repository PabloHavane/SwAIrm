"""The GitHub implementation of ``forge``, as a GitHub App (ADR 0003, docs/hosting/forge.md).

The App's private key stays in a file only the server reads. It signs short-lived JSON web
tokens, exchanged for installation tokens limited to one repository and to the permissions
in ``PERMISSIONS``: never ``workflows``. Tokens live in memory only. Every answer is
validated before use.
"""

import base64
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import httpx2
import jwt
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from swairm_server.db.values import MERGE_METHODS
from swairm_server.forge import Checks, ForgeError, Merge
from swairm_server.repository import TARGET_BRANCH, WORK_BRANCH, Remote

API: Final = "https://api.github.com"
WEB: Final = "https://github.com"
API_VERSION: Final = "2026-03-10"
REPOSITORY: Final = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
PERMISSIONS: Final = {
    "contents": "write",
    "pull_requests": "write",
    "checks": "read",
    "statuses": "read",
}
# GitHub accepts at most 10 minutes; the clock may differ a little.
_JWT_SECONDS: Final = 540
_CLOCK_SKEW: Final = 60
# Installation tokens live one hour: renewed well before.
_TOKEN_SECONDS: Final = 45 * 60
_PAGE: Final = 100
_MAX_PAGES: Final = 10
_PASSED: Final = ("success", "neutral", "skipped")

_SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]


class _Installation(BaseModel):
    id: Annotated[int, Field(gt=0)]


class _Token(BaseModel):
    token: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{20,1000}$")]


class _Repo(BaseModel):
    full_name: str


class _Side(BaseModel):
    ref: str
    sha: _SHA
    repo: _Repo | None


class _Pull(BaseModel):
    number: Annotated[int, Field(gt=0)]
    state: Literal["open", "closed"]
    merged: bool = False
    mergeable: bool | None = None
    head: _Side
    base: _Side


class _Run(BaseModel):
    status: str
    conclusion: str | None


class _Runs(BaseModel):
    total_count: int
    check_runs: list[_Run]


class _Status(BaseModel):
    state: str
    total_count: int


_PULLS: Final = TypeAdapter(list[_Pull])


@dataclass
class GitHub:
    client_id: str
    private_key: str = field(repr=False)
    transport: httpx2.BaseTransport | None = None
    clock: Callable[[], float] = time.time
    _tokens: dict[str, tuple[str, float]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_env(cls) -> GitHub | None:
        """From SWAIRM_GITHUB_CLIENT_ID and SWAIRM_GITHUB_PRIVATE_KEY_FILE; None without."""
        client_id = os.environ.get("SWAIRM_GITHUB_CLIENT_ID", "").strip()
        key_file = os.environ.get("SWAIRM_GITHUB_PRIVATE_KEY_FILE", "").strip()
        if not client_id:
            return None
        if not key_file:
            raise RuntimeError("Set SWAIRM_GITHUB_PRIVATE_KEY_FILE with SWAIRM_GITHUB_CLIENT_ID.")
        try:
            key = Path(key_file).read_text(encoding="ascii")
        except OSError, UnicodeDecodeError:
            raise RuntimeError("The GitHub App's private key cannot be read.") from None
        github = cls(client_id, key)
        github._app_token()  # An invalid key stops the server now, not at the first push.
        return github

    # --- Requests ----------------------------------------------------------------------

    def _app_token(self) -> str:
        now = int(self.clock())
        claims = {"iat": now - _CLOCK_SKEW, "exp": now + _JWT_SECONDS, "iss": self.client_id}
        try:
            return jwt.encode(claims, self.private_key, algorithm="RS256")
        except jwt.PyJWTError, ValueError, TypeError:
            raise RuntimeError("The GitHub App's private key is not valid.") from None

    def _call(
        self, token: str, method: str, path: str, accepted: tuple[int, ...], **options: Any
    ) -> httpx2.Response:
        try:
            with httpx2.Client(
                base_url=API,
                transport=self.transport,
                timeout=30,
                follow_redirects=False,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "SwAIrm",
                    "X-GitHub-Api-Version": API_VERSION,
                },
            ) as client:
                answer = client.request(method, path, **options)
        except httpx2.HTTPError as error:
            raise ForgeError(f"GitHub cannot be reached: {type(error).__name__}") from None
        if answer.status_code not in accepted:
            raise ForgeError(f"GitHub answered {answer.status_code} to {method} {path}")
        return answer

    def _token(self, repository: str) -> str:
        if not REPOSITORY.fullmatch(repository):
            raise ForgeError("not a GitHub repository name")
        with self._lock:
            held = self._tokens.get(repository)
            if held is not None and held[1] > self.clock():
                return held[0]
            app = self._app_token()
            found = self._call(app, "GET", f"/repos/{repository}/installation", (200,))
            installation = _read(_Installation, found)
            answer = self._call(
                app,
                "POST",
                f"/app/installations/{installation.id}/access_tokens",
                (201,),
                json={
                    "repositories": [repository.partition("/")[2]],
                    "permissions": PERMISSIONS,
                },
            )
            token = _read(_Token, answer).token
            self._tokens[repository] = (token, self.clock() + _TOKEN_SECONDS)
            return token

    def _ask(
        self,
        repository: str,
        method: str,
        path: str,
        accepted: tuple[int, ...] = (200,),
        **options: Any,
    ) -> httpx2.Response:
        token = self._token(repository)
        return self._call(token, method, f"/repos/{repository}{path}", accepted, **options)

    # --- Forge -------------------------------------------------------------------------

    def remote(self, repository: str) -> Remote:
        basic = base64.b64encode(f"x-access-token:{self._token(repository)}".encode()).decode()
        return Remote(
            url=f"{WEB}/{repository}.git",
            config={f"http.{WEB}/.extraHeader": f"Authorization: Basic {basic}"},
        )

    def open_pull(self, repository: str, branch: str, title: str, body: str) -> int:
        if not WORK_BRANCH.fullmatch(branch):
            raise ForgeError("not a work branch")
        owner = repository.partition("/")[0]
        listed = self._ask(
            repository,
            "GET",
            "/pulls",
            params={"head": f"{owner}:{branch}", "base": TARGET_BRANCH, "state": "open"},
        )
        for pull in _read(_PULLS, listed):
            if pull.head.ref == branch and pull.base.ref == TARGET_BRANCH:
                return pull.number
        created = self._ask(
            repository,
            "POST",
            "/pulls",
            (201,),
            json={"head": branch, "base": TARGET_BRANCH, "title": title, "body": body},
        )
        return _read(_Pull, created).number

    def close_pull(self, repository: str, number: int) -> None:
        self._ask(repository, "PATCH", f"/pulls/{number}", json={"state": "closed"})

    def checks(self, repository: str, commit: str) -> Checks:
        runs: list[_Run] = []
        total = 0
        for page in range(1, _MAX_PAGES + 1):
            answer = self._ask(
                repository,
                "GET",
                f"/commits/{commit}/check-runs",
                params={"per_page": _PAGE, "page": page},
            )
            found = _read(_Runs, answer)
            total = found.total_count
            runs += found.check_runs
            if len(runs) >= total or not found.check_runs:
                break
        status = _read(_Status, self._ask(repository, "GET", f"/commits/{commit}/status"))
        finished = [run for run in runs if run.status == "completed"]
        if any(run.conclusion not in _PASSED for run in finished):
            return "failed"
        if status.total_count and status.state not in ("success", "pending"):
            return "failed"
        if len(finished) < total or (status.total_count and status.state == "pending"):
            return "pending"
        return "passed" if total or status.total_count else "none"

    def _pull(self, repository: str, number: int, commit: str) -> _Pull | None:
        """The pull request, if it is still the one the server made."""
        pull = _read(_Pull, self._ask(repository, "GET", f"/pulls/{number}"))
        if (
            pull.head.sha != commit
            or pull.base.ref != TARGET_BRANCH
            or pull.base.repo is None
            or pull.base.repo.full_name.lower() != repository.lower()
        ):
            return None
        return pull

    def was_merged(self, repository: str, number: int, commit: str) -> bool:
        pull = self._pull(repository, number, commit)
        return pull is not None and pull.merged

    def merge_pull(self, repository: str, number: int, commit: str, method: str) -> Merge:
        if method not in MERGE_METHODS:
            raise ForgeError("not a merge method")
        pull = self._pull(repository, number, commit)
        if pull is None:
            return "moved"
        if pull.merged:
            # A merge whose answer was lost, or a human's.
            return "merged"
        if pull.state != "open":
            return "moved"
        if pull.mergeable is False:
            return "conflict"
        answer = self._ask(
            repository,
            "PUT",
            f"/pulls/{number}/merge",
            (200, 405, 409),
            json={"sha": commit, "merge_method": method},
        )
        if answer.status_code == 200:
            return "merged"
        return "moved" if answer.status_code == 409 else "refused"


def _read[T](shape: type[T] | TypeAdapter[T], answer: httpx2.Response) -> T:
    adapter = shape if isinstance(shape, TypeAdapter) else TypeAdapter(shape)
    try:
        return adapter.validate_json(answer.content)
    except ValidationError:
        raise ForgeError("GitHub's answer is not the one expected") from None
