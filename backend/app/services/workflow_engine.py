"""Declarative If-This-Then-That Workflow & Trigger Engine (zero eval)."""

from __future__ import annotations

import datetime
import json
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.db.models import Conversation, CrmDeal, CrmTask, Message, WorkflowRule
from app.services.webhooks import emit_webhook_event

SUPPORTED_TRIGGERS = (
    "conversation.created",
    "message.inbound",
    "conversation.handoff",
    "conversation.resolved",
    "order.created",
    "sla.warning",
)

SUPPORTED_OPS = ("eq", "neq", "contains", "not_contains", "in", "gt", "gte", "lt", "lte", "exists")


def _to_float(val: Any) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _match_condition(ctx: dict[str, Any], cond: dict[str, Any]) -> bool:
    field = str(cond.get("field") or "").strip()
    op = str(cond.get("op") or "eq").strip().lower()
    expected = cond.get("value")
    actual = ctx.get(field)

    if op == "exists":
        truthy = actual is not None and actual != "" and actual != []
        return truthy if (expected is None or bool(expected)) else not truthy
    if op == "eq":
        return str(actual).lower() == str(expected).lower() if isinstance(expected, str) else actual == expected
    if op == "neq":
        return str(actual).lower() != str(expected).lower() if isinstance(expected, str) else actual != expected
    if op == "contains":
        if isinstance(actual, (list, tuple, set)):
            exp_l = str(expected).lower()
            return any(str(x).lower() == exp_l or exp_l in str(x).lower() for x in actual)
        return str(expected or "").lower() in str(actual or "").lower()
    if op == "not_contains":
        if isinstance(actual, (list, tuple, set)):
            exp_l = str(expected).lower()
            return not any(str(x).lower() == exp_l or exp_l in str(x).lower() for x in actual)
        return str(expected or "").lower() not in str(actual or "").lower()
    if op == "in":
        opts = expected if isinstance(expected, (list, tuple, set)) else [s.strip() for s in str(expected or "").split(",")]
        opts_l = {str(o).lower() for o in opts}
        return str(actual).lower() in opts_l
    if op in ("gt", "gte", "lt", "lte"):
        a_num, e_num = _to_float(actual), _to_float(expected)
        if a_num is None or e_num is None:
            return False
        if op == "gt":
            return a_num > e_num
        if op == "gte":
            return a_num >= e_num
        if op == "lt":
            return a_num < e_num
        return a_num <= e_num
    return False


def matches_rule(ctx: dict[str, Any], conditions: list[dict[str, Any]] | None) -> bool:
    if not conditions:
        return True
    return all(_match_condition(ctx, c) for c in conditions if isinstance(c, dict))


