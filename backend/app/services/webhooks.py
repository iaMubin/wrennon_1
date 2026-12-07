"""SSRF-safe outbound HMAC webhook dispatch, outbox retries & delivery log tracking."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
from typing import Any
import uuid

import httpx
from sqlalchemy.orm import Session

from app.db.models import WebhookDelivery, WebhookEndpoint
from app.db.tenancy import bind_session, current_tenant
from app.logger import logger
from app.security.secrets_box import SecretsUnavailable, decrypt
from app.services.integrations.external_store import validate_store_api_url

MAX_WEBHOOK_ATTEMPTS = 5


def validate_webhook_url(raw_url: str) -> str:
    """Reject private/metadata/non-HTTPS URLs in production using SSRF validator."""
    return validate_store_api_url(raw_url)


def sign_webhook_payload(secret: str, payload_bytes: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


def emit_webhook_event(
    db: Session,
    tenant_id: str,
    event_type: str,
    data: dict[str, Any],
    *,
    event_id: str | None = None,
) -> list[str]:
    """Queue WebhookDelivery rows inside the active DB transaction for matching endpoints."""
    endpoints = (
        db.query(WebhookEndpoint)
        .filter(WebhookEndpoint.tenant_id == tenant_id, WebhookEndpoint.is_active == True)  # noqa: E712
        .all()
    )
    if not endpoints:
        return []

    eid = event_id or str(uuid.uuid4())
    envelope = {
        "event_id": eid,
        "event_type": event_type,
        "tenant_id": tenant_id,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat(),
        "data": data,
    }
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    created_ids: list[str] = []
    for ep in endpoints:
        subscribed = list(ep.events_json or [])
        if "*" not in subscribed and event_type not in subscribed:
            continue
        delivery = WebhookDelivery(
            tenant_id=tenant_id,
            endpoint_id=ep.id,
            event_type=event_type,
            event_id=eid,
            payload_json=envelope,
            status="pending",
            attempts=0,
            next_retry_at=now,
        )
        db.add(delivery)
        db.flush()
        created_ids.append(delivery.id)
    return created_ids


async def deliver_webhook_delivery(
    delivery_id: str,
    tenant_id: str,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Execute one HTTP webhook delivery attempt and record retry/DLQ state."""
    from app.db.session import SessionLocal

    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            delivery = (
                db.query(WebhookDelivery)
                .filter(WebhookDelivery.id == delivery_id, WebhookDelivery.tenant_id == tenant_id)
                .first()
            )
            if not delivery:
                return "not_found"
            endpoint = (
                db.query(WebhookEndpoint)
                .filter(WebhookEndpoint.id == delivery.endpoint_id, WebhookEndpoint.tenant_id == tenant_id)
                .first()
            )
            if not endpoint or not endpoint.is_active:
                delivery.status = "failed"
                delivery.error_message = "Webhook endpoint inactive or deleted"
                db.commit()
                return "inactive"
            target_url = endpoint.url
            try:
                signing_secret = decrypt(endpoint.signing_secret_enc)
            except SecretsUnavailable:
                signing_secret = ""  # nosec B105
            payload_bytes = json.dumps(delivery.payload_json or {}, separators=(",", ":"), default=str).encode("utf-8")
            event_type = delivery.event_type

        headers = {
            "Content-Type": "application/json",
            "X-Wrennon-Event": event_type,
            "X-Wrennon-Delivery-Id": delivery_id,
        }
        if signing_secret:
            headers["X-Wrennon-Signature"] = sign_webhook_payload(signing_secret, payload_bytes)

        status_code: int | None = None
        err_msg: str | None = None
        succeeded = False
        try:
            validate_webhook_url(target_url)
            if http_client is not None:
                resp = await http_client.post(target_url, headers=headers, content=payload_bytes)
            else:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    resp = await client.post(target_url, headers=headers, content=payload_bytes)
            status_code = int(resp.status_code)
            succeeded = 200 <= status_code < 300
            if not succeeded:
                err_msg = f"HTTP {status_code}: {resp.text[:300]}"
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"[:500]
            logger.debug("Outbound webhook delivery failed for id=%s: %s", delivery_id, err_msg)

        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            delivery = (
                db.query(WebhookDelivery)
                .filter(WebhookDelivery.id == delivery_id, WebhookDelivery.tenant_id == tenant_id)
                .first()
            )
            if not delivery:
                return "not_found"
            endpoint = (
                db.query(WebhookEndpoint)
                .filter(WebhookEndpoint.id == delivery.endpoint_id, WebhookEndpoint.tenant_id == tenant_id)
                .first()
            )
            delivery.attempts = int(delivery.attempts or 0) + 1
            delivery.response_status = status_code
            if succeeded:
                delivery.status = "delivered"
                delivery.error_message = None
                delivery.delivered_at = now
                delivery.next_retry_at = None
                if endpoint:
                    endpoint.failure_count = 0
                db.commit()
                return "delivered"

            delivery.error_message = err_msg
            if endpoint:
                endpoint.failure_count = int(endpoint.failure_count or 0) + 1
            if delivery.attempts >= MAX_WEBHOOK_ATTEMPTS:
                delivery.status = "dead_letter"
                delivery.next_retry_at = None
            else:
                delivery.status = "failed"
                backoff_secs = min(900, 15 * (2 ** (delivery.attempts - 1)))
                delivery.next_retry_at = now + datetime.timedelta(seconds=backoff_secs)
            db.commit()
            return delivery.status
    finally:
        current_tenant.set(prev)
