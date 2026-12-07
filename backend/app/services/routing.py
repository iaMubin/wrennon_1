"""Capacity-aware Team Routing (Round-Robin / Least-Loaded) & Live SLA Engine."""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.agent import get_sla_policy
from app.db.models import Conversation, Team, TeamMember
from app.services.business_hours import is_within_business_hours


def auto_route_conversation(
    db: Session,
    conversation: Conversation,
    team_id: str | None = None,
) -> str | None:
    """Assign an available TeamMember based on Team strategy & active ticket capacity."""
    target_team_id = team_id or conversation.team_id
    if not target_team_id:
        return None

    team = (
        db.query(Team)
        .filter(Team.id == target_team_id, Team.tenant_id == conversation.tenant_id)
        .first()
    )
    if not team:
        return None

    conversation.team_id = team.id
    if team.routing_strategy == "manual":
        return conversation.assigned_agent

    members = (
        db.query(TeamMember)
        .filter(
            TeamMember.team_id == team.id,
            TeamMember.tenant_id == team.tenant_id,
            TeamMember.is_available == True,  # noqa: E712
        )
        .order_by(TeamMember.created_at.asc(), TeamMember.agent_username.asc())
        .all()
    )
    if not members:
        return None

    usernames = [m.agent_username for m in members]
    load_rows = (
        db.query(Conversation.assigned_agent, func.count(Conversation.id))
        .filter(
            Conversation.tenant_id == team.tenant_id,
            Conversation.resolved == False,  # noqa: E712
            Conversation.assigned_agent.in_(usernames),
        )
        .group_by(Conversation.assigned_agent)
        .all()
    )
    load_map = {uname: int(cnt or 0) for uname, cnt in load_rows}
    cap = max(1, int(team.max_concurrent_per_agent or 10))
    eligible = [m for m in members if load_map.get(m.agent_username, 0) < cap]
    if not eligible:
        return None

    chosen_username: str
    if team.routing_strategy == "least_loaded":
        chosen_member = min(eligible, key=lambda m: (load_map.get(m.agent_username, 0), m.agent_username))
        chosen_username = chosen_member.agent_username
    else:
        cursor = int(team.round_robin_cursor or 0) % len(eligible)
        chosen_username = eligible[cursor].agent_username
        team.round_robin_cursor = int(team.round_robin_cursor or 0) + 1

    conversation.assigned_agent = chosen_username
    return chosen_username


def compute_sla_due_at(
    db: Session,
    conversation: Conversation,
    *,
    now: datetime.datetime | None = None,
) -> datetime.datetime | None:
    """Compute SLA deadline from Team override or merchant SLA policy."""
    if conversation.resolved:
        return None

    minutes: int | None = None
    if conversation.team_id:
        team = (
            db.query(Team)
            .filter(Team.id == conversation.team_id, Team.tenant_id == conversation.tenant_id)
            .first()
        )
        if team and team.sla_minutes_override:
            minutes = int(team.sla_minutes_override)

    if minutes is None:
        policy = get_sla_policy(db, tenant_id=conversation.tenant_id)
        priority = conversation.priority or "normal"
        minutes = int(policy.get(priority, 240))

    base = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    _ = is_within_business_hours(db)
    return base + datetime.timedelta(minutes=max(1, minutes))


def apply_sla_deadline(db: Session, conversation: Conversation) -> datetime.datetime | None:
    if conversation.resolved:
        conversation.sla_due_at = None
        return None
    if conversation.sla_due_at is None:
        conversation.sla_due_at = compute_sla_due_at(db, conversation)
    return conversation.sla_due_at


def sweep_sla_breaches(
    db: Session,
    tenant_id: str,
    *,
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Detect overdue unresolved tickets, mark breached, escalate priority & run sla.warning rules."""
    from app.services.webhooks import emit_webhook_event
    from app.services.workflow_engine import build_conversation_context, evaluate_workflows

    ts = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    overdue = (
        db.query(Conversation)
        .filter(
            Conversation.tenant_id == tenant_id,
            Conversation.resolved == False,  # noqa: E712
            Conversation.sla_due_at.isnot(None),
            Conversation.sla_due_at <= ts,
            Conversation.sla_breached_at.is_(None),
        )
        .order_by(Conversation.sla_due_at.asc())
        .limit(100)
        .all()
    )

    breached: list[dict[str, Any]] = []
    for conv in overdue:
        conv.sla_breached_at = ts
        if (conv.priority or "normal") in ("low", "normal"):
            conv.priority = "high"
        ctx = build_conversation_context(conv, extra={"sla_breached": True})
        evaluate_workflows(db, tenant_id, "sla.warning", ctx, conversation=conv)
        emit_webhook_event(
            db,
            tenant_id,
            "sla.breached",
            {
                "conversation_id": conv.id,
                "session_id": conv.session_id,
                "short_id": conv.short_id,
                "channel": conv.channel,
                "priority": conv.priority,
                "assigned_agent": conv.assigned_agent,
                "sla_due_at": conv.sla_due_at.isoformat() if conv.sla_due_at else None,
            },
        )
        breached.append({"session_id": conv.session_id, "short_id": conv.short_id, "priority": conv.priority})
    return breached
