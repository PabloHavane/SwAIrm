"""Schemas of the requests for human approval, and reading a bundle's commit."""

import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from swairm_server.approvals import Decision
from swairm_server.bundles import MAX_HEADER_BYTES, bundle_commit
from swairm_shared.tools import ProposePlan, ProposeReorganization, RequestApproval

SHA = "ab" * 20


def _task(key: str, *depends_on: str) -> dict[str, Any]:
    return {"key": key, "title": "t", "description": "d", "depends_on": list(depends_on)}


def test_a_plan_lists_tasks_after_what_they_depend_on() -> None:
    plan = {"summary": "s", "tasks": [_task("a"), _task("b", "a")]}
    assert ProposePlan.model_validate(plan).tasks[1].depends_on == ["a"]


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [_task("a", "a")],
        [_task("a", "b"), _task("b")],
        [_task("a"), _task("a")],
        [_task("a"), _task("b", "a", "a")],
        [_task("A key")],
        [_task(f"t{n}") for n in range(21)],
    ],
)
def test_invalid_plans_are_refused(tasks: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError):
        ProposePlan.model_validate({"summary": "s", "tasks": tasks})


def test_a_reorganization_names_no_director_and_each_agent_once() -> None:
    change = {
        "project_agent_id": str(uuid.uuid4()),
        "agent_role": "manager",
        "reports_to": str(uuid.uuid4()),
    }
    ProposeReorganization.model_validate({"justification": "j", "changes": [change]})
    for changes in ([], [change, change], [{**change, "agent_role": "director"}]):
        with pytest.raises(ValidationError):
            ProposeReorganization.model_validate({"justification": "j", "changes": changes})


@pytest.mark.parametrize(
    "values",
    [
        {"kind": "sensitive_action"},
        {"kind": "sensitive_action", "task_id": str(uuid.uuid4()), "commit_sha": SHA},
        {"kind": "merge_main"},
        {"kind": "merge_main", "commit_sha": "main"},
        {"kind": "merge_main", "commit_sha": SHA, "task_id": str(uuid.uuid4())},
        {"kind": "plan"},
    ],
)
def test_a_request_names_exactly_its_subject(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RequestApproval.model_validate({"justification": "j", **values})


def test_a_rejection_says_why() -> None:
    Decision.model_validate({"decision": "approve"})
    for body in ({"decision": "reject"}, {"decision": "reject", "comment": " "}, {}):
        with pytest.raises(ValidationError):
            Decision.model_validate(body)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (f"# v2 git bundle\n{SHA} refs/heads/task\n\n", SHA),
        (f"# v2 git bundle\n-{'cd' * 20} base\n{SHA} refs/heads/task\n\n", SHA),
        (f"# v3 git bundle\n@object-format=sha256\n{SHA + 'ab' * 12} refs/heads/task\n\n", "long"),
        (f"# v2 git bundle\n{SHA} refs/heads/main\n\n", None),
        (f"# v2 git bundle\n{SHA} refs/heads/task\n{SHA} refs/heads/main\n\n", None),
        (f"# v2 git bundle\n{SHA} refs/heads/task-2\n\n", None),
        (f"# v2 git bundle\n{SHA} refs/heads/task\n", None),
        ("# v2 git bundle\nabcd refs/heads/task\n\n", None),
        ("# v2 git bundle\n\n", None),
        (f"# v9 git bundle\n{SHA} refs/heads/task\n\n", None),
        (f"# v2 git bundle\n-{'c' * MAX_HEADER_BYTES}\n{SHA} refs/heads/task\n\n", None),
    ],
)
def test_the_commit_comes_from_a_header_with_the_task_branch_only(
    tmp_path: Path, header: str, expected: str | None
) -> None:
    path = tmp_path / "b"
    path.write_bytes(header.encode() + b"PACK\x00\xff")
    assert bundle_commit(path) == (SHA + "ab" * 12 if expected == "long" else expected)
