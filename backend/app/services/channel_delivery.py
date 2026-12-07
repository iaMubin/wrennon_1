"""Outbound adapter contract to a trusted merchant-side channel relay."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx

from app.config import settings
from app.db.models import Conversation, Message
from app.db.session import SessionLocal


async def deliver_agent_reply(message_id: str) -> None:
    """Deliver one saved agent reply to the configured relay, idempotently."""
    if not settings.channel_outbound_url or not settings.channel_outbound_secret:
        raise RuntimeError("Channel outbound relay is not configured")
    with SessionLocal() as db:
        message = db.query(Message).filter_by(id=message_id, sender="agent").first()
        if not message:
            return
        conversation = db.query(Conversation).filter_by(id=message.conversation_id).first()
        if not conversation or not conversation.external_conversation_id or conversation.channel == "web":
            return
        body = {
            "channel": conversation.channel,
            "external_conversation_id": conversation.external_conversation_id,
            "external_message_id": message.id,
            "text": message.content,
        }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    signature = hmac.new(settings.channel_outbound_secret.encode(), raw, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0), follow_redirects=False) as client:
        response = await client.post(
            settings.channel_outbound_url,
            content=raw,
            headers={"Content-Type": "application/json", "X-Wrennon-Signature": f"sha256={signature}",
                     "Idempotency-Key": message_id},
        )
        response.raise_for_status()
