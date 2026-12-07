"""Manager-controlled support workflow rules."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.auth.access import require_permission
from app.db.models import Agent, AutomationRule
from app.db.session import get_db
from app.services.automation_rules import validate_rule

router = APIRouter(prefix="/api/automations", tags=["automations"])


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    event: str = Field(max_length=32)
    conditions: dict[str, str] = Field(default_factory=dict)
    actions: list[dict] = Field(min_length=1, max_length=5)
    enabled: bool = True

    @model_validator(mode="after")
    def check_allowlist(self):
        validate_rule(self.event, self.conditions, self.actions)
        return self


def _serialize(rule: AutomationRule) -> dict:
    return {
        "id": rule.id, "name": rule.name, "event": rule.event,
        "conditions": json.loads(rule.conditions_json), "actions": json.loads(rule.actions_json),
        "enabled": rule.enabled, "created_by": rule.created_by,
        "created_at": rule.created_at.isoformat(),
    }


@router.get("")
def list_rules(db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_automations"))):
    return {"rules": [_serialize(r) for r in db.query(AutomationRule).order_by(AutomationRule.created_at).all()]}


@router.post("", status_code=201)
def create_rule(payload: RuleIn, db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_automations"))):
    if db.query(AutomationRule).filter_by(name=payload.name.strip()).first():
        raise HTTPException(status_code=409, detail="A rule with this name already exists")
    rule = AutomationRule(
        name=payload.name.strip(), event=payload.event, conditions_json=json.dumps(payload.conditions),
        actions_json=json.dumps(payload.actions), enabled=payload.enabled, created_by=agent.username,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return _serialize(rule)


@router.put("/{rule_id}")
def update_rule(rule_id: str, payload: RuleIn, db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_automations"))):
    rule = db.query(AutomationRule).filter_by(id=rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Automation rule not found")
    clash = db.query(AutomationRule).filter(AutomationRule.name == payload.name.strip(), AutomationRule.id != rule.id).first()
    if clash:
        raise HTTPException(status_code=409, detail="A rule with this name already exists")
    rule.name, rule.event = payload.name.strip(), payload.event
    rule.conditions_json, rule.actions_json = json.dumps(payload.conditions), json.dumps(payload.actions)
    rule.enabled = payload.enabled
    db.commit()
    db.refresh(rule)
    return _serialize(rule)


@router.delete("/{rule_id}", status_code=204)
def delete_rule(rule_id: str, db: Session = Depends(get_db), agent: Agent = Depends(require_permission("manage_automations"))):
    rule = db.query(AutomationRule).filter_by(id=rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Automation rule not found")
    db.delete(rule)
    db.commit()
