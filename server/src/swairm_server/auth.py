"""Operator accounts, sessions, CSRF protection and rate limiting.

See docs/internals/authentication.md. In short:
- passwords are hashed with Argon2id (swairm_server.passwords);
- a session is a random token in a ``__Host-`` cookie (Secure, HttpOnly,
  SameSite=Strict); the server stores only its SHA-256;
- a state-changing request made with a session must carry the session's CSRF
  token, and browsers' Fetch Metadata must not mark it cross-site;
- every request is rate limited per client address, sign-in and registration
  more strictly, and failed sign-ins per account;
- errors are generic: they never tell whether an email is registered.
"""

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from swairm_server.audit import record_event
from swairm_server.db.models import Operator, OperatorSession
from swairm_server.passwords import (
    MAX_PASSWORD_LENGTH,
    HashingBusy,
    hash_password,
    needs_rehash,
    verify_password,
)
from swairm_server.ratelimit import SlidingWindowLimiter

SESSION_COOKIE = "__Host-swairm_session"
CSRF_HEADER = "X-CSRF-Token"
SESSION_IDLE_TIMEOUT = timedelta(hours=1)
SESSION_LIFETIME = timedelta(hours=12)
# last_seen_at is written at most this often per session.
LAST_SEEN_RESOLUTION = timedelta(minutes=1)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_EMAIL_LENGTH = 254
MAX_NAME_LENGTH = 100

RegistrationMode = Literal["closed", "open"]


@dataclass
class AuthSettings:
    """Authentication settings; the defaults are the safe ones."""

    registration: RegistrationMode = "closed"
    requests_per_minute: int = 300
    auth_attempts_per_minute: int = 10
    failed_logins_per_account: int = 10
    failed_login_window_seconds: float = 15 * 60

    @classmethod
    def from_env(cls) -> AuthSettings:
        mode = os.environ.get("SWAIRM_REGISTRATION", "closed")
        if mode not in ("closed", "open"):
            raise RuntimeError("SWAIRM_REGISTRATION must be 'closed' or 'open'.")
        return cls(registration=cast(RegistrationMode, mode))


@dataclass
class Limiters:
    requests: SlidingWindowLimiter
    auth_attempts: SlidingWindowLimiter
    failed_logins: SlidingWindowLimiter = field(repr=False)

    @classmethod
    def from_settings(cls, settings: AuthSettings) -> Limiters:
        return cls(
            requests=SlidingWindowLimiter(settings.requests_per_minute, 60),
            auth_attempts=SlidingWindowLimiter(settings.auth_attempts_per_minute, 60),
            failed_logins=SlidingWindowLimiter(
                settings.failed_logins_per_account, settings.failed_login_window_seconds
            ),
        )


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(session_token: str) -> str:
    """Derived from the session token: only its holder can compute it."""
    return hmac.new(session_token.encode(), b"swairm-csrf", hashlib.sha256).hexdigest()


def normalize_email(email: str) -> str:
    return email.strip().lower()


_log = logging.getLogger(__name__)


