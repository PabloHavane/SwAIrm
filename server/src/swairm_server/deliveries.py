"""Where each task's work stands, from the bundle to the integration branch (docs/hosting/forge.md).

A ``delivery`` row follows the last work received for a task of a project connected to a
forge. This module changes it from the tools and the humans' routes, in their transaction
and under the audit chain's lock, without any network call. ``connector`` does the rest in
the background: it checks the work, sends it, and merges what was accepted.

Without a connected repository there is no delivery: nothing is analysed, so a human
decides on all accepted work (rule S7).
"""

import unicodedata
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from swairm_server.audit import record_event
from swairm_server.auth import Db
from swairm_server.db.models import (
    Agent,
    Delivery,
    ForgeRepository,
    Membership,
    Project,
    ProjectAgent,
    Task,
)
from swairm_server.projects import Permission, ProjectAccess, lock_access
from swairm_server.repository import TARGET_BRANCH
from swairm_server.task_lifecycle import SYSTEM, Actor, transition

# The forge refuses these from SwAIrm's identity: a human applies them (ADR 0003).
HUMAN_APPLIES: Final = "S1"
MAX_PATTERNS: Final = 50
MAX_PATTERN_CHARS: Final = 200
# One page of a patch for an agent: the answer fits the bridge's limit once encoded.
PAGE_CHARS: Final = 20_000

CanRead = Annotated[ProjectAccess, Depends(Permission("deliverables.read"))]
CanSetPatterns = Annotated[ProjectAccess, Depends(Permission("project.set_patterns"))]


class NotReady(Exception):
    """The work cannot be reviewed or merged now; the message is the server's."""


def repository_of(db: Session, project_id: uuid.UUID) -> ForgeRepository | None:
    return db.get(ForgeRepository, project_id)


def received(db: Session, task: Task, commit: str, final: bool) -> None:
    """New work arrived for a task: it is to be checked before anything else."""
    if repository_of(db, task.project_id) is None:
        return
    delivery = db.get(Delivery, task.id, with_for_update=True, populate_existing=True)
    if delivery is None:
        delivery = Delivery(task_id=task.id, project_id=task.project_id, commit_sha=commit)
        db.add(delivery)
    delivery.commit_sha, delivery.final, delivery.status = commit, final, "received"
    delivery.matched_rules, delivery.analysis, delivery.patch = [], None, None
    delivery.accepted_by_id = delivery.accepted_at = delivery.detail = None
    retry_now(delivery)
    db.flush()


def retry_now(delivery: Delivery) -> None:
    delivery.error_count, delivery.next_try_at = 0, datetime.now(UTC)


def _reviewed(db: Session, task: Task) -> Delivery | None:
    """The checked delivery of this very work; None without a connected repository."""
    if repository_of(db, task.project_id) is None:
        return None
    delivery = db.get(Delivery, task.id, with_for_update=True, populate_existing=True)
    if delivery is None or delivery.commit_sha != task.deliverable_ref or not delivery.final:
        raise NotReady("The server did not check this work: return it to your team.")
    if delivery.status == "refused":
        raise NotReady("The server refused this work: return it to your team.")
    if delivery.status in ("received", "sending"):
        raise NotReady(
            "The server is still checking this work and sending it to the forge."
            " You are woken when it is ready: call wait_for_events."
        )
    return delivery


def _same_operator(db: Session, me: ProjectAgent, task: Task) -> bool:
    """Whether the author's own operator runs the reviewer, in a project with others: the
    review is then no second look (ADR 0006)."""
    operators = db.scalars(
        select(Agent.operator_id)
        .join(ProjectAgent, ProjectAgent.agent_id == Agent.id)
        .where(ProjectAgent.id.in_((me.id, task.assignee_id)))
        .distinct()
    ).all()
    members = db.scalar(select(func.count()).where(Membership.project_id == task.project_id))
    return len(operators) < 2 and (members or 0) > 1


def judge(db: Session, me: ProjectAgent, task: Task) -> tuple[list[str], dict[str, Any]]:
    """The rules that make this work sensitive if ``me`` accepts it, and the analysis to
    show. An empty list: it may be merged without a human."""
    delivery = _reviewed(db, task)
    if delivery is None:
        return ["S7"], {"analysed": False}
    rules = list(delivery.matched_rules)
    analysis = dict(delivery.analysis or {"analysed": False})
    if task.requires_human_approval:
        analysis["held_before"] = True
        rules.append("flag")
    elif _same_operator(db, me, task):
        analysis["same_operator_review"] = True
        rules.append("flag")
    return rules, analysis


def merges(db: Session, project_id: uuid.UUID, rules: Collection[str]) -> bool:
    """Whether accepting work that matches ``rules`` leads to a merge by the server."""
    return HUMAN_APPLIES not in rules and repository_of(db, project_id) is not None


