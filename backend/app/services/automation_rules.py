"""Bounded event-driven support automations. No arbitrary code or financial actions."""

from __future__ import annotations

import json

from app.db.models import Agent, AuditLog, AutomationRule, Conversation

EVENTS = {"customer_message", "handoff_requested", "conversation_resolved"}
CONDITION_KEYS = {"priority", "sentiment", "intent_category", "contains_tag"}
PRIORITIES = {"low", "normal", "high", "urgent"}


def validate_rule(event: str, conditions: dict, actions: list[dict]) -> None:
    if event not in EVENTS:
        raise ValueError("Unsupported automation event")
    if not isinstance(conditions, dict) or set(conditions) - CONDITION_KEYS or len(conditions) > 4:
        raise ValueError("Unsupported automation conditions")
    for key, value in conditions.items():
        if not isinstance(value, str) or not value.strip() or len(value) > 80:
            raise ValueError(f"Condition {key} must be a short non-empty string")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 5:
        raise ValueError("Provide between 1 and 5 actions")
    for action in actions:
        if not isinstance(action, dict) or set(action) != {"type", "value"}:
            raise ValueError("Each action must contain only type and value")
        kind, value = action["type"], action["value"]
        if kind == "set_priority" and value in PRIORITIES:
            continue
        if kind == "add_tag" and isinstance(value, str) and value.strip() and len(value) <= 40:
            continue
        if kind == "assign_agent" and isinstance(value, str) and value.strip() and len(value) <= 80:
            continue
        raise ValueError("Actions are limited to set_priority, add_tag, or assign_agent")


def _matches(conversation: Conversation, conditions: dict) -> bool:
    for key, expected in conditions.items():
        if key == "contains_tag":
            try:
                tags = json.loads(conversation.tags or "[]")
            except (TypeError, ValueError):
                tags = []
            if expected not in tags:
                return False
        elif getattr(conversation, key, None) != expected:
            return False
    return True


def run_automations(db, conversation: Conversation, event: str) -> list[str]:
    """Apply matching enabled rules inside the caller's transaction."""
    applied: list[str] = []
    tenant_id = getattr(conversation, "tenant_id", None) or "default"
    rules = (
        db.query(AutomationRule)
        .filter_by(tenant_id=tenant_id, event=event, enabled=True)
        .order_by(AutomationRule.created_at)
        .all()
    )
    for rule in rules:
        try:
            conditions = json.loads(rule.conditions_json or "{}")
            actions = json.loads(rule.actions_json or "[]")
            validate_rule(event, conditions, actions)
        except (ValueError, TypeError):
            # Invalid persisted data is inert; an operator can correct it in the rule editor.
            continue
        if not _matches(conversation, conditions):
            continue
        changed = []
        for action in actions:
            value = action["value"]
            if action["type"] == "set_priority":
                conversation.priority = value
                changed.append("priority")
            elif action["type"] == "add_tag":
                try:
                    tags = json.loads(conversation.tags or "[]")
                except (TypeError, ValueError):
                    tags = []
                if value not in tags:
                    conversation.tags = json.dumps((tags + [value])[:20])
                    changed.append("tag")
            elif action["type"] == "assign_agent":
                exists = db.query(Agent.id).filter_by(tenant_id=tenant_id, username=value).first()
                if exists:
                    conversation.assigned_agent = value
                    changed.append("assignment")
        if changed:
            db.add(AuditLog(
                tenant_id=tenant_id,
                actor_username="Automation",
                action="automation_applied",
                target_username=conversation.session_id,
                details=f"rule={rule.id}; event={event}; changes={','.join(changed)}",
            ))
            applied.append(rule.id)
    return applied
