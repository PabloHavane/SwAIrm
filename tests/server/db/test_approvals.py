"""Human approvals, end to end: an agent asks, the right human decides (issue #30)."""

import json
import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from httpx2 import Response
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from swairm_server.audit import lock_chain
from swairm_server.db.models import (
    Approval,
    AuditEvent,
    Membership,
    Project,
    ProjectAgent,
    Task,
    TaskDependency,
)
from swairm_shared.protocol import MCP_AGENT_HEADER, MCP_PATH
from tests.server.db.test_agents import World, make_world
from tests.server.db.test_bundles import COMMIT
from tests.server.db.test_projects import _add

pytestmark = pytest.mark.db

PLAN = {
    "summary": "Two steps",
    "tasks": [
        {"key": "model", "title": "Model", "description": "Write the model"},
        {"key": "api", "title": "API", "description": "Write the API", "depends_on": ["model"]},
    ],
}


@pytest.fixture
def world(server_url: str) -> Iterator[World]:
    with make_world(server_url) as world:
        yield world


def _tool(world: World, who: str, member: str, tool: str, **arguments: Any) -> tuple[bool, Any]:
    """Call a tool as ``who``'s agent; whether it succeeded, and its answer."""
    world.api.client.cookies.clear()
    response = world.api.client.post(
        MCP_PATH,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Authorization": f"Bearer {world.tokens[who]}",
            "Accept": "application/json, text/event-stream",
            MCP_AGENT_HEADER: member,
        },
    )
    assert response.status_code == 200
    result = response.json()["result"]
    text = result["content"][0]["text"]
    return (False, text) if result["isError"] else (True, json.loads(text))


def _ask(world: World, who: str, member: str, tool: str, **arguments: Any) -> str:
    done, answer = _tool(world, who, member, tool, **arguments)
    assert done, answer
    return str(answer["approval_id"])


def _decide(world: World, who: str, approval: str, decision: str, **body: Any) -> Response:
    if decision == "reject":
        body.setdefault("comment", "No")
    url = f"/api/projects/{world.project}/approvals/{approval}/decision"
    return world.api.call(world.users[who], "POST", url, {"decision": decision, **body})


def _shown(world: World, approval: str) -> Any:
    """The changes of a reorganization, as a human reads them before deciding."""
    url = f"/api/projects/{world.project}/approvals/{approval}"
    return world.api.call(world.users["ada"], "GET", url).json()["placements"]


def _row(engine: Engine, approval: str) -> Approval:
    with Session(engine) as db:
        row = db.get_one(Approval, uuid.UUID(approval))
        db.expunge(row)
        return row


def _tasks(engine: Engine) -> list[Task]:
    with Session(engine) as db:
        tasks = list(db.scalars(select(Task).order_by(Task.created_at, Task.id)))
        db.expunge_all()
        return tasks


def _expire(engine: Engine) -> None:
    """The approval timeout passes."""
    with Session(engine) as db, db.begin():
        db.execute(
            update(Approval).values(requested_at=Approval.requested_at - timedelta(hours=25))
        )


def _deliverable(
    world: World, engine: Engine, manager: str, author: str, parent: str | None = None
) -> str:
    with Session(engine) as db, db.begin():
        task = Task(
            project_id=uuid.UUID(world.project),
            title="t",
            description="d",
            status="in_review",
            manager_id=uuid.UUID(manager),
            assignee_id=uuid.UUID(author),
            assignee_name="worker",
            deliverable_ref=COMMIT,
            parent_task_id=uuid.UUID(parent) if parent else None,
        )
        db.add(task)
        db.flush()
        return str(task.id)


# --- Plan ----------------------------------------------------------------------------