def client_key(host: str) -> str:
    """The rate-limit key of a client address: IPv6 by /64, the block a host gets."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def _client(request: Request) -> str:
    # Behind a reverse proxy, uvicorn sets this from X-Forwarded-For when the proxy
    # is listed in FORWARDED_ALLOW_IPS (docs/hosting/tls.md).
    return client_key(request.client.host if request.client else "unknown")


_warned_untrusted_proxy = False


def _warn_if_proxy_untrusted(request: Request) -> None:
    """Warn once when forwarded headers come from a proxy the server does not trust.

    A trusted proxy's client address is taken from X-Forwarded-For, so it appears
    in it; if it does not, every client shares the proxy's address and limits.
    """
    global _warned_untrusted_proxy
    forwarded = request.headers.get("X-Forwarded-For")
    if _warned_untrusted_proxy or not forwarded or request.client is None:
        return
    if request.client.host not in (part.strip() for part in forwarded.split(",")):
        _warned_untrusted_proxy = True
        _log.warning(
            "Forwarded headers from %s, which FORWARDED_ALLOW_IPS does not trust: every"
            " client shares its rate limits (docs/hosting/tls.md).",
            request.client.host,
        )


def _too_many() -> JSONResponse:
    return JSONResponse({"detail": "Too many requests. Try again later."}, status_code=429)


def install_protections(app: FastAPI, limiters: Limiters) -> None:
    """Rate limiting and cross-site request checks, for every route."""

    @app.middleware("http")
    async def protect(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        _warn_if_proxy_untrusted(request)
        if not limiters.requests.hit(_client(request)):
            return _too_many()
        if request.method not in SAFE_METHODS:
            # Fetch Metadata: modern browsers say where a request comes from.
            site = request.headers.get("Sec-Fetch-Site")
            if site is not None and site not in ("same-origin", "none"):
                return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            # API answers may hold secrets (a daemon token, a CSRF token): never cache.
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(HashingBusy)
    async def busy(request: Request, error: HashingBusy) -> JSONResponse:
        return JSONResponse(
            {"detail": "The server is busy. Try again later."},
            status_code=503,
            headers={"Retry-After": "5"},
        )


# --- Database and session dependencies -------------------------------------------


def get_db(request: Request) -> Iterator[Session]:
    """One transaction per request: committed on success, rolled back on error."""
    factory: sessionmaker[Session] = request.app.state.sessions
    with factory() as db, db.begin():
        yield db


Db = Annotated[Session, Depends(get_db)]


@dataclass
class CurrentSession:
    operator_id: uuid.UUID
    operator_name: str
    session: OperatorSession
    token: str


def peek_session(db: Session, token: str | None) -> OperatorSession | None:
    """The valid session of this token, without counting as activity: a page left open does
    not keep its operator signed in."""
    if not token or len(token) > 128:
        return None
    row = db.scalar(select(OperatorSession).where(OperatorSession.token_hash == token_hash(token)))
    now = datetime.now(UTC)
    if (
        row is None
        or row.revoked_at is not None
        or row.expires_at <= now
        or row.last_seen_at + SESSION_IDLE_TIMEOUT <= now
    ):
        return None
    return row


def _load_session(db: Session, token: str | None) -> OperatorSession | None:
    row, now = peek_session(db, token), datetime.now(UTC)
    if row is not None and now - row.last_seen_at >= LAST_SEEN_RESOLUTION:
        row.last_seen_at = now
    return row


def current_session(request: Request, db: Db) -> CurrentSession:
    """The signed-in operator; 401 otherwise, and 403 on a missing CSRF token."""
    token = request.cookies.get(SESSION_COOKIE)
    row = _load_session(db, token)
    if row is None or token is None:
        raise HTTPException(status_code=401, detail="Sign in first.")
    if request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        if not hmac.compare_digest(sent, csrf_token(token)):
            raise HTTPException(status_code=403, detail="Missing or invalid CSRF token.")
    return CurrentSession(row.operator_id, row.operator_name, row, token)


Signed = Annotated[CurrentSession, Depends(current_session)]


# --- Routes ------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Credentials(_Strict):
    email: str = Field(min_length=3, max_length=MAX_EMAIL_LENGTH)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


# One line of printable text: an administrator's terminal shows emails, and other operators'
# agents read display names.
NAME_PATTERN = r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]+$"


class Registration(Credentials):
    email: str = Field(min_length=3, max_length=MAX_EMAIL_LENGTH, pattern=NAME_PATTERN)
    display_name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH, pattern=NAME_PATTERN)


class SessionInfo(BaseModel):
    operator_id: uuid.UUID
    display_name: str
    csrf_token: str
    expires_at: datetime


INVALID_CREDENTIALS = "Invalid email or password."


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )


def _check_auth_rate(request: Request, limiters: Limiters) -> None:
    if not limiters.auth_attempts.hit(_client(request)):
        raise HTTPException(status_code=429, detail="Too many requests. Try again later.")


def create_operator(db: Session, email: str, display_name: str, password: str) -> Operator | None:
    """Create an operator; None if the email is taken. Raises ValueError on a bad password."""
    password_hash = hash_password(password)
    email = normalize_email(email)
    taken = db.scalar(select(Operator.id).where(func.lower(Operator.email) == email))
    if taken is not None:
        return None
    operator = Operator(email=email, display_name=display_name.strip(), password_hash=password_hash)
    try:
        # A savepoint: a concurrent registration of the same email loses cleanly.
        with db.begin_nested():
            db.add(operator)
    except IntegrityError:
        return None
    return operator


def build_router(settings: AuthSettings, limiters: Limiters) -> APIRouter:
    router = APIRouter(prefix="/api/auth")

    # With registration closed (the default) the route does not exist at all.
    if settings.registration == "open":

        @router.post("/register", status_code=202)
        def register(body: Registration, request: Request, db: Db) -> dict[str, str]:
            """Open registration only. The answer is the same whether or not the email is taken."""
            _check_auth_rate(request, limiters)
            if "@" not in body.email or not body.display_name.strip():
                raise HTTPException(status_code=422, detail="Invalid email or display name.")
            try:
                operator = create_operator(db, body.email, body.display_name, body.password)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from None
            if operator is not None:
                record_event(
                    db,
                    actor_type="operator",
                    actor_id=operator.id,
                    actor_name=operator.display_name,
                    action="operator.registered",
                    target=f"operator:{operator.id}",
                )
            return {"status": "If this email can be registered, the account now exists: sign in."}

    @router.post("/login", response_model=None)
    def login(
        body: Credentials, request: Request, response: Response, db: Db
    ) -> SessionInfo | JSONResponse:
        _check_auth_rate(request, limiters)
        email = normalize_email(body.email)
        # Counted before verifying, atomically: concurrent guesses cannot exceed the
        # limit. A successful sign-in clears the count.
        if not limiters.failed_logins.hit(email):
            raise HTTPException(status_code=429, detail="Too many requests. Try again later.")
        operator = db.scalar(select(Operator).where(func.lower(Operator.email) == email))
        # Verified even for an unknown email: both cases take the same time.
        valid = verify_password(operator.password_hash if operator else None, body.password)
        if operator is None or not valid:
            if operator is not None:
                record_event(
                    db,
                    actor_type="operator",
                    actor_id=operator.id,
                    actor_name=operator.display_name,
                    action="auth.login_failed",
                    target=f"operator:{operator.id}",
                )
            # Returned, not raised: the transaction, and so the audit event, is committed.
            return JSONResponse({"detail": INVALID_CREDENTIALS}, status_code=401)
        limiters.failed_logins.reset(email)
        if needs_rehash(operator.password_hash):
            operator.password_hash = hash_password(body.password)
        # A new token on every sign-in: a session id set before sign-in is never reused.
        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        row = OperatorSession(
            operator_id=operator.id,
            operator_name=operator.display_name,
            token_hash=token_hash(token),
            created_at=now,
            last_seen_at=now,
            expires_at=now + SESSION_LIFETIME,
        )
        db.add(row)
        record_event(
            db,
            actor_type="operator",
            actor_id=operator.id,
            actor_name=operator.display_name,
            action="auth.login_succeeded",
            target=f"operator:{operator.id}",
        )
        _set_cookie(response, token)
        return SessionInfo(
            operator_id=operator.id,
            display_name=operator.display_name,
            csrf_token=csrf_token(token),
            expires_at=row.expires_at,
        )

    @router.get("/session")
    def session_info(current: Signed) -> SessionInfo:
        return SessionInfo(
            operator_id=current.operator_id,
            display_name=current.operator_name,
            csrf_token=csrf_token(current.token),
            expires_at=current.session.expires_at,
        )

    @router.post("/logout", status_code=204)
    def logout(current: Signed, response: Response, db: Db) -> None:
        current.session.revoked_at = datetime.now(UTC)
        record_event(
            db,
            actor_type="operator",
            actor_id=current.operator_id,
            actor_name=current.operator_name,
            action="auth.logout",
            target=f"operator:{current.operator_id}",
        )
        response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True)

    return router
