"""Placement in the organization chart: cycles, team size and depth."""

import uuid

import pytest

from swairm_server.agents import _folded, check_place

A, B, C, D, E = (uuid.UUID(int=n) for n in range(1, 6))


def test_a_valid_place_is_accepted() -> None:
    assert check_place({A: None, B: A, C: None}, C, B, 5, 3) is None
    assert check_place({A: None, B: A}, B, None, 5, 3) is None


@pytest.mark.parametrize("superior", [A, B, C])
def test_no_agent_is_its_own_superior(superior: uuid.UUID) -> None:
    problem = check_place({A: None, B: A, C: B}, A, superior, 5, 10)
    assert problem is not None
    assert "own superior" in problem


def test_a_chart_that_already_loops_is_refused_not_followed_forever() -> None:
    assert check_place({A: B, B: A, C: None}, C, A, 5, 100) is not None


def test_depth_counts_the_agents_under_the_moved_one() -> None:
    chart: dict[uuid.UUID, uuid.UUID | None] = {A: None, B: A, C: None, D: C, E: D}
    # A > B > C > D > E would be four links.
    assert "deeper" in (check_place(chart, C, B, 5, 3) or "")
    assert check_place(chart, C, A, 5, 3) is None
    assert check_place(chart, C, B, 5, 4) is None


def test_team_size_ignores_the_agent_already_there() -> None:
    chart: dict[uuid.UUID, uuid.UUID | None] = {A: None, B: A, C: A, D: None}
    assert "direct reports" in (check_place(chart, D, A, 2, 3) or "")
    assert check_place(chart, C, A, 2, 3) is None


def test_an_agent_of_a_team_over_the_limit_can_be_promoted_in_place() -> None:
    """To split that team: only the size check is skipped, and only without a move."""
    chart: dict[uuid.UUID, uuid.UUID | None] = {A: None, B: A, C: A, D: A, E: None}
    assert check_place(chart, B, A, 2, 3) is None
    assert check_place(chart, E, A, 2, 3) is not None


def test_lookalike_names_are_the_same_name() -> None:
    assert _folded("Worker-1") == _folded("worker 1") == _folded("WORKER.1")
    assert _folded("worker-1") != _folded("worker-2")