def test_an_approved_plan_creates_its_tasks(world: World, engine: Engine) -> None:
    director = world.director()
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    # No decision means no action.
    assert _tasks(engine) == []
    assert "already waiting" in _tool(world, "ada", director, "propose_plan", **PLAN)[1]

    answer = _decide(world, "ada", approval, "approve")
    assert answer.status_code == 200
    assert (answer.json()["decision"], answer.json()["decided_by_name"]) == ("approved", "ada")
    model, api = sorted(_tasks(engine), key=lambda task: task.title, reverse=True)
    assert (model.title, model.status, str(model.manager_id)) == ("Model", "ready", director)
    assert (api.title, api.status, str(api.manager_id)) == ("API", "created", director)
    with Session(engine) as db:
        dependency = db.scalars(select(TaskDependency)).one()
        assert (dependency.task_id, dependency.depends_on_task_id) == (api.id, model.id)
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == "approval.approved")).one()
        assert (event.actor_type, event.actor_name) == ("operator", "ada")
        assert event.details is not None
        assert event.details["basis"] == "director_operator"
    # Final: deciding again creates nothing more.
    assert _decide(world, "ada", approval, "approve").status_code == 409
    assert _decide(world, "ada", approval, "reject").status_code == 409
    assert len(_tasks(engine)) == 2


def test_a_rejected_plan_creates_nothing_and_says_why(world: World, engine: Engine) -> None:
    director = world.director()
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    url = f"/api/projects/{world.project}/approvals/{approval}/decision"
    ada = world.users["ada"]
    assert world.api.call(ada, "POST", url, {"decision": "reject"}).status_code == 422
    assert _decide(world, "ada", approval, "reject", comment="Too big").status_code == 200
    assert _tasks(engine) == []
    _, team = _tool(world, "ada", director, "get_team")
    assert team["my_requests"][0]["decision"] == "rejected"
    assert team["my_requests"][0]["written_by_an_operator"] == {"comment": "Too big"}
    # A new plan may follow.
    _ask(world, "ada", director, "propose_plan", **PLAN)


def test_who_decides_on_a_plan(world: World, engine: Engine) -> None:
    """The director's operator, another owner at once, a maintainer after the timeout."""
    director = world.director()
    bob = world.api.user("bob")
    world.users["bob"] = bob
    assert _add(world.api, world.users["ada"], world.project, bob, "owner").status_code == 201
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    for who, code in (("sam", 404), ("oda", 403), ("dan", 403), ("mia", 403)):
        for decision in ("approve", "reject"):
            assert _decide(world, who, approval, decision).status_code == code
    assert _row(engine, approval).decision == "pending"
    assert _decide(world, "bob", approval, "approve").status_code == 200

    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    _expire(engine)
    # The timeout approves nothing by itself, and gives no right to other roles.
    assert _row(engine, approval).decision == "pending"
    for who in ("oda", "dan"):
        assert _decide(world, who, approval, "approve").status_code == 403
    assert _decide(world, "mia", approval, "approve").status_code == 200
    with Session(engine) as db:
        details = db.scalars(
            select(AuditEvent.details)
            .where(AuditEvent.action == "approval.approved")
            .order_by(AuditEvent.id)
        ).all()
    assert [d["basis"] for d in details if d] == ["owner", "takeover_after_timeout"]


def test_a_plan_of_a_former_director_is_not_executed(world: World, engine: Engine) -> None:
    director = world.director()
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    assert world.place("ada", director, "worker") == 200
    assert _decide(world, "ada", approval, "approve").status_code == 409
    assert (_tasks(engine), _row(engine, approval).decision) == ([], "pending")
    assert _decide(world, "ada", approval, "reject").status_code == 200


def test_nothing_is_approved_in_a_project_on_standby(world: World, engine: Engine) -> None:
    director = world.director()
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    with Session(engine) as db, db.begin():
        db.execute(update(Project).values(status="standby"))
    assert _decide(world, "ada", approval, "approve").status_code == 409
    assert _decide(world, "ada", approval, "reject").status_code == 200


def test_requests_need_the_agents_role_and_its_operators_right(world: World) -> None:
    director = world.director()
    manager = world.manager("dan", "manager-1", director)
    worker = world.attach("dan", "worker-1")
    assert world.place("ada", worker, "worker", manager) == 200
    change = {"project_agent_id": worker, "agent_role": "worker", "reports_to": manager}
    # Dan is a developer: his manager's agent asks for nothing he could not decide.
    for tool, arguments in (
        ("propose_plan", PLAN),
        ("propose_reorganization", {"justification": "j", "changes": [change]}),
        ("request_approval", {"kind": "merge_main", "justification": "j", "commit_sha": COMMIT}),
    ):
        assert _tool(world, "dan", manager, tool, **arguments)[0] is False