def accepted(
    db: Session, task: Task, by: uuid.UUID, actor: Actor, reason: str = "accepted"
) -> None:
    """The work is accepted, by the reviewer alone or by a human after it: merge it. ``by``
    is the reviewer: its emergency stop takes the merge back (ADR 0006)."""
    delivery = _reviewed(db, task)
    if delivery is None or HUMAN_APPLIES in delivery.matched_rules:
        # Nothing the server may merge: a human approved, and applies it themselves.
        transition(db, task, "done", actor, reason)
        return
    transition(db, task, "merging", actor, reason)
    delivery.status = "merging"
    delivery.accepted_by_id, delivery.accepted_at = by, datetime.now(UTC)
    retry_now(delivery)
    db.flush()


def stop_merges(db: Session, reviewers: Collection[uuid.UUID]) -> None:
    """The reviewers were stopped: what they accepted and is not merged yet waits for a
    review again."""
    deliveries = db.scalars(
        select(Delivery)
        .where(Delivery.accepted_by_id.in_(reviewers), Delivery.status == "merging")
        .order_by(Delivery.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    for delivery in deliveries:
        delivery.status, delivery.accepted_by_id, delivery.accepted_at = "checked", None, None
        db.flush()
        task = db.get_one(Task, delivery.task_id, with_for_update=True, populate_existing=True)
        if task.status == "merging":
            transition(db, task, "in_review", SYSTEM, "reviewer_stopped")


def read_page(db: Session, task: Task, page: int) -> dict[str, Any]:
    """One page of what the work changes, for its reviewer."""
    delivery = _reviewed(db, task)
    if delivery is None:
        raise NotReady("This project has no connected repository: the server cannot show work.")
    text = (delivery.patch or b"").decode("utf-8", "replace")
    pages = max(1, -(-len(text) // PAGE_CHARS))
    if page > pages:
        raise NotReady(f"This work has {pages} pages.")
    return {
        "task_id": str(task.id),
        "commit": delivery.commit_sha,
        "matched_rules": delivery.matched_rules,
        "too_large_to_show": delivery.patch is None,
        "page": page,
        "pages": pages,
        "written_by_another_agent": {
            # The paths are the agent's too.
            "analysis": delivery.analysis,
            "patch": text[(page - 1) * PAGE_CHARS : page * PAGE_CHARS],
        },
    }


# --- Humans --------------------------------------------------------------------------


class ForgeInfo(BaseModel):
    """The repository the instance's administrator connected, if any."""

    forge: str | None
    repository: str | None
    target_branch: str | None
    requires_checks: bool | None
    sensitive_patterns: list[str]


class Patterns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patterns: list[Annotated[str, Field(min_length=1, max_length=MAX_PATTERN_CHARS)]] = Field(
        max_length=MAX_PATTERNS
    )


def _forge_info(db: Session, project: Project) -> ForgeInfo:
    link = repository_of(db, project.id)
    return ForgeInfo(
        forge=link.forge if link else None,
        repository=link.repository if link else None,
        target_branch=TARGET_BRANCH if link else None,
        requires_checks=link.requires_checks if link else None,
        sensitive_patterns=project.sensitive_patterns,
    )


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/forge")
    def forge(access: CanRead, db: Db) -> ForgeInfo:
        return _forge_info(db, access.project)

    @router.put("/api/projects/{project_id}/sensitive-patterns")
    def set_patterns(body: Patterns, access: CanSetPatterns, db: Db) -> ForgeInfo:
        """The project's own sensitive paths (S6). They add to the default rules, which no
        setting narrows."""
        access = lock_access(db, access)
        for pattern in body.patterns:
            if any(unicodedata.category(c).startswith("C") for c in pattern):
                raise HTTPException(status_code=422, detail="A pattern is printable text.")
        access.project.sensitive_patterns = list(dict.fromkeys(body.patterns))
        db.flush()
        record_event(
            db,
            actor_type="operator",
            actor_id=access.operator_id,
            actor_name=access.operator_name,
            action="project.sensitive_patterns_set",
            target=f"project:{access.project.id}",
            details={"patterns": access.project.sensitive_patterns},
            project_id=access.project.id,
        )
        return _forge_info(db, access.project)

    @router.get("/api/projects/{project_id}/tasks/{task_id}/patch")
    def patch(
        task_id: uuid.UUID,
        access: CanRead,
        db: Db,
        commit: Annotated[str, Query(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")],
    ) -> Response:
        """What a task's work changes, at this very commit. Written by an agent: served as
        a plain text file, never to be interpreted."""
        delivery = db.get(Delivery, task_id)
        if (
            delivery is None
            or delivery.project_id != access.project.id
            or delivery.commit_sha != commit
            or delivery.patch is None
        ):
            raise HTTPException(status_code=404, detail="No such work.")
        return Response(
            delivery.patch,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{commit[:12]}.patch"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    return router
