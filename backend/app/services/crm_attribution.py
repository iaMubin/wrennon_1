"""E-Commerce Support-to-Order Attribution Engine."""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import Contact, Conversation, CrmDeal
from app.services.analytics import log_revenue
from app.services.channels.ingestion import resolve_or_create_contact
from app.services.webhooks import emit_webhook_event
from app.services.workflow_engine import evaluate_workflows


def attribute_order_to_crm(
    db: Session,
    tenant_id: str,
    *,
    external_order_id: str,
    amount: float,
    currency: str = "USD",
    email: str | None = None,
    phone: str | None = None,
    contact_id: str | None = None,
    attribution_window_hours: int = 72,
) -> dict[str, Any]:
    """Attribute an order within `attribution_window_hours` to recent support/bot engagement."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    contact: Contact | None = None
    if contact_id:
        contact = db.query(Contact).filter(Contact.tenant_id == tenant_id, Contact.id == contact_id).first()
    if contact is None and (email or phone):
        contact = resolve_or_create_contact(
            db,
            tenant_id,
            channel="email" if email else "whatsapp",
            external_id=(email or phone or "").strip().lower(),
            email=email,
            phone=phone,
        )
    if contact is None:
        return {"contact": None, "deal": None, "attributed": False, "delivery_ids": [], "matched_conv": None}

    contact.lifetime_value = float(contact.lifetime_value or 0.0) + float(amount)
    contact.orders_count = int(contact.orders_count or 0) + 1
    contact.last_seen_at = now

    cutoff = now - datetime.timedelta(hours=max(1, int(attribution_window_hours)))
    conv_q = db.query(Conversation).filter(Conversation.tenant_id == tenant_id, Conversation.updated_at >= cutoff)
    if contact.email:
        conv_q = conv_q.filter(or_(Conversation.contact_id == contact.id, Conversation.customer_email == contact.email))
    else:
        conv_q = conv_q.filter(Conversation.contact_id == contact.id)
    matched_conv = conv_q.order_by(Conversation.updated_at.desc()).first()

    deal: CrmDeal | None = None
    if matched_conv is not None:
        attr_src = "agent_assisted" if (matched_conv.handled_by or matched_conv.assigned_agent) else "ai_assisted"
        deal = CrmDeal(
            tenant_id=tenant_id,
            company_id=getattr(contact, "company_id", None),
            contact_id=contact.id,
            conversation_id=matched_conv.id,
            title=f"Attributed Order #{external_order_id}",
            stage="won",
            amount=float(amount),
            currency=currency.upper(),
            assigned_agent=matched_conv.assigned_agent or matched_conv.handled_by,
            attributed_order_id=external_order_id,
            attribution_source=attr_src,
            closed_at=now,
        )
        db.add(deal)
        log_revenue(float(amount))

    evaluate_workflows(
        db,
        tenant_id,
        "order.created",
        {
            "contact_id": contact.id,
            "customer_email": contact.email or "",
            "order_id": external_order_id,
            "order_amount": float(amount),
            "customer_ltv": float(contact.lifetime_value),
            "attributed": matched_conv is not None,
        },
        conversation=matched_conv,
    )
    delivery_ids = emit_webhook_event(
        db,
        tenant_id,
        "order.attributed" if matched_conv else "order.created",
        {
            "order_id": external_order_id,
            "amount": float(amount),
            "currency": currency.upper(),
            "contact_id": contact.id,
            "attributed": matched_conv is not None,
            "session_id": matched_conv.session_id if matched_conv else None,
        },
    )
    db.flush()
    return {
        "contact": contact,
        "deal": deal,
        "attributed": matched_conv is not None,
        "delivery_ids": delivery_ids,
        "matched_conv": matched_conv,
    }