def test_a_director_whose_operator_lost_the_right_asks_for_nothing(
    world: World, engine: Engine
) -> None:
    director = world.director()
    plan = _ask(world, "ada", director, "propose_plan", **PLAN)
    with Session(engine) as db, db.begin():
        db.execute(
            update(Membership)
            .where(Membership.operator_id == uuid.UUID(world.users["ada"].id))
            .values(role="developer")
        )
    merge = {"kind": "merge_main", "justification": "j", "commit_sha": COMMIT}
    assert _tool(world, "ada", director, "propose_plan", **PLAN)[0] is False
    assert "operator" in _tool(world, "ada", director, "request_approval", **merge)[1]
    # Nor is what it asked before executed.
    _expire(engine)
    assert _decide(world, "mia", plan, "approve").status_code == 409
    assert _tasks(engine) == []


def test_one_request_of_a_kind_waits_per_project(world: World) -> None:
    director = world.director()
    worker = world.attach("ada", "worker-1")
    change = {"project_agent_id": worker, "agent_role": "worker", "reports_to": director}
    for tool, arguments in (
        ("propose_reorganization", {"justification": "j", "changes": [change]}),
        ("request_approval", {"kind": "merge_main", "justification": "j", "commit_sha": COMMIT}),
    ):
        _ask(world, "ada", director, tool, **arguments)
        assert "already waiting" in _tool(world, "ada", director, tool, **arguments)[1]


# --- Reorganization ------------------------------------------------------------------


def test_a_promotion_needs_a_human_and_the_operators_own_consent(
    world: World, engine: Engine
) -> None:
    director = world.director()
    lead, other = world.attach("dan", "lead"), world.attach("mia", "other")
    for member in (lead, other):
        assert world.place("ada", member, "worker", director) == 200
    done, answer = _tool(
        world,
        "ada",
        director,
        "propose_reorganization",
        justification="Split the team",
        changes=[
            {"project_agent_id": lead, "agent_role": "manager", "reports_to": director},
            {"project_agent_id": other, "agent_role": "worker", "reports_to": lead},
        ],
    )
    assert done
    assert answer["waiting_for_their_operators_consent"] == [lead]
    approval = answer["approval_id"]

    def places() -> list[tuple[str, str]]:
        with Session(engine) as db:
            rows = [db.get_one(ProjectAgent, uuid.UUID(member)) for member in (lead, other)]
            return [(row.agent_role, str(row.reports_to_id)) for row in rows]

    shown = _shown(world, approval)
    assert [(p["agent_name"], p["operator_name"]) for p in shown] == [
        ("lead", "dan"),
        ("other", "mia"),
    ]
    assert shown[1]["current"] == {
        "agent_role": "worker",
        "superior_id": director,
        "superior_name": "director",
        "superior_operator": "ada",
        "domain": None,
    }
    assert shown[1]["new"] == {
        "agent_role": "worker",
        "superior_id": lead,
        "superior_name": "lead",
        "superior_operator": "dan",
        "domain": None,
    }
    before = places()
    # The approver, even the lead owner, never consents for Dan.
    assert _decide(world, "ada", approval, "approve", placements=shown).status_code == 409
    assert world.consent("ada", lead) == 403
    assert (places(), _row(engine, approval).decision) == (before, "pending")
    assert world.consent("dan", lead) == 200
    assert _decide(world, "dan", approval, "approve", placements=shown).status_code == 403
    assert _decide(world, "mia", approval, "approve", placements=shown).status_code == 200
    assert places() == [("manager", director), ("worker", lead)]
    # The chart moves on: what it shows now is not what was approved.
    assert _shown(world, approval) is None


def test_a_reorganization_is_approved_as_it_was_shown(world: World, engine: Engine) -> None:
    director = world.director()
    lead, member = world.manager("mia", "lead", director), world.attach("mia", "member")
    assert world.place("ada", member, "worker", lead) == 200
    change = {"project_agent_id": member, "agent_role": "worker", "reports_to": lead}
    change["domain"] = "api"
    approval = _ask(
        world, "ada", director, "propose_reorganization", justification="j", changes=[change]
    )
    shown = _shown(world, approval)
    assert (shown[0]["current"]["domain"], shown[0]["new"]["domain"]) == (None, "api")
    assert world.place("ada", member, "worker", director) == 200
    for stale in ({}, {"placements": shown}):
        refused = _decide(world, "ada", approval, "approve", **stale)
        assert (refused.status_code, "read it again" in refused.json()["detail"]) == (409, True)
    assert _row(engine, approval).decision == "pending"
    again = _shown(world, approval)
    assert again[0]["current"]["superior_name"] == "director"
    assert _decide(world, "ada", approval, "approve", placements=again).status_code == 200


