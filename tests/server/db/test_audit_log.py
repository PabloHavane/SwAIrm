"""The audit log in the database: append-only, chained, verifiable."""

import uuid
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from swairm_server import audit
from swairm_server.audit import record_event, verify_database
from swairm_server.db.models import AuditEvent

pytestmark = pytest.mark.db


def record(session: Session, count: int) -> list[AuditEvent]:
    return [
        record_event(
            session,
            actor_type="operator",
            actor_id=uuid.uuid4(),
            actor_name="Ada",
            action="test.action",
            target=f"thing/{number}",
            details={"number": number, "big": 10**30, "nested": {"z": [1, "two", True], "a": None}},
        )
        for number in range(count)
    ]


def test_events_chain_and_verify(session: Session) -> None:
    events = record(session, 3)
    session.commit()
    session.expire_all()  # read back what the database stored

    assert events[0].previous_hash is None
    assert events[1].previous_hash == events[0].hash
    assert verify_database(session) == []


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_event SET actor_name = 'forged'",
        "DELETE FROM audit_event",
        "TRUNCATE audit_event",
    ],
)
def test_history_cannot_be_rewritten_even_by_the_owner(session: Session, statement: str) -> None:
    record(session, 2)
    session.commit()

    with pytest.raises(DBAPIError, match="append-only"):
        session.execute(text(statement))
    session.rollback()
    assert verify_database(session) == []


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_event SET actor_name = 'forged'",
        "DELETE FROM audit_event",
        "TRUNCATE audit_event",
    ],
)
def test_application_role_cannot_rewrite_history(session: Session, statement: str) -> None:
    record(session, 1)
    session.commit()

    session.execute(text("SET LOCAL ROLE swairm_app"))
    with pytest.raises(DBAPIError, match="permission denied"):
        session.execute(text(statement))
    session.rollback()


def test_application_role_can_append(session: Session) -> None:
    session.execute(text("SET LOCAL ROLE swairm_app"))
    record(session, 2)
    session.commit()

    assert verify_database(session) == []


INSERT = (
    "INSERT INTO audit_event (actor_type, actor_name, action, previous_hash, hash)"
    " VALUES ('system', 's', 'raw', :previous, :hash)"
)


@pytest.mark.parametrize("role", [None, "swairm_app"])
def test_an_entry_must_extend_the_latest_one(session: Session, role: str | None) -> None:
    first, second = record(session, 2)
    session.commit()
    if role:
        session.execute(text(f"SET LOCAL ROLE {role}"))

    cases: list[tuple[str, dict[str, Any]]] = [
        (INSERT, {"previous": first.hash, "hash": "1" * 64}),  # fork from an older entry
        (INSERT, {"previous": None, "hash": "2" * 64}),  # a second first entry
        (  # an explicit id before the latest entry
            "INSERT INTO audit_event (id, actor_type, actor_name, action, previous_hash, hash)"
            " OVERRIDING SYSTEM VALUE VALUES (:id, 'system', 's', 'raw', :previous, :hash)",
            {"id": first.id, "previous": second.hash, "hash": "3" * 64},
        ),
    ]
    for statement, values in cases:
        savepoint = session.begin_nested()
        with pytest.raises(
            DBAPIError, match=r"extend the latest|no previous hash|duplicate|permission denied"
        ):
            session.execute(text(statement), values)
        savepoint.rollback()
    session.rollback()

    assert verify_database(session) == []


def test_a_rolled_back_event_leaves_the_chain_valid(session: Session) -> None:
    record(session, 2)
    session.commit()
    record(session, 1)
    session.rollback()  # its id is used up
    record(session, 1)
    session.commit()

    assert verify_database(session) == []


def test_floats_in_details_are_refused(session: Session) -> None:
    with pytest.raises(ValueError, match="float"):
        record_event(
            session,
            actor_type="system",
            actor_id=None,
            actor_name="server",
            action="a",
            details={"ratio": 1e20},
        )


