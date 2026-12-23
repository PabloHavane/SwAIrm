"""The audit log: the single place that writes audit events, and its verification.

Every state-changing action is recorded through :func:`record_event`. Entries are
chained: each holds the SHA-256 of the previous one (``previous_hash``) and its own
(``hash``), computed over a canonical serialization (docs/internals/audit-log.md). The database
refuses updates, deletes and truncation of ``audit_event`` (migration 0002).

Run ``swairm-audit verify`` (or ``python -m swairm_server.audit verify``) to check
the chain; it exits with status 1 when it finds a problem.
"""

import argparse
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import create_engine, func, pool, select, text
from sqlalchemy.orm import Session

from swairm_server.db.models import AuditEvent
from swairm_server.db.values import AUDIT_ACTOR_TYPES

HASH_ALGORITHM = "sha256"
# Serializes writers so that each new entry chains on the latest one.
CHAIN_LOCK_KEY = 0x5357_4149_524D_0001  # "SWAIRM" + 1, a fixed advisory lock key


@dataclass(frozen=True)
class ChainProblem:
    """A defect found by :func:`verify_chain`, located by entry id."""

    entry_id: int
    reason: str


def canonical_bytes(
    *,
    project_id: uuid.UUID | None,
    actor_type: str,
    actor_id: uuid.UUID | None,
    actor_name: str,
    action: str,
    target: str | None,
    details: dict[str, Any] | None,
    created_at: datetime,
    previous_hash: str | None,
) -> bytes:
    """The bytes an entry's hash covers: UTF-8 JSON, keys sorted, no whitespace.

    UUIDs are lowercase strings; ``created_at`` is UTC ISO 8601 with microseconds.
    The database id is not covered: order is given by the ``previous_hash`` links.
    """
    if created_at.tzinfo is None:
        raise ValueError("created_at must be timezone-aware")
    document = {
        "project_id": str(project_id) if project_id else None,
        "actor_type": actor_type,
        "actor_id": str(actor_id) if actor_id else None,
        "actor_name": actor_name,
        "action": action,
        "target": target,
        "details": details,
        "created_at": created_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "previous_hash": previous_hash,
    }
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def entry_hash(event: AuditEvent) -> str:
    """Recompute the hash of a stored entry."""
    return hashlib.sha256(
        canonical_bytes(
            project_id=event.project_id,
            actor_type=event.actor_type,
            actor_id=event.actor_id,
            actor_name=event.actor_name,
            action=event.action,
            target=event.target,
            details=event.details,
            created_at=event.created_at,
            previous_hash=event.previous_hash,
        )
    ).hexdigest()


def _check_json(value: object, depth: int = 0) -> None:
    """Refuse values whose stored form could differ from what was hashed."""
    if depth > 32:
        raise ValueError("details nested too deeply")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, list):
        for item in value:
            _check_json(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("details keys must be strings")
            _check_json(item, depth + 1)
        return
    raise ValueError(f"details may not hold {type(value).__name__} values")


def lock_chain(session: Session) -> None:
    """Take the audit chain's lock for the rest of the transaction.

    ``record_event`` takes it anyway. A transaction that will also lock task rows
    takes it first, so that every transaction locks in the same order: the chain,
    then the rows. Without this, two transactions could deadlock."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CHAIN_LOCK_KEY})


def record_event(
    session: Session,
    *,
    actor_type: str,
    actor_id: uuid.UUID | None,
    actor_name: str,
    action: str,
    target: str | None = None,
    details: dict[str, Any] | None = None,
    project_id: uuid.UUID | None = None,
) -> AuditEvent:
    """Append one event to the audit log, in the caller's transaction.

    Call it in the same transaction as the state change it records, so that both
    are committed or neither is. ``details`` holds strings, integers, booleans,
    null, lists and string-keyed objects only: no floats, whose text form may
    change in the database and break the hash. Agent-supplied text in it stays
    untrusted data.
    """
    if actor_type not in AUDIT_ACTOR_TYPES:
        raise ValueError(f"unknown actor_type: {actor_type!r}")
    if (actor_type == "system") != (actor_id is None):
        raise ValueError("actor_id is required, except for the system")
    _check_json(details)

    lock_chain(session)
    previous_hash = session.scalar(select(AuditEvent.hash).order_by(AuditEvent.id.desc()).limit(1))
    # Microseconds: what PostgreSQL stores.
    created_at = datetime.now(UTC)
    event = AuditEvent(
        project_id=project_id,
        actor_type=actor_type,
        actor_id=actor_id,
        actor_name=actor_name,
        action=action,
        target=target,
        details=details,
        created_at=created_at,
        previous_hash=previous_hash,
    )
    event.hash = entry_hash(event)
    session.add(event)
    session.flush()
    return event


def verify_chain(events: Iterable[AuditEvent]) -> list[ChainProblem]:
    """Check entries given in id order; return every problem found (empty: chain intact).

    Detects a modified entry (its hash no longer matches), a removed or inserted
    entry (a broken link) and a removed first entry. It cannot detect
    the removal of the latest entries, nor a full rewrite with recomputed hashes:
    witnesses address those in the beta (docs/internals/audit-log.md).
    """
    problems: list[ChainProblem] = []
    previous: AuditEvent | None = None
    for event in events:
        if entry_hash(event) != event.hash:
            problems.append(ChainProblem(event.id, "content does not match its hash"))
        if previous is None:
            if event.previous_hash is not None:
                problems.append(ChainProblem(event.id, "first entry has a previous hash"))
        else:
            # Ids may have gaps (a rolled-back insert uses up its id): only links count.
            if event.previous_hash != previous.hash:
                problems.append(ChainProblem(event.id, "previous_hash does not match"))
        previous = event
    return problems


def verify_database(session: Session) -> list[ChainProblem]:
    """Verify the whole audit log stored in the database."""
    events = session.scalars(
        select(AuditEvent).order_by(AuditEvent.id).execution_options(yield_per=1000)
    )
    return verify_chain(events)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swairm-audit", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["verify"], help="verify the hash chain")
    parser.parse_args(argv)

    url = os.environ.get("SWAIRM_DATABASE_URL")
    if not url:
        print("Set SWAIRM_DATABASE_URL to the database to verify.", file=sys.stderr)
        return 2
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with Session(engine) as session:
            problems = verify_database(session)
            count = session.scalar(select(func.count()).select_from(AuditEvent))
    finally:
        engine.dispose()

    for problem in problems:
        print(f"entry {problem.entry_id}: {problem.reason}")
    if problems:
        print(f"Audit log verification FAILED: {len(problems)} problem(s).")
        return 1
    print(f"Audit log verified: {count or 0} entries, chain intact.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