def test_the_limit_on_waiting_reorganizations_is_per_agent(world: World) -> None:
    director = world.director()
    lead, member = world.manager("mia", "lead", director), world.attach("mia", "member")
    assert world.place("ada", member, "worker", lead) == 200
    change = {"project_agent_id": member, "agent_role": "worker", "reports_to": lead}
    for who, agent in (("ada", director), ("mia", lead)):
        _ask(world, who, agent, "propose_reorganization", justification="j", changes=[change])


def test_a_refused_change_undoes_the_whole_reorganization(world: World, engine: Engine) -> None:
    director = world.director()
    first, second = world.attach("ada", "first"), world.attach("dan", "second")
    assert world.consent("ada", first) == 200
    approval = _ask(
        world,
        "ada",
        director,
        "propose_reorganization",
        justification="j",
        changes=[
            {"project_agent_id": first, "agent_role": "manager", "reports_to": director},
            {"project_agent_id": second, "agent_role": "manager", "reports_to": director},
        ],
    )
    refused = _decide(world, "ada", approval, "approve", placements=_shown(world, approval))
    assert refused.status_code == 409
    with Session(engine) as db:
        assert db.get_one(ProjectAgent, uuid.UUID(first)).agent_role == "worker"
        placed = select(func.count()).where(
            AuditEvent.action == "agent.placed", AuditEvent.target == f"project_agent:{first}"
        )
        assert db.scalar(placed) == 0


@pytest.mark.parametrize("lost", ["requester_demoted", "agent_moved"])
def test_a_reorganization_that_left_its_requesters_reach_is_not_executed(
    world: World, engine: Engine, lost: str
) -> None:
    director = world.director()
    mine, theirs = world.manager("mia", "mine", director), world.manager("ada", "theirs", director)
    member = world.attach("mia", "member")
    assert world.place("ada", member, "worker", mine) == 200
    change = {"project_agent_id": member, "agent_role": "worker", "reports_to": mine}
    change["domain"] = "api"
    approval = _ask(
        world, "mia", mine, "propose_reorganization", justification="j", changes=[change]
    )
    assert world.place("ada", member, "worker", theirs) == 200
    if lost == "requester_demoted":
        assert world.place("ada", mine, "worker", director) == 200
    refused = _decide(world, "ada", approval, "approve", placements=_shown(world, approval))
    assert refused.status_code == 409
    assert "read it again" not in refused.json()["detail"]
    with Session(engine) as db:
        row = db.get_one(ProjectAgent, uuid.UUID(member))
        assert (str(row.reports_to_id), row.domain) == (theirs, None)
    assert _decide(world, "ada", approval, "reject").status_code == 200


def test_a_manager_proposes_for_its_own_team_only(world: World) -> None:
    director = world.director()
    mine, theirs = world.manager("mia", "mine", director), world.manager("ada", "theirs", director)
    member, stranger = world.attach("mia", "member"), world.attach("ada", "stranger")
    assert world.place("ada", member, "worker", mine) == 200
    assert world.place("ada", stranger, "worker", theirs) == 200

    def propose(agent: str, boss: str) -> bool:
        change = {"project_agent_id": agent, "agent_role": "worker", "reports_to": boss}
        return _tool(
            world, "mia", mine, "propose_reorganization", justification="j", changes=[change]
        )[0]

    for agent, boss in (
        (stranger, mine),
        (member, theirs),
        (mine, mine),
        (director, mine),
        (str(uuid.uuid4()), mine),
    ):
        assert propose(agent, boss) is False
    assert propose(member, mine) is True


# --- Sensitive work ------------------------------------------------------------------


