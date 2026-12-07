"""Omnichannel message normalization, Contact identity stitching & ticket routing ingestion."""

from __future__ import annotations

import datetime
from typing import Any
import uuid

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import Contact, ContactIdentity, Conversation, Message
from app.services.channels.base import InboundChannelMessage
from app.services.routing import apply_sla_deadline, auto_route_conversation
from app.services.webhooks import emit_webhook_event
from app.services.workflow_engine import build_conversation_context, evaluate_workflows


def resolve_or_create_contact(
    db: Session,
    tenant_id: str,
    *,
    channel: str,
    external_id: str,
    email: str | None = None,
    phone: str | None = None,
    full_name: str | None = None,
    locale: str | None = None,
) -> Contact:
    """Resolve an existing Contact via ContactIdentity/email/phone or create a new Contact + Identity."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    clean_ext = (external_id or "").strip()
    clean_email = (email or "").strip().lower() or None
    clean_phone = (phone or "").strip() or None

    ident = (
        db.query(ContactIdentity)
        .filter(
            ContactIdentity.tenant_id == tenant_id,
            ContactIdentity.channel == channel,
            ContactIdentity.external_id == clean_ext,
        )
        .first()
    )
    contact: Contact | None = None
    if ident is not None:
        contact = db.query(Contact).filter(Contact.id == ident.contact_id, Contact.tenant_id == tenant_id).first()

    if contact is None and (clean_email or clean_phone):
        filters = []
        if clean_email:
            filters.append(Contact.email == clean_email)
        if clean_phone:
            filters.append(Contact.phone == clean_phone)
        contact = db.query(Contact).filter(Contact.tenant_id == tenant_id, or_(*filters)).first()

    if contact is None:
        contact = Contact(
            tenant_id=tenant_id,
            email=clean_email,
            phone=clean_phone,
            full_name=(full_name or "").strip() or None,
            locale=(locale or "").strip() or None,
            last_seen_at=now,
        )
        db.add(contact)
        db.flush()
    else:
        if clean_email and not contact.email:
            contact.email = clean_email
        if clean_phone and not contact.phone:
            contact.phone = clean_phone
        if full_name and not contact.full_name:
            contact.full_name = full_name.strip()
        if locale and not contact.locale:
            contact.locale = locale.strip()
        contact.last_seen_at = now

    if ident is None and clean_ext:
        db.add(
            ContactIdentity(
                tenant_id=tenant_id,
                contact_id=contact.id,
                channel=channel,
                external_id=clean_ext,
                verified=bool(clean_email or channel in ("whatsapp", "sms")),
            )
        )
        db.flush()
    return contact


def ingest_inbound_channel_message(
    db: Session,
    tenant_id: str,
    inbound: InboundChannelMessage,
    *,
    default_team_id: str | None = None,
    auto_ai_reply: bool = False,
) -> dict[str, Any]:
    """Deduplicate, stitch Contact, open/append Conversation, route Team, evaluate Workflows & emit Webhooks."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    if inbound.external_message_id:
        existing_msg = (
            db.query(Message)
            .join(Conversation, Message.conversation_id == Conversation.id)
            .filter(
                Conversation.tenant_id == tenant_id,
                Message.channel == inbound.channel,
                Message.external_message_id == inbound.external_message_id,
            )
            .first()
        )
        if existing_msg is not None:
            conv_existing = db.query(Conversation).filter(Conversation.id == existing_msg.conversation_id).first()
            return {
                "deduplicated": True,
                "is_new_conversation": False,
                "conversation_id": existing_msg.conversation_id,
                "session_id": conv_existing.session_id if conv_existing else None,
                "message_id": existing_msg.id,
            }

    contact = resolve_or_create_contact(
        db,
        tenant_id,
        channel=inbound.channel,
        external_id=inbound.sender_external_id,
        email=inbound.sender_email,
        phone=inbound.sender_phone,
        full_name=inbound.sender_name,
    )

    conv: Conversation | None = None
    if inbound.external_thread_id:
        conv = (
            db.query(Conversation)
            .filter(
                Conversation.tenant_id == tenant_id,
                Conversation.channel == inbound.channel,
                or_(
                    Conversation.external_thread_id == inbound.external_thread_id,
                    Conversation.external_conversation_id == inbound.external_thread_id,
                ),
                Conversation.resolved == False,  # noqa: E712
            )
            .order_by(Conversation.updated_at.desc())
            .first()
        )
    if conv is None:
        conv = (
            db.query(Conversation)
            .filter(
                Conversation.tenant_id == tenant_id,
                Conversation.channel == inbound.channel,
                Conversation.contact_id == contact.id,
                Conversation.resolved == False,  # noqa: E712
            )
            .order_by(Conversation.updated_at.desc())
            .first()
        )

    is_new_conversation = False
    if conv is None:
        is_new_conversation = True
        conv = Conversation(
            tenant_id=tenant_id,
            session_id=f"{inbound.channel}-{uuid.uuid4().hex[:16]}",
            customer_email=contact.email or inbound.sender_email,
            contact_id=contact.id,
            channel=inbound.channel,
            external_thread_id=inbound.external_thread_id or inbound.external_message_id,
            subject=inbound.subject,
            handoff_active=not auto_ai_reply,
            team_id=default_team_id,
        )
        db.add(conv)
        db.flush()
    else:
        conv.updated_at = now
        if not conv.contact_id:
            conv.contact_id = contact.id
        if not conv.customer_email and contact.email:
            conv.customer_email = contact.email

    msg = Message(
        conversation_id=conv.id,
        sender="human",
        content=inbound.text,
        author_username=inbound.sender_name or contact.full_name or inbound.sender_external_id,
        channel=inbound.channel,
        external_message_id=inbound.external_message_id,
        metadata_json={
            **dict(inbound.metadata or {}),
            "subject": inbound.subject,
            "attachments": list(inbound.attachments or []),
            "sender_external_id": inbound.sender_external_id,
        },
    )
    db.add(msg)
    db.flush()

    if is_new_conversation and default_team_id and not conv.assigned_agent:
        auto_route_conversation(db, conv, team_id=default_team_id)

    wf_ctx = build_conversation_context(
        conv,
        message_text=inbound.text,
        customer_ltv=float(contact.lifetime_value or 0.0),
        extra={"contact_id": contact.id},
    )
    triggered = []
    if is_new_conversation:
        triggered.extend(evaluate_workflows(db, tenant_id, "conversation.created", wf_ctx, conversation=conv))
    triggered.extend(evaluate_workflows(db, tenant_id, "message.inbound", wf_ctx, conversation=conv))

    apply_sla_deadline(db, conv)

    emit_webhook_event(
        db,
        tenant_id,
        "conversation.created" if is_new_conversation else "message.inbound",
        {
            "conversation_id": conv.id,
            "session_id": conv.session_id,
            "short_id": conv.short_id,
            "channel": conv.channel,
            "contact_id": contact.id,
            "message_id": msg.id,
            "assigned_agent": conv.assigned_agent,
            "team_id": conv.team_id,
        },
    )

    return {
        "deduplicated": False,
        "is_new_conversation": is_new_conversation,
        "conversation_id": conv.id,
        "session_id": conv.session_id,
        "short_id": conv.short_id,
        "contact_id": contact.id,
        "message_id": msg.id,
        "channel": conv.channel,
        "assigned_agent": conv.assigned_agent,
        "team_id": conv.team_id,
        "sla_due_at": conv.sla_due_at.isoformat() if conv.sla_due_at else None,
        "workflows_matched": [r["rule_name"] for r in triggered],
    }
