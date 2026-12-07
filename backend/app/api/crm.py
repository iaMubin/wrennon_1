"""E-Commerce CRM Engine API: Contacts, B2B Companies, Pipelines, Tasks, Custom Fields, Attribution, Mentions & 1-Click Store Actions."""

from __future__ import annotations

import datetime
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.auth.access import require_permission
from app.auth.dependencies import get_current_agent, get_current_manager
from app.db.models import (
    Agent,
    AgentMention,
    CallLog,
    Contact,
    ContactIdentity,
    Conversation,
    CrmCompany,
    CrmDeal,
    CrmTask,
    CustomFieldDefinition,
    Message,
)
from app.db.session import get_db
from app.services.audit import add_audit
from app.services.channels.ingestion import resolve_or_create_contact
from app.services.crm_attribution import attribute_order_to_crm
from app.services.webhooks import deliver_webhook_delivery

router = APIRouter()

DEAL_STAGES = ("lead", "qualified", "proposal", "won", "lost")
TASK_STATUSES = ("open", "in_progress", "done")


class ContactCreateIn(BaseModel):
    email: Optional[str] = Field(None, max_length=254)
    phone: Optional[str] = Field(None, max_length=40)
    full_name: Optional[str] = Field(None, max_length=200)
    locale: Optional[str] = Field(None, max_length=24)
    tags: list[str] = Field(default_factory=list)
    custom_fields: dict[str, Any] = Field(default_factory=dict)
    identity_channel: Optional[str] = Field(None, max_length=32)
    identity_external_id: Optional[str] = Field(None, max_length=255)
    company_id: Optional[str] = None


class ContactPatchIn(BaseModel):
    email: Optional[str] = Field(None, max_length=254)
    phone: Optional[str] = Field(None, max_length=40)
    full_name: Optional[str] = Field(None, max_length=200)
    tags: Optional[list[str]] = None
    custom_fields: Optional[dict[str, Any]] = None
    company_id: Optional[str] = None


class CompanyCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    domain: Optional[str] = Field(None, max_length=255)
    industry: Optional[str] = Field(None, max_length=120)
    tier: str = Field("standard", pattern="^(standard|growth|enterprise)$")
    arr: float = Field(0.0, ge=0.0)
    owner_agent: Optional[str] = None
    custom_fields: dict[str, Any] = Field(default_factory=dict)


class CompanyPatchIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    domain: Optional[str] = Field(None, max_length=255)
    industry: Optional[str] = Field(None, max_length=120)
    tier: Optional[str] = Field(None, pattern="^(standard|growth|enterprise)$")
    arr: Optional[float] = Field(None, ge=0.0)
    owner_agent: Optional[str] = None


class DealCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    contact_id: Optional[str] = None
    company_id: Optional[str] = None
    conversation_id: Optional[str] = None
    stage: str = Field("lead", pattern="^(lead|qualified|proposal|won|lost)$")
    amount: float = Field(0.0, ge=0.0)
    currency: str = Field("USD", max_length=8)
    assigned_agent: Optional[str] = None
    attribution_source: Optional[str] = Field(None, max_length=64)


