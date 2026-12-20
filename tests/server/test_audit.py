"""Audit log rules that need no database: serialization, chain checks, single writer."""

import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from swairm_server.audit import canonical_bytes, entry_hash, verify_chain
from swairm_server.db.models import AuditEvent

ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 12, 20, 12, 0, 0, 123456, tzinfo=UTC)


def chain(length: int) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    previous: str | None = None
    for number in range(1, length + 1):
        event = AuditEvent(
            id=number,
            project_id=None,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action=f"action.{number}",
            target=None,
            details={"n": number},
            created_at=START + timedelta(seconds=number),
            previous_hash=previous,
        )
        event.hash = entry_hash(event)
        previous = event.hash
        events.append(event)
    return events


def test_canonical_serialization_is_documented_form() -> None:
    data = canonical_bytes(
        project_id=uuid.UUID("01890000-0000-7000-8000-000000000001"),
        actor_type="operator",
        actor_id=uuid.UUID("01890000-0000-7000-8000-000000000002"),
        actor_name="Ada",
        action="project.create",
        target="project/alpha",
        details={"b": 1, "a": "é"},
        created_at=START.astimezone(timezone(timedelta(hours=2))),
        previous_hash=None,
    )

    assert (
        data
        == (
            '{"action":"project.create","actor_id":"01890000-0000-7000-8000-000000000002",'
            '"actor_name":"Ada","actor_type":"operator","created_at":"2026-12-20T12:00:00.123456+00:00",'
            '"details":{"a":"é","b":1},"previous_hash":null,'
            '"project_id":"01890000-0000-7000-8000-000000000001","target":"project/alpha"}'
        ).encode()
    )
    assert len(hashlib.sha256(data).hexdigest()) == 64


def test_naive_timestamps_are_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        canonical_bytes(
            project_id=None,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action="a",
            target=None,
            details=None,
            created_at=datetime(2026, 1, 1),
            previous_hash=None,
        )


def test_intact_chain_verifies() -> None:
    assert verify_chain(chain(5)) == []
    assert verify_chain([]) == []


def test_modified_entry_is_detected() -> None:
    events = chain(5)
    events[2].actor_name = "someone else"

    assert [problem.entry_id for problem in verify_chain(events)] == [3]


def test_modified_last_entry_is_detected() -> None:
    events = chain(3)
    events[-1].details = {"n": 99}

    assert [problem.entry_id for problem in verify_chain(events)] == [3]


def test_removed_entry_is_detected() -> None:
    events = chain(5)
    del events[2]

    assert [(p.entry_id, p.reason) for p in verify_chain(events)] == [
        (4, "previous_hash does not match")
    ]


def test_gaps_in_ids_alone_are_not_problems() -> None:
    """A rolled-back insert uses up its id: only the links matter."""
    events = chain(3)
    events[2].id = 10

    assert verify_chain(events) == []


def test_removed_first_entry_is_detected() -> None:
    events = chain(3)[1:]

    assert verify_chain(events)[0].reason == "first entry has a previous hash"


def test_rehashed_entry_breaks_the_next_link() -> None:
    """Recomputing a modified entry's hash still breaks the following link."""
    events = chain(4)
    events[1].action = "forged"
    events[1].hash = entry_hash(events[1])

    assert [(p.entry_id, p.reason) for p in verify_chain(events)] == [
        (3, "previous_hash does not match")
    ]


def test_only_the_audit_service_writes_audit_events() -> None:
    """Every audit event goes through swairm_server.audit.record_event."""
    writers = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "server" / "src").rglob("*.py")
        if re.search(r"(?<!class )\bAuditEvent\(", path.read_text(encoding="utf-8"))
        or re.search(r"insert\(\s*AuditEvent", path.read_text(encoding="utf-8"))
    ]

    assert writers == ["server/src/swairm_server/audit.py"]