def test_application_role_privileges(session: Session) -> None:
    """swairm_app reads and appends audit events only; it has normal rights elsewhere."""
    tables = session.scalars(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    ).all()

    for table in tables:
        if table == "alembic_version":
            continue
        rights = {
            right
            for right in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            if session.scalar(
                text("SELECT has_table_privilege('swairm_app', :table, :right)"),
                {"table": f"public.{table}", "right": right},
            )
        }
        # audit_event: INSERT is granted on columns (all but id), not on the table.
        # operator_session and daemon: UPDATE is granted on a few columns only.
        expected = {
            "audit_event": {"SELECT"},
            "operator_session": {"SELECT", "INSERT"},
            "daemon": {"SELECT", "INSERT"},
            # Agents' messages and the logbook stay as written.
            "message": {"SELECT", "INSERT"},
            # Only the administrator connects a repository; deliveries are never deleted.
            "forge_repository": {"SELECT"},
            "delivery": {"SELECT", "INSERT", "UPDATE"},
        }.get(table, {"SELECT", "INSERT", "UPDATE", "DELETE"})
        assert rights == expected, table


def test_tampering_by_the_administrator_is_detected(session: Session) -> None:
    """An administrator who disables the trigger and edits a row is caught by verify."""
    events = record(session, 3)
    session.commit()
    middle = events[1].id

    session.execute(text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_no_update_delete"))
    session.execute(
        text("UPDATE audit_event SET actor_name = 'forged' WHERE id = :id"), {"id": middle}
    )
    session.execute(text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_no_update_delete"))
    session.commit()
    session.expire_all()

    assert [problem.entry_id for problem in verify_database(session)] == [middle]


def test_removed_entry_is_detected(session: Session) -> None:
    events = record(session, 3)
    session.commit()

    session.execute(text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_no_update_delete"))
    session.execute(text("DELETE FROM audit_event WHERE id = :id"), {"id": events[1].id})
    session.execute(text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_no_update_delete"))
    session.commit()

    assert verify_database(session) != []


def test_verify_command(
    session: Session,
    engine: Engine,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    record(session, 2)
    session.commit()
    monkeypatch.setenv("SWAIRM_DATABASE_URL", database_url)

    assert audit.main(["verify"]) == 0
    assert "2 entries, chain intact" in capsys.readouterr().out

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_no_update_delete")
        )
        connection.execute(text("UPDATE audit_event SET target = 'forged'"))
        connection.execute(
            text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_no_update_delete")
        )

    assert audit.main(["verify"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_verify_command_needs_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWAIRM_DATABASE_URL", raising=False)

    assert audit.main(["verify"]) == 2


def test_application_role_cannot_choose_entry_ids(session: Session) -> None:
    last = record(session, 1)[0]
    session.commit()
    session.execute(text("SET LOCAL ROLE swairm_app"))

    with pytest.raises(DBAPIError, match="permission denied"):
        session.execute(
            text(
                "INSERT INTO audit_event (id, actor_type, actor_name, action, previous_hash, hash)"
                " OVERRIDING SYSTEM VALUE VALUES (:id, 'system', 's', 'raw', :previous, :hash)"
            ),
            {"id": last.id + 1000, "previous": last.hash, "hash": "4" * 64},
        )
    session.rollback()


def test_chain_check_ignores_a_shadowing_temporary_table(session: Session) -> None:
    record(session, 2)
    session.commit()
    session.execute(text("SET LOCAL ROLE swairm_app"))
    session.execute(text("CREATE TEMPORARY TABLE audit_event (id bigint, hash text)"))

    with pytest.raises(DBAPIError, match="extend the latest"):
        session.execute(
            text(INSERT.replace("INTO audit_event", "INTO public.audit_event")),
            {"previous": None, "hash": "5" * 64},
        )
    session.rollback()
