"""Signed, provider-neutral inbound channel adapter for a single merchant."""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.db.models import Conversation, Message
from app.db.session import SessionLocal
from app.db.tenancy import DEFAULT_TENANT_ID, bind_session
from app.limiter import limiter
from app.logger import logger
from app.security.sanitize import sanitize_customer_text

router = APIRouter(prefix="/api/channels", tags=["channels"])
SUPPORTED_CHANNELS = {"email", "whatsapp", "instagram", "facebook"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InboundMessage(BaseModel):
    external_conversation_id: str = Field(min_length=1, max_length=255)
    external_message_id: str = Field(min_length=1, max_length=255)
    text: str = Field(min_length=1, max_length=10000)
    customer_email: str | None = Field(default=None, max_length=254)


def _persist_inbound(channel: str, payload: InboundMessage, email: str | None, content: str) -> tuple[dict, dict]:
    session_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"wrennon:{channel}:{payload.external_conversation_id}"))
    with SessionLocal() as db:
        bind_session(db, DEFAULT_TENANT_ID)
        duplicate = db.query(Message).filter_by(channel=channel, external_message_id=payload.external_message_id).first()
        if duplicate:
            return ({"accepted": True, "duplicate": True, "session_id": duplicate.conversation.session_id}, {})
        conversation = db.query(Conversation).filter_by(
            channel=channel, external_conversation_id=payload.external_conversation_id
        ).first()
        if conversation is None:
            conversation = Conversation(
                session_id=session_id, channel=channel,
                external_conversation_id=payload.external_conversation_id,
                customer_email=email, handoff_active=True,
            )
            db.add(conversation)
            db.flush()
        elif email and not conversation.customer_email:
            conversation.customer_email = email
        conversation.resolved = False
        conversation.handoff_active = True
        message = Message(
            conversation_id=conversation.id, sender="human", content=content,
            channel=channel, external_message_id=payload.external_message_id,
        )
        db.add(message)
        try:
            from app.services.automation_rules import run_automations
            run_automations(db, conversation, "customer_message")
            run_automations(db, conversation, "handoff_requested")
        except Exception as exc:
            logger.warning("Channel automation failed (%s)", type(exc).__name__)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            duplicate = db.query(Message).filter_by(channel=channel, external_message_id=payload.external_message_id).first()
            if duplicate:
                return ({"accepted": True, "duplicate": True, "session_id": duplicate.conversation.session_id}, {})
            raise HTTPException(status_code=409, detail="Inbound message could not be stored") from None
        db.refresh(message)
        event = {
            "type": "new_message", "session_id": session_id, "sender": "human", "content": content,
            "is_resolved": False, "message_id": message.id, "tenant_id": DEFAULT_TENANT_ID,
        }
    return ({"accepted": True, "duplicate": False, "session_id": session_id}, event)


@router.post("/{channel}/inbound", status_code=202)
@limiter.limit("120/minute")
async def inbound_message(request: Request, channel: str):
    """Accept a customer message signed over the exact JSON request body.

    The shared secret is intended for the merchant's trusted webhook relay. Map
    vendor events to this compact schema at that relay; never forward credentials.
    """
    channel = channel.lower()
    if channel not in SUPPORTED_CHANNELS:
        raise HTTPException(status_code=404, detail="Unsupported channel")
    secret = settings.channel_webhook_secret
    if not secret:
        raise HTTPException(status_code=503, detail="Channel ingress is not configured")
    raw = await request.body()
    if len(raw) > 65536:
        raise HTTPException(status_code=413, detail="Webhook payload is too large")
    supplied = request.headers.get("x-wrennon-signature", "")
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        payload = InboundMessage.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid inbound message payload") from None
    email = payload.customer_email.strip().lower() if payload.customer_email else None
    if email and not _EMAIL.fullmatch(email):
        raise HTTPException(status_code=422, detail="Invalid customer email")
    content = sanitize_customer_text(payload.text, max_len=10000).strip()
    if not content:
        raise HTTPException(status_code=422, detail="Empty message")

    result, event = await run_in_threadpool(_persist_inbound, channel, payload, email, content)

    if event:
        from app.realtime.connection_manager import manager
        await manager.broadcast_to_agents(event)
    return result