class DealPatchIn(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    stage: Optional[str] = Field(None, pattern="^(lead|qualified|proposal|won|lost)$")
    amount: Optional[float] = Field(None, ge=0.0)
    assigned_agent: Optional[str] = None


class TaskCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    notes: Optional[str] = Field(None, max_length=2000)
    priority: str = Field("normal", pattern="^(low|normal|high|urgent)$")
    contact_id: Optional[str] = None
    conversation_id: Optional[str] = None
    deal_id: Optional[str] = None
    assigned_agent: Optional[str] = None
    due_at: Optional[datetime.datetime] = None


class TaskPatchIn(BaseModel):
    status: Optional[str] = Field(None, pattern="^(open|in_progress|done)$")
    priority: Optional[str] = Field(None, pattern="^(low|normal|high|urgent)$")
    assigned_agent: Optional[str] = None
    notes: Optional[str] = Field(None, max_length=2000)


class CustomFieldIn(BaseModel):
    entity_type: str = Field(..., pattern="^(contact|conversation|deal)$")
    field_key: str = Field(..., min_length=1, max_length=64, pattern="^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(..., min_length=1, max_length=120)
    field_type: str = Field("text", pattern="^(text|number|boolean|select)$")
    options: list[str] = Field(default_factory=list)
    required: bool = False


class OrderAttributionIn(BaseModel):
    external_order_id: str = Field(..., min_length=1, max_length=64)
    amount: float = Field(..., gt=0.0)
    currency: str = Field("USD", max_length=8)
    email: Optional[str] = Field(None, max_length=254)
    phone: Optional[str] = Field(None, max_length=40)
    contact_id: Optional[str] = None
    attribution_window_hours: int = Field(72, ge=1, le=720)


class OrderActionIn(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=64)
    action: str = Field(..., pattern="^(cancel|refund|discount)$")
    amount: Optional[float] = Field(None, gt=0.0)
    discount_code: Optional[str] = Field(None, max_length=32)
    percent_off: float = Field(10.0, ge=1.0, le=100.0)
    reason: Optional[str] = Field(None, max_length=255)


def _serialize_contact(c: Contact, identities: list[ContactIdentity] | None = None) -> dict[str, Any]:
    return {
        "id": c.id,
        "company_id": getattr(c, "company_id", None),
        "email": c.email,
        "phone": c.phone,
        "full_name": c.full_name,
        "locale": c.locale,
        "tags": list(c.tags_json or []),
        "custom_fields": dict(c.custom_fields_json or {}),
        "lifetime_value": round(float(c.lifetime_value or 0.0), 2),
        "orders_count": int(c.orders_count or 0),
        "last_seen_at": c.last_seen_at.isoformat() if c.last_seen_at else None,
        "identities": [
            {"id": i.id, "channel": i.channel, "external_id": i.external_id, "verified": bool(i.verified)}
            for i in (identities or [])
        ],
    }


def _validate_custom_fields(db: Session, tenant_id: str, entity_type: str, values: dict[str, Any]) -> dict[str, Any]:
    defs = (
        db.query(CustomFieldDefinition)
        .filter(CustomFieldDefinition.tenant_id == tenant_id, CustomFieldDefinition.entity_type == entity_type)
        .all()
    )
    allowed = {d.field_key: d for d in defs}
    clean: dict[str, Any] = {}
    for k, v in (values or {}).items():
        if allowed and k not in allowed:
            raise HTTPException(status_code=422, detail=f"Unknown custom field '{k}' for {entity_type}")
        clean[k] = v
    return clean


@router.get("/contacts")
def list_crm_contacts(
    search: Optional[str] = Query(None, max_length=120),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _agent: Agent = Depends(require_permission("view_customers")),
):
    q = db.query(Contact)
    if search and search.strip():
        pat = f"%{search.strip()}%"
        q = q.filter(or_(Contact.email.ilike(pat), Contact.full_name.ilike(pat), Contact.phone.ilike(pat)))
    contacts = q.order_by(Contact.updated_at.desc()).limit(limit).all()
    cids = [c.id for c in contacts]
    id_map: dict[str, list[ContactIdentity]] = {}
    if cids:
        for ident in db.query(ContactIdentity).filter(ContactIdentity.contact_id.in_(cids)).all():
            id_map.setdefault(ident.contact_id, []).append(ident)
    return {"items": [_serialize_contact(c, id_map.get(c.id)) for c in contacts]}


@router.post("/contacts")
def create_or_link_contact(
    payload: ContactCreateIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    if not (payload.email or payload.phone or payload.identity_external_id):
        raise HTTPException(status_code=422, detail="Provide at least email, phone, or external identity")
    custom = _validate_custom_fields(db, agent.tenant_id, "contact", payload.custom_fields)
    chan = payload.identity_channel or ("email" if payload.email else "whatsapp")
    ext_id = payload.identity_external_id or (payload.email or payload.phone or "").strip().lower()
    contact = resolve_or_create_contact(
        db,
        agent.tenant_id,
        channel=chan,
        external_id=ext_id,
        email=payload.email,
        phone=payload.phone,
        full_name=payload.full_name,
        locale=payload.locale,
    )
    if payload.tags:
        merged = list(dict.fromkeys([*list(contact.tags_json or []), *payload.tags]))
        contact.tags_json = merged
    if custom:
        contact.custom_fields_json = {**dict(contact.custom_fields_json or {}), **custom}
    if payload.company_id:
        contact.company_id = payload.company_id
    db.commit()
    db.refresh(contact)
    idents = db.query(ContactIdentity).filter(ContactIdentity.contact_id == contact.id).all()
    return _serialize_contact(contact, idents)


@router.patch("/contacts/{contact_id}")
def update_crm_contact(
    contact_id: str,
    payload: ContactPatchIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    c = db.query(Contact).filter(Contact.id == contact_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    if payload.email is not None:
        c.email = payload.email.strip().lower() or None
    if payload.phone is not None:
        c.phone = payload.phone.strip() or None
    if payload.full_name is not None:
        c.full_name = payload.full_name.strip() or None
    if payload.tags is not None:
        c.tags_json = list(dict.fromkeys(payload.tags))
    if payload.custom_fields is not None:
        clean = _validate_custom_fields(db, agent.tenant_id, "contact", payload.custom_fields)
        c.custom_fields_json = {**dict(c.custom_fields_json or {}), **clean}
    if payload.company_id is not None:
        c.company_id = payload.company_id or None
    db.commit()
    idents = db.query(ContactIdentity).filter(ContactIdentity.contact_id == c.id).all()
    return _serialize_contact(c, idents)


@router.get("/contacts/{contact_id}/timeline")
def get_contact_timeline(
    contact_id: str,
    db: Session = Depends(get_db),
    _agent: Agent = Depends(require_permission("view_customers")),
):
    c = db.query(Contact).filter(Contact.id == contact_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Contact not found")
    idents = db.query(ContactIdentity).filter(ContactIdentity.contact_id == c.id).all()

    convs_q = db.query(Conversation)
    if c.email:
        convs_q = convs_q.filter(or_(Conversation.contact_id == c.id, Conversation.customer_email == c.email))
    else:
        convs_q = convs_q.filter(Conversation.contact_id == c.id)
    convs = convs_q.order_by(Conversation.updated_at.desc()).limit(30).all()

    conv_ids = [cv.id for cv in convs]
    msgs: list[Message] = []
    if conv_ids:
        msgs = (
            db.query(Message)
            .filter(Message.conversation_id.in_(conv_ids))
            .order_by(Message.created_at.desc())
            .limit(100)
            .all()
        )
    deals = db.query(CrmDeal).filter(CrmDeal.contact_id == c.id).order_by(CrmDeal.created_at.desc()).all()
    tasks = db.query(CrmTask).filter(CrmTask.contact_id == c.id).order_by(CrmTask.created_at.desc()).all()
    calls = db.query(CallLog).filter(CallLog.contact_id == c.id).order_by(CallLog.created_at.desc()).all()

    events: list[dict[str, Any]] = []
    for cl in calls:
        events.append({
            "kind": "call",
            "id": cl.id,
            "channel": "voice",
            "title": cl.summary_text or f"{cl.direction} call ({cl.status})",
            "duration_seconds": cl.duration_seconds,
            "recording_url": cl.recording_url,
            "timestamp": cl.created_at.isoformat() if cl.created_at else "",
        })
    for cv in convs:
        events.append({
            "kind": "conversation",
            "id": cv.id,
            "session_id": cv.session_id,
            "channel": getattr(cv, "channel", "web") or "web",
            "title": cv.subject or f"Ticket {cv.short_id}",
            "status": "resolved" if cv.resolved else "open",
            "timestamp": (cv.created_at or cv.updated_at).isoformat(),
        })
    for m in msgs:
        events.append({
            "kind": "message",
            "id": m.id,
            "conversation_id": m.conversation_id,
            "channel": getattr(m, "channel", "web") or "web",
            "sender": m.sender,
            "preview": (m.content or "")[:240],
            "timestamp": m.created_at.isoformat() if m.created_at else "",
        })
    for d in deals:
        events.append({
            "kind": "deal",
            "id": d.id,
            "title": d.title,
            "stage": d.stage,
            "amount": float(d.amount or 0.0),
            "attributed_order_id": d.attributed_order_id,
            "timestamp": d.created_at.isoformat() if d.created_at else "",
        })
    for t in tasks:
        events.append({
            "kind": "task",
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "priority": t.priority,
            "timestamp": t.created_at.isoformat() if t.created_at else "",
        })
    events.sort(key=lambda e: e["timestamp"], reverse=True)
    return {
        "contact": _serialize_contact(c, idents),
        "timeline": events,
    }


def _serialize_deal(d: CrmDeal) -> dict[str, Any]:
    return {
        "id": d.id,
        "company_id": getattr(d, "company_id", None),
        "contact_id": d.contact_id,
        "conversation_id": d.conversation_id,
        "title": d.title,
        "stage": d.stage,
        "amount": round(float(d.amount or 0.0), 2),
        "currency": d.currency,
        "assigned_agent": d.assigned_agent,
        "attributed_order_id": d.attributed_order_id,
        "attribution_source": d.attribution_source,
        "closed_at": d.closed_at.isoformat() if d.closed_at else None,
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


@router.get("/deals")
def list_deals(
    stage: Optional[str] = Query(None, max_length=32),
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    q = db.query(CrmDeal)
    if stage:
        q = q.filter(CrmDeal.stage == stage)
    rows = q.order_by(CrmDeal.updated_at.desc()).limit(200).all()
    pipeline_value = sum(float(d.amount or 0.0) for d in rows if d.stage not in ("lost",))
    won_value = sum(float(d.amount or 0.0) for d in rows if d.stage == "won")
    return {
        "stages": list(DEAL_STAGES),
        "pipeline_value": round(pipeline_value, 2),
        "won_value": round(won_value, 2),
        "items": [_serialize_deal(d) for d in rows],
    }


@router.post("/deals")
def create_deal(
    payload: DealCreateIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    deal = CrmDeal(
        tenant_id=agent.tenant_id,
        company_id=payload.company_id,
        contact_id=payload.contact_id,
        conversation_id=payload.conversation_id,
        title=payload.title.strip(),
        stage=payload.stage,
        amount=payload.amount,
        currency=payload.currency.upper(),
        assigned_agent=payload.assigned_agent or agent.username,
        attribution_source=payload.attribution_source or "manual",
        closed_at=now if payload.stage in ("won", "lost") else None,
    )
    db.add(deal)
    db.commit()
    db.refresh(deal)
    return _serialize_deal(deal)


@router.patch("/deals/{deal_id}")
def update_deal(
    deal_id: str,
    payload: DealPatchIn,
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    deal = db.query(CrmDeal).filter(CrmDeal.id == deal_id).first()
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if payload.title is not None:
        deal.title = payload.title.strip()
    if payload.amount is not None:
        deal.amount = payload.amount
    if payload.assigned_agent is not None:
        deal.assigned_agent = payload.assigned_agent
    if payload.stage is not None:
        deal.stage = payload.stage
        deal.closed_at = now if payload.stage in ("won", "lost") else None
    db.commit()
    db.refresh(deal)
    return _serialize_deal(deal)


def _serialize_task(t: CrmTask) -> dict[str, Any]:
    return {
        "id": t.id,
        "contact_id": t.contact_id,
        "conversation_id": t.conversation_id,
        "deal_id": t.deal_id,
        "title": t.title,
        "notes": t.notes,
        "status": t.status,
        "priority": t.priority,
        "assigned_agent": t.assigned_agent,
        "due_at": t.due_at.isoformat() if t.due_at else None,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


@router.get("/tasks")
def list_tasks(
    status: Optional[str] = Query(None, max_length=24),
    assigned_agent: Optional[str] = Query(None, max_length=120),
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    q = db.query(CrmTask)
    if status:
        q = q.filter(CrmTask.status == status)
    if assigned_agent:
        q = q.filter(CrmTask.assigned_agent == assigned_agent)
    rows = q.order_by(CrmTask.status.asc(), CrmTask.due_at.asc(), CrmTask.created_at.desc()).limit(200).all()
    return {"statuses": list(TASK_STATUSES), "items": [_serialize_task(t) for t in rows]}


@router.post("/tasks")
def create_task(
    payload: TaskCreateIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    task = CrmTask(
        tenant_id=agent.tenant_id,
        contact_id=payload.contact_id,
        conversation_id=payload.conversation_id,
        deal_id=payload.deal_id,
        title=payload.title.strip(),
        notes=payload.notes,
        priority=payload.priority,
        assigned_agent=payload.assigned_agent or agent.username,
        due_at=payload.due_at.replace(tzinfo=None) if payload.due_at and payload.due_at.tzinfo else payload.due_at,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


@router.patch("/tasks/{task_id}")
def update_task(
    task_id: str,
    payload: TaskPatchIn,
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    task = db.query(CrmTask).filter(CrmTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if payload.status is not None:
        task.status = payload.status
        task.completed_at = now if payload.status == "done" else None
    if payload.priority is not None:
        task.priority = payload.priority
    if payload.assigned_agent is not None:
        task.assigned_agent = payload.assigned_agent
    if payload.notes is not None:
        task.notes = payload.notes
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


@router.get("/custom-fields")
def list_custom_fields(
    entity_type: Optional[str] = Query(None, max_length=32),
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    q = db.query(CustomFieldDefinition)
    if entity_type:
        q = q.filter(CustomFieldDefinition.entity_type == entity_type)
    rows = q.order_by(CustomFieldDefinition.created_at.asc()).all()
    return {
        "items": [
            {
                "id": f.id,
                "entity_type": f.entity_type,
                "field_key": f.field_key,
                "label": f.label,
                "field_type": f.field_type,
                "options": list(f.options_json or []),
                "required": bool(f.required),
            }
            for f in rows
        ]
    }


@router.post("/custom-fields")
def create_custom_field(
    payload: CustomFieldIn,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    if db.query(CustomFieldDefinition).filter(
        CustomFieldDefinition.tenant_id == mgr.tenant_id,
        CustomFieldDefinition.entity_type == payload.entity_type,
        CustomFieldDefinition.field_key == payload.field_key,
    ).first():
        raise HTTPException(status_code=409, detail="Custom field already exists")
    fdef = CustomFieldDefinition(
        tenant_id=mgr.tenant_id,
        entity_type=payload.entity_type,
        field_key=payload.field_key,
        label=payload.label.strip(),
        field_type=payload.field_type,
        options_json=list(payload.options),
        required=bool(payload.required),
    )
    db.add(fdef)
    db.commit()
    db.refresh(fdef)
    return {"id": fdef.id, "entity_type": fdef.entity_type, "field_key": fdef.field_key, "label": fdef.label, "field_type": fdef.field_type}


@router.delete("/custom-fields/{field_id}")
def delete_custom_field(
    field_id: str,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    fdef = db.query(CustomFieldDefinition).filter(CustomFieldDefinition.id == field_id).first()
    if not fdef:
        raise HTTPException(status_code=404, detail="Custom field not found")
    db.delete(fdef)
    db.commit()
    return {"status": "deleted", "id": field_id}


@router.post("/attribution/order-event")
def attribute_ecommerce_order(
    payload: OrderAttributionIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    """Match a checkout event against recent support interactions (72h attribution window)."""
    res = attribute_order_to_crm(
        db,
        agent.tenant_id,
        external_order_id=payload.external_order_id,
        amount=float(payload.amount),
        currency=payload.currency,
        email=payload.email,
        phone=payload.phone,
        contact_id=payload.contact_id,
        attribution_window_hours=payload.attribution_window_hours,
    )
    contact = res["contact"]
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact could not be resolved for attribution")
    deal = res["deal"]
    matched_conv = res["matched_conv"]
    delivery_ids = res["delivery_ids"]
    db.commit()
    if deal is not None:
        db.refresh(deal)
    for did in delivery_ids:
        background_tasks.add_task(deliver_webhook_delivery, did, agent.tenant_id)

    return {
        "attributed": res["attributed"],
        "conversation_session_id": matched_conv.session_id if matched_conv else None,
        "deal_id": deal.id if deal else None,
        "contact_id": contact.id,
        "lifetime_value": round(float(contact.lifetime_value), 2),
        "orders_count": int(contact.orders_count),
    }


def _serialize_company(co: CrmCompany) -> dict[str, Any]:
    return {
        "id": co.id,
        "name": co.name,
        "domain": co.domain,
        "industry": co.industry,
        "tier": co.tier,
        "arr": round(float(co.arr or 0.0), 2),
        "owner_agent": co.owner_agent,
        "custom_fields": dict(co.custom_fields_json or {}),
        "created_at": co.created_at.isoformat() if co.created_at else None,
    }


@router.get("/companies")
def list_companies(db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    rows = db.query(CrmCompany).order_by(CrmCompany.name.asc()).limit(200).all()
    return {"items": [_serialize_company(r) for r in rows]}


@router.post("/companies")
def create_company(
    payload: CompanyCreateIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    dom = payload.domain.strip().lower() if payload.domain else None
    if dom and db.query(CrmCompany).filter(CrmCompany.tenant_id == agent.tenant_id, CrmCompany.domain == dom).first():
        raise HTTPException(status_code=409, detail="Company domain already exists")
    co = CrmCompany(
        tenant_id=agent.tenant_id,
        name=payload.name.strip(),
        domain=dom,
        industry=payload.industry,
        tier=payload.tier,
        arr=float(payload.arr),
        owner_agent=payload.owner_agent or agent.username,
        custom_fields_json=payload.custom_fields,
    )
    db.add(co)
    db.commit()
    db.refresh(co)
    return _serialize_company(co)


@router.patch("/companies/{company_id}")
def update_company(
    company_id: str,
    payload: CompanyPatchIn,
    db: Session = Depends(get_db),
    _agent: Agent = Depends(get_current_agent),
):
    co = db.query(CrmCompany).filter(CrmCompany.id == company_id).first()
    if not co:
        raise HTTPException(status_code=404, detail="Company not found")
    if payload.name is not None:
        co.name = payload.name.strip()
    if payload.domain is not None:
        co.domain = payload.domain.strip().lower() or None
    if payload.industry is not None:
        co.industry = payload.industry
    if payload.tier is not None:
        co.tier = payload.tier
    if payload.arr is not None:
        co.arr = float(payload.arr)
    if payload.owner_agent is not None:
        co.owner_agent = payload.owner_agent
    db.commit()
    db.refresh(co)
    return _serialize_company(co)


@router.get("/calls")
def list_call_logs(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    rows = db.query(CallLog).order_by(CallLog.created_at.desc()).limit(limit).all()
    return {
        "items": [
            {
                "id": cl.id,
                "contact_id": cl.contact_id,
                "conversation_id": cl.conversation_id,
                "direction": cl.direction,
                "from_number": cl.from_number,
                "to_number": cl.to_number,
                "status": cl.status,
                "duration_seconds": int(cl.duration_seconds or 0),
                "recording_url": cl.recording_url,
                "transcript_text": cl.transcript_text,
                "summary_text": cl.summary_text,
                "created_at": cl.created_at.isoformat() if cl.created_at else None,
            }
            for cl in rows
        ]
    }


@router.get("/mentions")
def list_agent_mentions(
    unread_only: bool = Query(False),
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    q = db.query(AgentMention).filter(AgentMention.mentioned_username == agent.username)
    if unread_only:
        q = q.filter(AgentMention.is_read == False)  # noqa: E712
    rows = q.order_by(AgentMention.created_at.desc()).limit(50).all()
    return {
        "items": [
            {
                "id": m.id,
                "author_username": m.author_username,
                "conversation_session_id": m.conversation_session_id,
                "snippet": m.snippet,
                "is_read": bool(m.is_read),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in rows
        ]
    }


@router.post("/mentions/{mention_id}/read")
def mark_mention_read(
    mention_id: str,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    row = db.query(AgentMention).filter(AgentMention.id == mention_id, AgentMention.mentioned_username == agent.username).first()
    if not row:
        raise HTTPException(status_code=404, detail="Mention not found")
    row.is_read = True
    db.commit()
    return {"id": row.id, "is_read": True}


@router.post("/store-actions/order-action")
def execute_agent_store_action(
    payload: OrderActionIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    """Agent-only 1-click e-commerce action (Shopify Admin GraphQL or local StoreDB)."""
    from app.services import store_service as svc
    from app.services.integrations import get_ecommerce_provider
    from app.services.integrations.shopify import ShopifyProvider
    from app.services.integrations.store_db import StoreDBProvider

    provider = get_ecommerce_provider(agent.tenant_id)
    oid = payload.order_id.strip().lstrip("#")
    result: dict[str, Any]

    if isinstance(provider, ShopifyProvider):
        if payload.action == "cancel":
            result = provider.agent_cancel_order(oid, reason=payload.reason or "CUSTOMER")
        elif payload.action == "refund":
            if not payload.amount:
                raise HTTPException(status_code=422, detail="Refund amount is required")
            result = provider.agent_refund_order(oid, payload.amount, note=payload.reason or "Agent refund")
        else:
            code = (payload.discount_code or f"VIP{oid[:6]}").upper()
            result = provider.agent_create_discount_code(code, payload.percent_off)
    elif isinstance(provider, StoreDBProvider):
        try:
            if payload.action == "cancel":
                order = svc.cancel_order(db, oid)
                result = {"ok": True, "order_id": order.order_id, "status": order.status}
            elif payload.action == "refund":
                if not payload.amount:
                    raise HTTPException(status_code=422, detail="Refund amount is required")
                ref = svc.refund(db, oid, payload.amount, reason=payload.reason)
                result = {"ok": True, "order_id": oid, "status": "refunded", "amount": float(ref.amount)}
            else:
                code = (payload.discount_code or f"CARE{oid[:6]}").upper()
                result = {"ok": True, "order_id": oid, "code": code, "percent_off": payload.percent_off, "status": "issued"}
        except svc.StoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    else:
        if payload.action == "refund":
            result = {"ok": True, **provider.process_refund(oid, payload.amount or 0.0)}
        elif payload.action == "cancel":
            result = {"ok": True, "order_id": oid, "status": "cancelled", "provider": type(provider).__name__}
        else:
            result = {"ok": True, "code": (payload.discount_code or f"CARE{oid[:6]}").upper(), "percent_off": payload.percent_off}

    add_audit(db, agent.username, f"store_action_{payload.action}", f"order:{oid} ok={result.get('ok', True)}")
    db.commit()
    return result
