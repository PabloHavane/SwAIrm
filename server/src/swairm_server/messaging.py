"""Team channels and the director's logbook (docs/coordination/messaging.md).

Each manager or director has one team channel, shared with the agents who report to it.
The logbook has one writer, the director, and every agent of the project reads it. What
agents write is stored and delivered as untrusted data, never as instructions, and nothing
changes or deletes it.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from swairm_server.agents import SUPERIORS
from swairm_server.audit import record_event
from swairm_server.auth import Db
from swairm_server.db.models import Agent, Message, ProjectAgent
from swairm_server.direction import seat_of
from swairm_server.management import Refusal
from swairm_server.projects import Permission, ProjectAccess
from swairm_server.task_lifecycle import Actor
from swairm_shared.tools import ReadMessages, SendMessage, WriteLogbook

# Messages in one answer.
MAX_LISTED: Final = 20
# Provisional technical limit per agent, against a runaway writer.
MAX_PER_HOUR: Final = 60

CanReadMessages = Annotated[ProjectAccess, Depends(Permission("messages.read"))]


def _team(db: Session, me: ProjectAgent, which: str) -> uuid.UUID:
    """The channel's owner; an agent reaches the team it leads and the one it is in."""
    if which == "mine":
        seat = seat_of(db, me)
        if seat.agent_role not in SUPERIORS:
            raise Refusal("You lead no team: use team=superior.")
        return seat.chair
    if me.reports_to_id is None:
        raise Refusal("You have no superior: use team=mine, if you lead a team.")
    return me.reports_to_id


def _write(db: Session, me: ProjectAgent, actor: Actor, **values: Any) -> dict[str, Any]:
    """The caller holds the audit chain's lock: the count is exact."""
    recent = db.scalar(
        select(func.count()).where(
            Message.sender_id == me.id,
            Message.created_at > datetime.now(UTC) - timedelta(hours=1),
        )
    )
    if (recent or 0) >= MAX_PER_HOUR:
        raise Refusal("You have written too many messages in the last hour.")
    message = Message(
        project_id=me.project_id, sender_id=me.id, sender_name=me.agent_name, **values
    )
    db.add(message)
    db.flush()
    record_event(
        db,
        actor_type=actor.type,
        actor_id=actor.id,
        actor_name=actor.name,
        action="message.sent",
        target=f"message:{message.id}",
        details={
            "channel": message.channel,
            "team": str(message.team_id) if message.team_id else None,
            "characters": len(message.content),
        },
        project_id=me.project_id,
    )
    return {"message_id": str(message.id)}


def send_message(
    db: Session, me: ProjectAgent, actor: Actor, arguments: SendMessage
) -> dict[str, Any]:
    team = _team(db, me, arguments.team)
    return _write(db, me, actor, channel="team", team_id=team, content=arguments.content)


def write_logbook(
    db: Session, me: ProjectAgent, actor: Actor, arguments: WriteLogbook
) -> dict[str, Any]:
    if seat_of(db, me).agent_role != "director":
        raise Refusal("Only the director writes to the logbook.")
    return _write(db, me, actor, channel="logbook", content=arguments.content)


def _latest(
    db: Session,
    project_id: uuid.UUID,
    channel: str,
    team_id: uuid.UUID | None,
    before: uuid.UUID | None,
) -> list[Message]:
    """Newest first. Ids are UUIDv7, given under the audit chain's lock: in order."""
    query = select(Message).where(Message.project_id == project_id, Message.channel == channel)
    if team_id is not None:
        query = query.where(Message.team_id == team_id)
    if before is not None:
        query = query.where(Message.id < before)
    return list(db.scalars(query.order_by(Message.id.desc()).limit(MAX_LISTED)))


def _operators(db: Session, messages: list[Message]) -> dict[uuid.UUID, str]:
    """The name of each sender's operator."""
    rows = db.execute(
        select(ProjectAgent.id, Agent.operator_name)
        .join(Agent, Agent.id == ProjectAgent.agent_id)
        .where(ProjectAgent.id.in_({message.sender_id for message in messages}))
    )
    return {sender: name for sender, name in rows}


def read_messages(
    db: Session, me: ProjectAgent, actor: Actor, arguments: ReadMessages
) -> dict[str, Any]:
    team = _team(db, me, arguments.team) if arguments.channel == "team" else None
    messages = _latest(db, me.project_id, arguments.channel, team, arguments.before)
    operators = _operators(db, messages)
    return {
        "messages": [
            {
                "message_id": str(message.id),
                # Who wrote it, as the server knows them, whatever the text claims.
                "sender_name": message.sender_name,
                "sender_id": str(message.sender_id),
                "sender_operator": operators[message.sender_id],
                "sender_leads_this_team": message.sender_id == message.team_id,
                "sent_at": message.created_at.isoformat(),
                "written_by_another_agent": {"content": message.content},
            }
            for message in messages
        ]
    }


class MessageInfo(BaseModel):
    id: uuid.UUID
    channel: str
    team_id: uuid.UUID | None
    sender_id: uuid.UUID
    sender_name: str
    sender_operator: str
    created_at: datetime
    # Untrusted text: to show as text only.
    written_by_an_agent: str


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/messages")
    def messages(
        access: CanReadMessages,
        db: Db,
        channel: Annotated[Literal["team", "logbook"], Query()],
        team_id: Annotated[uuid.UUID | None, Query()] = None,
        before: Annotated[uuid.UUID | None, Query()] = None,
    ) -> list[MessageInfo]:
        """The project's members supervise every channel, newest messages first."""
        found = _latest(db, access.project.id, channel, team_id, before)
        operators = _operators(db, found)
        return [
            MessageInfo(
                id=message.id,
                channel=message.channel,
                team_id=message.team_id,
                sender_id=message.sender_id,
                sender_name=message.sender_name,
                sender_operator=operators[message.sender_id],
                created_at=message.created_at,
                written_by_an_agent=message.content,
            )
            for message in found
        ]

    return router
