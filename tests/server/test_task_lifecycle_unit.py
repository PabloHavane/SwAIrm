"""The task state machine, without a database (issue #26)."""

import itertools
import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from swairm_server import task_lifecycle
from swairm_server.db.models import Task
from swairm_server.db.values import TASK_STATUSES
from swairm_server.task_lifecycle import (
    SYSTEM,
    TRANSITIONS,
    InvalidTransition,
    OfferBook,
    transition,
)
from swairm_shared.protocol import HEARTBEAT_SECONDS

ROOT = Path(__file__).resolve().parents[2]


def test_every_status_has_a_rule_and_terminal_statuses_stay_put() -> None:
    assert set(TRANSITIONS) == set(TASK_STATUSES)
    assert all(targets <= set(TASK_STATUSES) for targets in TRANSITIONS.values())
    assert TRANSITIONS["done"] == TRANSITIONS["cancelled"] == frozenset()


INVALID = [(a, b) for a, b in itertools.product(TASK_STATUSES, repeat=2) if b not in TRANSITIONS[a]]


@pytest.mark.parametrize(("start", "to"), INVALID)
def test_invalid_transitions_are_refused_before_anything_changes(start: str, to: str) -> None:
    task = Task(status=start)
    db: Any = None  # never reached: the check comes first
    with pytest.raises(InvalidTransition):
        transition(db, task, to, SYSTEM)
    assert task.status == start


def test_the_state_machine_matches_the_documentation() -> None:
    page = (ROOT / "docs" / "coordination" / "task-lifecycle.md").read_text(encoding="utf-8")
    documented: dict[str, set[str]] = {status: set() for status in TASK_STATUSES}
    for start, to in re.findall(r"^\| `([a-z_]+)` \| `([a-z_]+)` \|", page, re.MULTILINE):
        documented[start].add(to)
    assert documented == {status: set(targets) for status, targets in TRANSITIONS.items()}


@pytest.mark.parametrize(
    ("name", "expected"),
    [("worker-1", "worker-1"), ("Ada's bot!", "Ada-s bot"), ("$$$", "agent"), ("", "agent")],
)
def test_agent_git_names_are_safe(name: str, expected: str) -> None:
    from swairm_server.db.models import Agent

    agent = Agent(id=uuid.UUID(int=1), name=name)
    git_name, email = task_lifecycle.agent_identity(agent)
    assert git_name == expected
    assert email == f"agent-{uuid.UUID(int=1).hex}@agents.swairm.invalid"


def test_a_daemon_gets_one_round_of_offers_per_heartbeat_interval() -> None:
    now = 1000.0
    book = OfferBook(clock=lambda: now)
    daemon, other = uuid.uuid4(), uuid.uuid4()
    assert book.due(daemon)
    assert not book.due(daemon)
    assert book.due(other)
    # A ping slightly early is on time.
    now += HEARTBEAT_SECONDS - 1
    assert book.due(daemon)
    # Pinging every second never yields more than one round per interval on average.
    rounds = 0
    for _ in range(HEARTBEAT_SECONDS * 10):
        now += 1
        rounds += book.due(daemon)
    assert rounds == 10