@pytest.fixture
def team(world: World) -> tuple[str, str]:
    """Mia's manager reviews the work of Mia's worker... and Dan's."""
    manager = world.manager("mia", "manager-1", world.director())
    worker = world.attach("mia", "worker-1")
    assert world.place("ada", worker, "worker", manager) == 200
    return manager, worker


def test_accepted_work_is_done_once_a_human_approves_that_commit(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, worker = team
    task = _deliverable(world, engine, manager, worker)
    approval = _ask(world, "mia", manager, "review_deliverable", task_id=task, decision="accept")
    for who in ("dan", "oda"):
        assert _decide(world, who, approval, "approve", commit_sha=COMMIT).status_code == 403
    # The human names the commit they saw.
    assert _decide(world, "ada", approval, "approve").status_code == 409
    assert _decide(world, "ada", approval, "approve", commit_sha="a" * 40).status_code == 409
    # Not one's own agent's work, while someone else can.
    assert _decide(world, "mia", approval, "approve", commit_sha=COMMIT).status_code == 403
    assert _tasks(engine)[0].status == "awaiting_approval"
    assert _decide(world, "ada", approval, "approve", commit_sha=COMMIT).status_code == 200
    assert _tasks(engine)[0].status == "done"


def test_the_only_approver_may_approve_their_own_agents_work(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, _ = team
    worker = world.attach("ada", "worker-2")
    assert world.place("ada", worker, "worker", manager) == 200
    task = _deliverable(world, engine, manager, worker)
    approval = _ask(world, "mia", manager, "review_deliverable", task_id=task, decision="accept")
    assert _decide(world, "ada", approval, "approve", commit_sha=COMMIT).status_code == 403
    with Session(engine) as db, db.begin():
        db.execute(
            update(Membership)
            .where(Membership.operator_id == uuid.UUID(world.users["mia"].id))
            .values(role="developer")
        )
    assert _decide(world, "ada", approval, "approve", commit_sha=COMMIT).status_code == 200


def test_rejected_work_goes_back_with_the_humans_comment(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, worker = team
    task = _deliverable(world, engine, manager, worker)
    approval = _ask(
        world,
        "mia",
        manager,
        "request_approval",
        kind="sensitive_action",
        task_id=task,
        justification="Touches the login",
    )
    assert _row(engine, approval).matched_rules == ["S7", "flag"]
    # Refusing one's own agent's work is always possible.
    answer = _decide(world, "mia", approval, "reject", commit_sha=COMMIT, comment="Split it")
    assert answer.status_code == 200
    row = _tasks(engine)[0]
    assert (row.status, row.feedback, row.failure_count) == ("ready", "Split it", 1)
    assert row.requires_human_approval is True


def test_an_approval_is_void_once_the_task_moved_or_has_another_commit(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, worker = team
    task = _deliverable(world, engine, manager, worker)
    approval = _ask(world, "mia", manager, "review_deliverable", task_id=task, decision="accept")
    for values in ({"deliverable_ref": "b" * 40}, {"status": "cancelled"}):
        with Session(engine) as db, db.begin():
            db.execute(update(Task).values(**values))
        assert _decide(world, "ada", approval, "approve", commit_sha=COMMIT).status_code == 409
    assert _decide(world, "ada", approval, "reject", commit_sha=COMMIT).status_code == 200
    assert _tasks(engine)[0].status == "cancelled"


def test_the_approver_sees_the_split_tasks_it_would_finish(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, worker = team
    top = _deliverable(world, engine, manager, worker)
    middle = _deliverable(world, engine, manager, worker, top)
    with Session(engine) as db, db.begin():
        db.execute(update(Task).values(status="ready", assignee_id=None, assignee_name=None))
    first, last = (_deliverable(world, engine, manager, worker, middle) for _ in range(2))

    def ask(task: str) -> tuple[str, list[str]]:
        approval = _ask(
            world, "mia", manager, "review_deliverable", task_id=task, decision="accept"
        )
        url = f"/api/projects/{world.project}/approvals/{approval}"
        shown = world.api.call(world.users["ada"], "GET", url).json()
        # No repository is connected: the page must not announce a merge.
        assert shown["approving_merges"] is False
        return approval, shown["also_finishes"]

    approval, finishes = ask(first)
    assert finishes == []
    assert _decide(world, "ada", approval, "approve", commit_sha=COMMIT).status_code == 200
    approval, finishes = ask(last)
    assert finishes == [middle, top]
    # The human confirms what they were shown.
    for shown in ([], [middle]):
        answer = _decide(world, "ada", approval, "approve", commit_sha=COMMIT, also_finishes=shown)
        assert answer.status_code == 409
    answer = _decide(world, "ada", approval, "approve", commit_sha=COMMIT, also_finishes=finishes)
    assert answer.status_code == 200
    assert {task.status for task in _tasks(engine)} == {"done"}


def test_splitting_a_sensitive_task_keeps_it_sensitive(
    world: World, engine: Engine, team: tuple[str, str]
) -> None:
    manager, worker = team
    task = _deliverable(world, engine, manager, worker)
    approval = _ask(world, "mia", manager, "review_deliverable", task_id=task, decision="accept")
    assert _decide(world, "ada", approval, "reject", commit_sha=COMMIT).status_code == 200
    done, answer = _tool(
        world,
        "mia",
        manager,
        "create_subtask",
        parent_task_id=task,
        title="Part",
        description="d",
    )
    assert done, answer
    assert [t.requires_human_approval for t in _tasks(engine)] == [True, True]


# --- Merge into main, reading, races -------------------------------------------------


def test_a_merge_into_main_is_only_recorded(world: World, engine: Engine) -> None:
    director = world.director()
    approval = _ask(
        world,
        "ada",
        director,
        "request_approval",
        kind="merge_main",
        commit_sha=COMMIT,
        justification="Gate passed",
    )
    assert _decide(world, "dan", approval, "approve", commit_sha=COMMIT).status_code == 403
    assert _decide(world, "mia", approval, "approve", commit_sha=COMMIT).status_code == 200
    assert _row(engine, approval).decided_by_name == "mia"


def test_reading_requests(world: World) -> None:
    director = world.director()
    approval = _ask(world, "ada", director, "propose_plan", **PLAN)
    base = f"/api/projects/{world.project}/approvals"

    def get(who: str, url: str) -> Response:
        return world.api.call(world.users[who], "GET", url)

    assert get("sam", base).status_code == 404
    assert get("oda", f"{base}?decision=all").status_code == 422
    assert get("oda", f"{base}/{uuid.uuid4()}").status_code == 404
    reasons = {
        who: get(who, base).json()[0]["you_may_not_approve"] for who in ("ada", "mia", "oda")
    }
    assert reasons["ada"] is None
    assert reasons["mia"]
    assert reasons["oda"]
    detail = get("oda", f"{base}/{approval}").json()
    assert detail["takeover_at"] > detail["requested_at"]
    assert detail["written_by_an_agent"]["justification"] == "Two steps"
    assert [t["key"] for t in detail["written_by_an_agent"]["payload"]["tasks"]] == ["model", "api"]
    assert get("oda", f"{base}?decision=approved").json() == []


def test_another_projects_request_is_not_found(world: World) -> None:
    approval = _ask(world, "ada", world.director(), "propose_plan", **PLAN)
    other = world.api.call(
        world.users["sam"],
        "POST",
        "/api/projects",
        {"name": "n", "objective": "o", "workspace_ref": "w"},
    ).json()["id"]
    url = f"/api/projects/{other}/approvals/{approval}"
    assert world.api.call(world.users["sam"], "GET", url).status_code == 404
    decision = {"decision": "approve"}
    answer = world.api.call(world.users["sam"], "POST", f"{url}/decision", decision)
    assert answer.status_code == 404


def test_a_right_lost_while_waiting_for_the_lock_is_refused(world: World, engine: Engine) -> None:
    approval = _ask(world, "ada", world.director(), "propose_plan", **PLAN)
    _expire(engine)
    codes: list[int] = []
    with Session(engine) as db, db.begin():
        lock_chain(db)
        waiting = threading.Thread(
            target=lambda: codes.append(_decide(world, "mia", approval, "approve").status_code)
        )
        waiting.start()
        waiting.join(1)
        assert waiting.is_alive()
        db.execute(
            update(Membership)
            .where(Membership.operator_id == uuid.UUID(world.users["mia"].id))
            .values(role="developer")
        )
    waiting.join(10)
    assert codes == [403]
    assert _tasks(engine) == []