def build_conversation_context(
    conv: Conversation,
    *,
    message_text: str = "",
    customer_ltv: float = 0.0,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        tags = json.loads(conv.tags or "[]")
        if not isinstance(tags, list):
            tags = []
    except Exception:
        tags = []
    ctx: dict[str, Any] = {
        "session_id": conv.session_id,
        "channel": getattr(conv, "channel", "web") or "web",
        "priority": getattr(conv, "priority", "normal") or "normal",
        "intent_category": conv.intent_category or "",
        "sentiment": conv.sentiment or "",
        "language": conv.language or "",
        "tags": tags,
        "assigned_agent": conv.assigned_agent or "",
        "unassigned": not bool(conv.assigned_agent),
        "handoff_active": bool(conv.handoff_active),
        "resolved": bool(conv.resolved),
        "subject": getattr(conv, "subject", None) or "",
        "customer_email": conv.customer_email or "",
        "message_text": message_text or "",
        "customer_ltv": float(customer_ltv or 0.0),
    }
    if extra:
        ctx.update(extra)
    return ctx


def _execute_action(
    db: Session,
    tenant_id: str,
    action: dict[str, Any],
    context: dict[str, Any],
    conversation: Conversation | None,
) -> dict[str, Any]:
    atype = str(action.get("type") or "").strip().lower()
    if atype == "set_priority" and conversation is not None:
        prio = str(action.get("priority") or action.get("value") or "normal").lower()
        if prio in ("low", "normal", "high", "urgent"):
            conversation.priority = prio
            return {"type": atype, "priority": prio}

    if atype == "assign_agent" and conversation is not None:
        agent = str(action.get("agent_username") or action.get("value") or "").strip()
        if agent:
            conversation.assigned_agent = agent
            return {"type": atype, "agent_username": agent}

    if atype == "assign_team" and conversation is not None:
        from app.services.routing import auto_route_conversation

        team_id = str(action.get("team_id") or action.get("value") or "").strip()
        assigned = auto_route_conversation(db, conversation, team_id=team_id)
        return {"type": atype, "team_id": team_id, "assigned_agent": assigned}

    if atype == "add_tags" and conversation is not None:
        raw_tags = action.get("tags")
        if raw_tags is None and action.get("value"):
            raw_val = action.get("value")
            raw_tags = raw_val if isinstance(raw_val, list) else [s.strip() for s in str(raw_val).split(",") if s.strip()]
        new_tags = [str(t).strip() for t in (raw_tags or []) if str(t).strip()]
        try:
            existing = json.loads(conversation.tags or "[]")
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        merged = list(dict.fromkeys([*existing, *new_tags]))[:25]
        conversation.tags = json.dumps(merged)
        return {"type": atype, "tags": merged}

    if atype == "add_internal_note" and conversation is not None:
        note_txt = str(action.get("content") or action.get("value") or "").strip()
        if note_txt:
            db.add(
                Message(
                    conversation_id=conversation.id,
                    sender="agent_internal",
                    content=note_txt[:2000],
                    author_username="workflow:automation",
                    channel=getattr(conversation, "channel", "web") or "web",
                )
            )
            return {"type": atype, "added": True}

    if atype == "create_task":
        title = str(action.get("title") or action.get("value") or "Follow up with customer").strip()[:255]
        due_mins = int(action.get("due_minutes") or 120)
        due_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=max(1, due_mins))
        task = CrmTask(
            tenant_id=tenant_id,
            contact_id=getattr(conversation, "contact_id", None) if conversation else context.get("contact_id"),
            conversation_id=conversation.id if conversation else None,
            title=title,
            notes=str(action.get("notes") or "") or None,
            priority=str(action.get("priority") or "normal"),
            assigned_agent=action.get("assigned_agent") or (conversation.assigned_agent if conversation else None),
            due_at=due_at,
        )
        db.add(task)
        return {"type": atype, "title": title}

    if atype == "create_deal":
        title = str(action.get("title") or action.get("value") or "E-Commerce Retention Opportunity").strip()[:255]
        deal = CrmDeal(
            tenant_id=tenant_id,
            contact_id=getattr(conversation, "contact_id", None) if conversation else context.get("contact_id"),
            conversation_id=conversation.id if conversation else None,
            title=title,
            stage=str(action.get("stage") or "lead"),
            amount=float(action.get("amount") or context.get("order_amount") or 0.0),
            assigned_agent=action.get("assigned_agent") or (conversation.assigned_agent if conversation else None),
            attribution_source="workflow_rule",
        )
        db.add(deal)
        return {"type": atype, "title": title}

    if atype == "dispatch_webhook":
        ev_name = str(action.get("event_type") or action.get("value") or context.get("trigger_event") or "workflow.triggered")
        queued = emit_webhook_event(db, tenant_id, ev_name, dict(context))
        return {"type": atype, "event_type": ev_name, "queued_deliveries": len(queued)}

    return {"type": atype, "skipped": True}


def evaluate_workflows(
    db: Session,
    tenant_id: str,
    trigger_event: str,
    context: dict[str, Any],
    *,
    conversation: Conversation | None = None,
    dry_run: bool = False,
    on_match: Callable[[WorkflowRule, list[dict[str, Any]]], None] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate active WorkflowRules matching `trigger_event` in priority order."""
    rules = (
        db.query(WorkflowRule)
        .filter(
            WorkflowRule.tenant_id == tenant_id,
            WorkflowRule.trigger_event == trigger_event,
            WorkflowRule.is_active == True,  # noqa: E712
        )
        .order_by(WorkflowRule.priority_order.asc(), WorkflowRule.created_at.asc())
        .all()
    )

    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    ctx_with_trig = {**context, "trigger_event": trigger_event}
    results: list[dict[str, Any]] = []

    for rule in rules:
        conds = list(rule.conditions_json or [])
        if not matches_rule(ctx_with_trig, conds):
            continue
        planned_actions = list(rule.actions_json or [])
        executed: list[dict[str, Any]] = []
        if not dry_run:
            for act in planned_actions:
                if isinstance(act, dict):
                    executed.append(_execute_action(db, tenant_id, act, ctx_with_trig, conversation))
            rule.execution_count = int(rule.execution_count or 0) + 1
            rule.last_executed_at = now
        else:
            executed = planned_actions
        if on_match:
            on_match(rule, executed)
        results.append({"rule_id": rule.id, "rule_name": rule.name, "actions": executed})
    return results
