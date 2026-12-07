"""Concrete E-Commerce Omnichannel Adapters (Email, WhatsApp Cloud, Instagram, Messenger, SMS)."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Mapping
import uuid

import httpx

from app.logger import logger
from app.services.integrations.external_store import validate_store_api_url
from .base import ChannelAdapter, ChannelDeliveryResult, InboundChannelMessage, OutboundChannelPayload
from .email_transport import parse_inbound_email_mapping, send_email_outbound

SUPPORTED_CHANNELS = ("web", "email", "whatsapp", "instagram", "facebook", "sms", "api")


def _header_ci(headers: Mapping[str, str], key: str) -> str:
    target = key.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v or "").strip()
    return ""


def _verify_hmac_sha256(headers: Mapping[str, str], raw_body: bytes, secret: str | None, header_names: tuple[str, ...]) -> bool:
    if not secret:
        return True
    sig = ""
    for h in header_names:
        val = _header_ci(headers, h)
        if val:
            sig = val
            break
    if not sig:
        return False
    provided = sig[7:].strip().lower() if sig.lower().startswith("sha256=") else sig.lower()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(expected, provided)


class EmailChannelAdapter(ChannelAdapter):
    """Email inbound/outbound adapter (supports Resend/Postmark/SendGrid/SMTP bridge payloads)."""

    channel = "email"

    def verify_signature(self, headers: Mapping[str, str], raw_body: bytes, secret: str | None) -> bool:
        return _verify_hmac_sha256(
            headers,
            raw_body,
            secret,
            ("x-wrennon-channel-signature", "x-webhook-signature", "x-hub-signature-256"),
        )

    def parse_inbound_webhook(self, headers: Mapping[str, str], payload: dict[str, Any]) -> list[InboundChannelMessage]:
        return parse_inbound_email_mapping(payload)

    async def send_outbound(
        self,
        config: dict[str, Any],
        credentials: dict[str, Any],
        payload: OutboundChannelPayload,
    ) -> ChannelDeliveryResult:
        return await send_email_outbound(config, credentials, payload)


class WhatsAppChannelAdapter(ChannelAdapter):
    """Meta WhatsApp Business Cloud API webhook & outbound Graph adapter."""

    channel = "whatsapp"

    def verify_signature(self, headers: Mapping[str, str], raw_body: bytes, secret: str | None) -> bool:
        return _verify_hmac_sha256(
            headers,
            raw_body,
            secret,
            ("x-hub-signature-256", "x-wrennon-channel-signature"),
        )

    def parse_inbound_webhook(self, headers: Mapping[str, str], payload: dict[str, Any]) -> list[InboundChannelMessage]:
        items: list[InboundChannelMessage] = []
        if "messages" in payload and isinstance(payload["messages"], list) and "entry" not in payload:
            entries = [{"changes": [{"value": payload}]}]
        else:
            entries = payload.get("entry") or []

        for entry in entries:
            for change in entry.get("changes") or []:
                val = change.get("value") or {}
                contacts = {
                    str(c.get("wa_id") or ""): (c.get("profile") or {}).get("name")
                    for c in (val.get("contacts") or [])
                }
                for m in val.get("messages") or []:
                    wa_id = str(m.get("from") or "").strip()
                    msg_id = str(m.get("id") or f"wa-{uuid.uuid4().hex}")[:240]
                    text = str((m.get("text") or {}).get("body") or m.get("body") or "").strip()
                    if not wa_id or not text:
                        continue
                    phone = wa_id if wa_id.startswith("+") else f"+{wa_id}"
                    items.append(
                        InboundChannelMessage(
                            channel="whatsapp",
                            external_thread_id=f"wa:{wa_id}",
                            external_message_id=msg_id,
                            sender_external_id=wa_id,
                            sender_name=contacts.get(wa_id),
                            sender_phone=phone,
                            text=text,
                            metadata={"message_type": m.get("type", "text"), "wa_id": wa_id},
                        )
                    )
        return items

    async def send_outbound(
        self,
        config: dict[str, Any],
        credentials: dict[str, Any],
        payload: OutboundChannelPayload,
    ) -> ChannelDeliveryResult:
        phone_number_id = str(credentials.get("phone_number_id") or config.get("phone_number_id") or "").strip()
        access_token = str(credentials.get("access_token") or "").strip()
        if not phone_number_id or not access_token:
            return ChannelDeliveryResult(
                ok=True,
                status="queued_adapter_stub",
                external_message_id=f"wa-out-{uuid.uuid4().hex[:12]}",
                detail="WhatsApp Cloud credentials not configured; stored in omnichannel thread.",
            )
        url = f"https://graph.facebook.com/v20.0/{phone_number_id}/messages"
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                json={
                    "messaging_product": "whatsapp",
                    "to": payload.recipient_external_id.lstrip("+"),
                    "type": "text",
                    "text": {"body": payload.text},
                },
            )
            ok = 200 <= resp.status_code < 300
            ext_id = None
            if ok:
                try:
                    ext_id = (resp.json().get("messages") or [{}])[0].get("id")
                except Exception as exc:
                    logger.debug("WhatsApp response parse skipped: %s", exc)
            return ChannelDeliveryResult(
                ok=ok,
                status="sent" if ok else "failed",
                external_message_id=ext_id or f"wa-out-{uuid.uuid4().hex[:12]}",
                detail=f"HTTP {resp.status_code}",
            )


class MetaSocialChannelAdapter(ChannelAdapter):
    """Shared Meta Graph Messaging adapter for Instagram DM and Facebook Messenger."""

    def __init__(self, channel_name: str = "instagram") -> None:
        self.channel = channel_name

    def verify_signature(self, headers: Mapping[str, str], raw_body: bytes, secret: str | None) -> bool:
        return _verify_hmac_sha256(
            headers,
            raw_body,
            secret,
            ("x-hub-signature-256", "x-wrennon-channel-signature"),
        )

    def parse_inbound_webhook(self, headers: Mapping[str, str], payload: dict[str, Any]) -> list[InboundChannelMessage]:
        items: list[InboundChannelMessage] = []
        for entry in payload.get("entry") or []:
            for ev in entry.get("messaging") or []:
                sender_id = str((ev.get("sender") or {}).get("id") or "").strip()
                msg_obj = ev.get("message") or {}
                text = str(msg_obj.get("text") or "").strip()
                msg_id = str(msg_obj.get("mid") or f"{self.channel}-{uuid.uuid4().hex}")[:240]
                if not sender_id or not text:
                    continue
                items.append(
                    InboundChannelMessage(
                        channel=self.channel,
                        external_thread_id=f"{self.channel}:{sender_id}",
                        external_message_id=msg_id,
                        sender_external_id=sender_id,
                        sender_name=str(ev.get("sender_name") or "") or None,
                        text=text,
                        metadata={"psid": sender_id},
                    )
                )
        return items

    async def send_outbound(
        self,
        config: dict[str, Any],
        credentials: dict[str, Any],
        payload: OutboundChannelPayload,
    ) -> ChannelDeliveryResult:
        access_token = str(credentials.get("access_token") or "").strip()
        if not access_token:
            return ChannelDeliveryResult(
                ok=True,
                status="queued_adapter_stub",
                external_message_id=f"{self.channel}-out-{uuid.uuid4().hex[:12]}",
                detail=f"{self.channel} token not configured; stored in omnichannel thread.",
            )
        url = "https://graph.facebook.com/v20.0/me/messages"
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                url,
                params={"access_token": access_token},
                json={
                    "recipient": {"id": payload.recipient_external_id},
                    "message": {"text": payload.text},
                },
            )
            ok = 200 <= resp.status_code < 300
            return ChannelDeliveryResult(
                ok=ok,
                status="sent" if ok else "failed",
                external_message_id=f"{self.channel}-out-{uuid.uuid4().hex[:12]}",
                detail=f"HTTP {resp.status_code}",
            )


class SmsChannelAdapter(ChannelAdapter):
    """Twilio & generic SMS webhook + outbound REST adapter."""

    channel = "sms"

    def verify_signature(self, headers: Mapping[str, str], raw_body: bytes, secret: str | None) -> bool:
        return _verify_hmac_sha256(
            headers,
            raw_body,
            secret,
            ("x-wrennon-channel-signature", "x-webhook-signature", "x-hub-signature-256"),
        )

    def parse_inbound_webhook(self, headers: Mapping[str, str], payload: dict[str, Any]) -> list[InboundChannelMessage]:
        phone = str(payload.get("From") or payload.get("from") or "").strip()
        text = str(payload.get("Body") or payload.get("text") or "").strip()
        msg_id = str(payload.get("MessageSid") or payload.get("message_id") or f"sms-{uuid.uuid4().hex}")[:240]
        if not phone or not text:
            return []
        return [
            InboundChannelMessage(
                channel="sms",
                external_thread_id=f"sms:{phone}",
                external_message_id=msg_id,
                sender_external_id=phone,
                sender_phone=phone,
                text=text,
            )
        ]

    async def send_outbound(
        self,
        config: dict[str, Any],
        credentials: dict[str, Any],
        payload: OutboundChannelPayload,
    ) -> ChannelDeliveryResult:
        account_sid = str(credentials.get("account_sid") or config.get("account_sid") or "").strip()
        auth_token = str(credentials.get("auth_token") or "").strip()
        from_number = str(credentials.get("from_number") or config.get("from_number") or "").strip()
        if not account_sid or not auth_token or not from_number:
            relay_url = str(credentials.get("outbound_webhook_url") or config.get("outbound_webhook_url") or "").strip()
            if relay_url:
                safe_url = validate_store_api_url(relay_url)
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.post(
                        safe_url,
                        json={"to": payload.recipient_external_id, "body": payload.text, "thread_id": payload.thread_id},
                    )
                    ok = 200 <= resp.status_code < 300
                    return ChannelDeliveryResult(
                        ok=ok,
                        status="sent" if ok else "failed",
                        external_message_id=f"sms-{uuid.uuid4().hex[:12]}",
                        detail=f"HTTP {resp.status_code}",
                    )
            return ChannelDeliveryResult(
                ok=True,
                status="queued_adapter_stub",
                external_message_id=f"sms-out-{uuid.uuid4().hex[:12]}",
                detail="Twilio credentials not configured; stored in omnichannel thread.",
            )

        url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                url,
                auth=(account_sid, auth_token),
                data={"To": payload.recipient_external_id, "From": from_number, "Body": payload.text},
            )
            ok = 200 <= resp.status_code < 300
            sid = None
            if ok:
                try:
                    sid = resp.json().get("sid")
                except Exception as exc:
                    logger.debug("Twilio response parse skipped: %s", exc)
            return ChannelDeliveryResult(
                ok=ok,
                status="sent" if ok else "failed",
                external_message_id=sid or f"sms-{uuid.uuid4().hex[:12]}",
                detail=f"HTTP {resp.status_code}",
            )


_ADAPTERS: dict[str, ChannelAdapter] = {
    "email": EmailChannelAdapter(),
    "whatsapp": WhatsAppChannelAdapter(),
    "instagram": MetaSocialChannelAdapter("instagram"),
    "facebook": MetaSocialChannelAdapter("facebook"),
    "sms": SmsChannelAdapter(),
}


def get_channel_adapter(channel: str) -> ChannelAdapter:
    key = (channel or "").strip().lower()
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        raise ValueError(f"Unsupported channel adapter: {channel}")
    return adapter
