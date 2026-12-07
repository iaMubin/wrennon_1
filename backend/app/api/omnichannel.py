"""Omnichannel Ingress/Egress, Support Teams & Routing, Workflow Rules Engine, Webhooks, Custom AI Tools & Voice APIs."""

from __future__ import annotations

import asyncio
import datetime
from email.parser import BytesParser
from email.policy import default as email_policy
import json
import secrets
from typing import Any, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.access import get_conversation_or_404
from app.auth.dependencies import get_current_agent, get_current_manager
from app.db.models import (
    Agent,
    AiCustomTool,
    CallLog,
    ChannelAccount,
    ContactIdentity,
    Conversation,
    Message,
    Team,
    TeamMember,
    WebhookDelivery,
    WebhookEndpoint,
    WorkflowRule,
)
from app.db.session import SessionLocal, get_db
from app.db.tenancy import bind_session, current_tenant
from app.limiter import limiter
from app.logger import logger
from app.realtime.connection_manager import manager
from app.security.sanitize import MAX_AGENT_MESSAGE_CHARS, sanitize_customer_text
from app.security.secrets_box import SecretsUnavailable, decrypt, encrypt
from app.services.audit import add_audit
from app.services.channels import OutboundChannelPayload, SUPPORTED_CHANNELS, get_channel_adapter
from app.services.channels.email_transport import fetch_unread_imap_emails_sync, validate_email_account_settings
from app.services.channels.ingestion import ingest_inbound_channel_message, resolve_or_create_contact
from app.services.routing import apply_sla_deadline, auto_route_conversation, sweep_sla_breaches
from app.services.webhooks import deliver_webhook_delivery, validate_webhook_url
from app.services.workflow_engine import SUPPORTED_TRIGGERS, evaluate_workflows

router = APIRouter()

_INGRESS_CHANNELS = ("email", "whatsapp", "instagram", "facebook", "sms")
_ROUTING_STRATEGIES = ("round_robin", "least_loaded", "manual")


class ChannelAccountIn(BaseModel):
    channel: str = Field(..., max_length=32)
    name: str = Field(..., min_length=1, max_length=120)
    address_or_id: str = Field(..., min_length=1, max_length=255)
    config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any] = Field(default_factory=dict)
    webhook_secret: Optional[str] = Field(None, max_length=255)
    is_active: bool = True


class OmnichannelReplyIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=MAX_AGENT_MESSAGE_CHARS)
    subject: Optional[str] = Field(None, max_length=480)


class TeamIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    slug: Optional[str] = Field(None, max_length=64)
    routing_strategy: str = Field("round_robin", pattern="^(round_robin|least_loaded|manual)$")
    max_concurrent_per_agent: int = Field(10, ge=1, le=200)
    sla_minutes_override: Optional[int] = Field(None, ge=1, le=10080)


class TeamMemberIn(BaseModel):
    agent_username: str = Field(..., min_length=1, max_length=120)
    skills: list[str] = Field(default_factory=list)
    is_available: bool = True


class WorkflowRuleIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    trigger_event: str = Field(..., max_length=64)
    priority_order: int = Field(100, ge=1, le=10000)
    is_active: bool = True
    conditions: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowRulePatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=160)
    is_active: Optional[bool] = None
    priority_order: Optional[int] = Field(None, ge=1, le=10000)
    conditions: Optional[list[dict[str, Any]]] = None
    actions: Optional[list[dict[str, Any]]] = None


class WorkflowDryRunIn(BaseModel):
    trigger_event: str = Field(..., max_length=64)
    context: dict[str, Any] = Field(default_factory=dict)


class WebhookEndpointIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., min_length=8, max_length=500)
    events: list[str] = Field(default_factory=lambda: ["*"])
    is_active: bool = True


class AiCustomToolIn(BaseModel):
    name: str = Field(..., pattern="^[a-z][a-z0-9_]{1,63}$")
    description: str = Field(..., min_length=3, max_length=500)
    parameters_schema: dict[str, Any] = Field(default_factory=dict)
    endpoint_url: str = Field(..., min_length=8, max_length=500)
    http_method: str = Field("POST", pattern="^(GET|POST|PUT|PATCH)$")
    headers: dict[str, Any] = Field(default_factory=dict)
    requires_confirmation: bool = False
    is_active: bool = True


class AiCustomToolPatch(BaseModel):
    description: Optional[str] = Field(None, min_length=3, max_length=500)
    parameters_schema: Optional[dict[str, Any]] = None
    endpoint_url: Optional[str] = Field(None, min_length=8, max_length=500)
    http_method: Optional[str] = Field(None, pattern="^(GET|POST|PUT|PATCH)$")
    requires_confirmation: Optional[bool] = None
    is_active: Optional[bool] = None


class TranslateIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=3000)
    target_language: str = Field("English", min_length=2, max_length=40)
    source_language: Optional[str] = Field(None, max_length=40)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _serialize_account(acc: ChannelAccount) -> dict[str, Any]:
    return {
        "id": acc.id,
        "channel": acc.channel,
        "name": acc.name,
        "address_or_id": acc.address_or_id,
        "config": dict(acc.config_json or {}),
        "has_credentials": bool(acc.credentials_enc),
        "has_webhook_secret": bool(acc.webhook_secret_enc),
        "is_active": bool(acc.is_active),
        "created_at": acc.created_at.isoformat() if acc.created_at else None,
    }


@router.get("/channels/accounts")
def list_channel_accounts(
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    rows = db.query(ChannelAccount).order_by(ChannelAccount.created_at.desc()).all()
    return {"supported_channels": list(SUPPORTED_CHANNELS), "items": [_serialize_account(r) for r in rows]}


@router.post("/channels/accounts")
def upsert_channel_account(
    payload: ChannelAccountIn,
    request: Request,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    if payload.channel not in _INGRESS_CHANNELS:
        raise HTTPException(status_code=400, detail="Unsupported omnichannel adapter")

    existing = (
        db.query(ChannelAccount)
        .filter(
            ChannelAccount.tenant_id == mgr.tenant_id,
            ChannelAccount.channel == payload.channel,
            ChannelAccount.address_or_id == payload.address_or_id.strip(),
        )
        .first()
    )
    merged_creds: dict[str, Any] = {}
    if existing and existing.credentials_enc:
        try:
            old_creds = json.loads(decrypt(existing.credentials_enc))
            if isinstance(old_creds, dict):
                merged_creds.update(old_creds)
        except (SecretsUnavailable, ValueError) as exc:
            logger.debug("Skipping prior channel credentials merge: %s", exc)
    for k, v in (payload.credentials or {}).items():
        if v is not None and str(v).strip() != "":
            merged_creds[k] = v

    clean_cfg = dict(payload.config or {})
    if payload.channel == "email":
        try:
            clean_cfg, merged_creds = validate_email_account_settings(clean_cfg, merged_creds)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    try:
        creds_enc = encrypt(json.dumps(merged_creds)) if merged_creds else None
        secret_enc = encrypt(payload.webhook_secret.strip()) if payload.webhook_secret else None
    except SecretsUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))

    if existing:
        existing.name = payload.name.strip()
        existing.config_json = clean_cfg
        existing.is_active = bool(payload.is_active)
        if creds_enc is not None:
            existing.credentials_enc = creds_enc
        if secret_enc is not None:
            existing.webhook_secret_enc = secret_enc
        acc = existing
    else:
        acc = ChannelAccount(
            tenant_id=mgr.tenant_id,
            channel=payload.channel,
            name=payload.name.strip(),
            address_or_id=payload.address_or_id.strip(),
            config_json=clean_cfg,
            credentials_enc=creds_enc,
            webhook_secret_enc=secret_enc,
            is_active=bool(payload.is_active),
        )
        db.add(acc)
    add_audit(db, mgr.username, "upsert_channel_account", f"{payload.channel}:{payload.address_or_id}", ip=_client_ip(request))
    db.commit()
    db.refresh(acc)
    return _serialize_account(acc)


def _load_email_account_for_sync(tenant_id: str, account_id: str) -> dict[str, Any] | None:
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            acc = (
                db.query(ChannelAccount)
                .filter(
                    ChannelAccount.id == account_id,
                    ChannelAccount.tenant_id == tenant_id,
                    ChannelAccount.channel == "email",
                    ChannelAccount.is_active == True,  # noqa: E712
                )
                .first()
            )
            if not acc:
                return None
            creds: dict[str, Any] = {}
            if acc.credentials_enc:
                creds = json.loads(decrypt(acc.credentials_enc))
            cfg = dict(acc.config_json or {})
            if acc.address_or_id and not cfg.get("from_email"):
                cfg["from_email"] = acc.address_or_id
            return {
                "id": acc.id,
                "tenant_id": acc.tenant_id,
                "config": cfg,
                "credentials": creds,
            }
    finally:
        current_tenant.set(prev)


async def sync_email_channel_account(
    tenant_id: str,
    account_id: str,
    *,
    background_tasks: BackgroundTasks | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Poll IMAP UNSEEN messages for one email ChannelAccount and ingest into Workspace Inbox."""
    acc = await asyncio.to_thread(_load_email_account_for_sync, tenant_id, account_id)
    if not acc:
        raise LookupError("Active email channel account not found")
    rows, imap_meta = await asyncio.to_thread(
        fetch_unread_imap_emails_sync,
        acc["config"],
        acc["credentials"],
        limit=limit,
    )
    inbound_items = [msg for _uid, msg in rows]
    if not inbound_items:
        return {"status": "ok", "fetched": 0, "processed": 0, "results": [], "imap": imap_meta}

    default_team_id = acc["config"].get("default_team_id")
    auto_ai_reply = bool(acc["config"].get("auto_ai_reply"))
    results, delivery_ids = await asyncio.to_thread(
        _ingest_messages_sync, tenant_id, inbound_items, default_team_id, auto_ai_reply=auto_ai_reply
    )
    for idx, res in enumerate(results):
        if res.get("deduplicated"):
            continue
        preview = inbound_items[idx].text if idx < len(inbound_items) else "New email message"
        ev = {
            "type": "new_message",
            "session_id": res["session_id"],
            "tenant_id": tenant_id,
            "channel": "email",
            "sender": "human",
            "content": preview[:400] or "New email message",
            "is_resolved": False,
            "message_id": res["message_id"],
        }
        if background_tasks is not None:
            background_tasks.add_task(manager.broadcast_to_agents, ev)
        else:
            await manager.broadcast_to_agents(ev)

        if auto_ai_reply and res.get("session_id"):
            from app.services.channels.ai_responder import run_omnichannel_ai_turn

            if background_tasks is not None:
                background_tasks.add_task(
                    run_omnichannel_ai_turn,
                    tenant_id,
                    res["session_id"],
                    "email",
                    account_id,
                    default_team_id,
                )
            else:
                await run_omnichannel_ai_turn(tenant_id, res["session_id"], "email", account_id, default_team_id)

    for did in delivery_ids:
        if background_tasks is not None:
            background_tasks.add_task(deliver_webhook_delivery, did, tenant_id)
        else:
            await deliver_webhook_delivery(did, tenant_id)

    return {
        "status": "ok",
        "fetched": len(inbound_items),
        "processed": len(results),
        "results": results,
        "imap": imap_meta,
    }


@router.post("/channels/accounts/{account_id}/sync-imap")
@limiter.limit("30/minute")
async def sync_channel_account_imap(
    account_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    limit: int = Query(default=25, ge=1, le=100),
    agent: Agent = Depends(get_current_agent),
):
    """Trigger immediate IMAP UNSEEN mailbox sync for an email ChannelAccount."""
    try:
        return await sync_email_channel_account(
            agent.tenant_id,
            account_id,
            background_tasks=background_tasks,
            limit=limit,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except SecretsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP sync failed: {type(exc).__name__}: {exc}"[:280])


@router.delete("/channels/accounts/{account_id}")
def delete_channel_account(
    account_id: str,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    acc = db.query(ChannelAccount).filter(ChannelAccount.id == account_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Channel account not found")
    db.delete(acc)
    add_audit(db, mgr.username, "delete_channel_account", account_id)
    db.commit()
    return {"status": "deleted", "id": account_id}


def _load_channel_account_sync(channel: str, account_id: str) -> dict[str, Any] | None:
    with SessionLocal() as db:
        acc = (
            db.query(ChannelAccount)
            .execution_options(skip_tenant_filter=True)
            .filter(
                ChannelAccount.id == account_id,
                ChannelAccount.channel == channel,
                ChannelAccount.is_active == True,  # noqa: E712
            )
            .first()
        )
        if not acc:
            return None
        secret = None
        if acc.webhook_secret_enc:
            try:
                secret = decrypt(acc.webhook_secret_enc)
            except SecretsUnavailable:
                secret = None
        return {
            "id": acc.id,
            "tenant_id": acc.tenant_id,
            "config": dict(acc.config_json or {}),
            "webhook_secret": secret,
            "require_signature": bool(acc.webhook_secret_enc),
        }


def _ingest_messages_sync(
    tenant_id: str,
    messages: list,
    default_team_id: str | None,
    *,
    auto_ai_reply: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    results: list[dict[str, Any]] = []
    delivery_ids: list[str] = []
    tok = current_tenant.set(tenant_id)
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            for item in messages:
                res = ingest_inbound_channel_message(
                    db,
                    tenant_id,
                    item,
                    default_team_id=default_team_id,
                    auto_ai_reply=auto_ai_reply,
                )
                results.append(res)
            db.commit()
            for r in results:
                if not r.get("deduplicated") and r.get("message_id"):
                    rows = (
                        db.query(WebhookDelivery.id)
                        .filter(
                            WebhookDelivery.tenant_id == tenant_id,
                            WebhookDelivery.status == "pending",
                        )
                        .order_by(WebhookDelivery.created_at.desc())
                        .limit(20)
                        .all()
                    )
                    delivery_ids = [row[0] for row in rows]
                    break
    finally:
        current_tenant.reset(tok)
    return results, delivery_ids


def _parse_form_webhook_payload(content_type: str, raw_body: bytes) -> dict[str, Any]:
    """Parse multipart/form-data (SendGrid/Mailgun) or x-www-form-urlencoded webhooks cleanly."""
    if "application/x-www-form-urlencoded" in content_type:
        decoded = raw_body.decode("utf-8", errors="replace")
        parsed = parse_qs(decoded, keep_blank_values=True)
        return {k: (v[0] if len(v) == 1 else v) for k, v in parsed.items()}

    if "multipart/form-data" in content_type:
        synthetic = (
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="ignore")
            + raw_body
        )
        parsed_msg = BytesParser(policy=email_policy).parsebytes(synthetic)
        if not parsed_msg.is_multipart():
            raise ValueError("Invalid multipart webhook payload")
        out: dict[str, Any] = {}
        atts: list[dict[str, Any]] = []
        for part in parsed_msg.get_payload():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            raw_part = part.get_payload(decode=True) or b""
            if filename:
                atts.append({
                    "filename": str(filename)[:240],
                    "content_type": str(part.get_content_type() or "application/octet-stream")[:120],
                    "size": len(raw_part),
                })
            elif name:
                out[str(name)] = raw_part.decode("utf-8", errors="replace")
        if atts:
            out["attachments"] = atts
        return out

    raise ValueError("Unsupported form content type")


@router.post("/channels/ingest/{channel}/{account_id}")
@limiter.limit("120/minute")
async def ingest_channel_webhook(
    channel: str,
    account_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Public signed omnichannel webhook ingress (Email, WhatsApp, Instagram, Messenger, SMS)."""
    clean_chan = channel.strip().lower()
    if clean_chan not in _INGRESS_CHANNELS:
        raise HTTPException(status_code=404, detail="Unsupported channel")

    raw_body = await request.body()
    account_meta = await asyncio.to_thread(_load_channel_account_sync, clean_chan, account_id)
    if not account_meta:
        raise HTTPException(status_code=404, detail="Channel account not found or inactive")

    adapter = get_channel_adapter(clean_chan)
    hdr_map = {k.lower(): v for k, v in request.headers.items()}
    if account_meta["require_signature"]:
        if not adapter.verify_signature(hdr_map, raw_body, account_meta["webhook_secret"]):
            raise HTTPException(status_code=401, detail="Invalid channel webhook signature")

    ctype = hdr_map.get("content-type", "").lower()
    if "multipart/form-data" in ctype or "application/x-www-form-urlencoded" in ctype:
        try:
            payload = _parse_form_webhook_payload(hdr_map.get("content-type", ctype), raw_body)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid webhook form payload")
    else:
        try:
            payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON webhook payload")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

    inbound_items = adapter.parse_inbound_webhook(hdr_map, payload)
    default_team_id = account_meta["config"].get("default_team_id")
    auto_ai_reply = bool(account_meta["config"].get("auto_ai_reply"))
    tid = account_meta["tenant_id"]
    results, delivery_ids = await asyncio.to_thread(
        _ingest_messages_sync, tid, inbound_items, default_team_id, auto_ai_reply=auto_ai_reply
    )

    for idx, res in enumerate(results):
        if res.get("deduplicated"):
            continue
        msg_preview = inbound_items[idx].text if idx < len(inbound_items) else ""
        background_tasks.add_task(
            manager.broadcast_to_agents,
            {
                "type": "new_message",
                "session_id": res["session_id"],
                "tenant_id": tid,
                "channel": res["channel"],
                "sender": "human",
                "content": (msg_preview or "New omnichannel message")[:400],
                "is_resolved": False,
                "message_id": res["message_id"],
            },
        )
        if auto_ai_reply and res.get("session_id"):
            from app.services.channels.ai_responder import run_omnichannel_ai_turn

            background_tasks.add_task(
                run_omnichannel_ai_turn,
                tid,
                res["session_id"],
                res["channel"],
                account_id,
                default_team_id,
            )
    for did in delivery_ids:
        background_tasks.add_task(deliver_webhook_delivery, did, tid)

    return {"status": "ok", "channel": clean_chan, "processed": len(results), "results": results}


def _prepare_outbound_reply_sync(
    tenant_id: str,
    session_id: str,
    agent_username: str,
    text_body: str,
    subject_override: str | None,
) -> dict[str, Any]:
    tok = current_tenant.set(tenant_id)
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            conv = db.query(Conversation).filter(Conversation.session_id == session_id, Conversation.tenant_id == tenant_id).first()
            if not conv:
                raise HTTPException(status_code=404, detail="Conversation not found")
            chan = getattr(conv, "channel", "web") or "web"
            recipient = conv.customer_email or ""
            if conv.contact_id:
                ident = (
                    db.query(ContactIdentity)
                    .filter(
                        ContactIdentity.tenant_id == tenant_id,
                        ContactIdentity.contact_id == conv.contact_id,
                        ContactIdentity.channel == chan,
                    )
                    .first()
                )
                if ident:
                    recipient = ident.external_id
            if not recipient and conv.external_thread_id and ":" in conv.external_thread_id:
                recipient = conv.external_thread_id.split(":", 1)[1]

            acc = (
                db.query(ChannelAccount)
                .filter(
                    ChannelAccount.tenant_id == tenant_id,
                    ChannelAccount.channel == chan,
                    ChannelAccount.is_active == True,  # noqa: E712
                )
                .first()
            )
            creds: dict[str, Any] = {}
            cfg: dict[str, Any] = {}
            if acc:
                cfg = dict(acc.config_json or {})
                if acc.credentials_enc:
                    try:
                        creds = json.loads(decrypt(acc.credentials_enc))
                    except Exception as exc:
                        logger.debug("Channel credentials decrypt skipped: %s", exc)
                        creds = {}

            msg = Message(
                conversation_id=conv.id,
                sender="agent",
                content=text_body,
                author_username=agent_username,
                channel=chan,
                metadata_json={"subject": subject_override or conv.subject},
            )
            conv.updated_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            db.add(msg)
            db.commit()
            db.refresh(msg)
            return {
                "channel": chan,
                "session_id": conv.session_id,
                "message_id": msg.id,
                "recipient": recipient,
                "thread_id": conv.external_thread_id,
                "subject": subject_override or conv.subject,
                "config": cfg,
                "credentials": creds,
                "resolved": bool(conv.resolved),
            }
    finally:
        current_tenant.reset(tok)


def _lookup_email_reply_headers_sync(tenant_id: str, session_id: str) -> dict[str, str | None]:
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            conv = (
                db.query(Conversation)
                .filter(Conversation.session_id == session_id, Conversation.tenant_id == tenant_id)
                .first()
            )
            last_in = None
            if conv:
                last_in = (
                    db.query(Message)
                    .filter(
                        Message.conversation_id == conv.id,
                        Message.sender == "human",
                        Message.external_message_id.isnot(None),
                    )
                    .order_by(Message.created_at.desc())
                    .first()
                )
            acc = (
                db.query(ChannelAccount)
                .filter(
                    ChannelAccount.tenant_id == tenant_id,
                    ChannelAccount.channel == "email",
                    ChannelAccount.is_active == True,  # noqa: E712
                )
                .order_by(ChannelAccount.updated_at.desc())
                .first()
            )
            return {
                "reply_to_message_id": last_in.external_message_id if last_in else None,
                "from_address": acc.address_or_id if acc else None,
                "sender_name": acc.name if acc else None,
            }
    finally:
        current_tenant.set(prev)


def _record_email_outbound_ids_sync(
    tenant_id: str,
    message_id: str,
    session_id: str,
    external_message_id: str,
    delivery_status: str,
) -> None:
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            conv = db.query(Conversation).filter(Conversation.session_id == session_id, Conversation.tenant_id == tenant_id).first()
            if conv:
                msg = db.query(Message).filter(Message.id == message_id, Message.conversation_id == conv.id).first()
                if msg:
                    msg.external_message_id = external_message_id[:240]
                    md = dict(msg.metadata_json or {})
                    md["delivery_status"] = delivery_status
                    msg.metadata_json = md
                if not conv.external_thread_id:
                    conv.external_thread_id = external_message_id[:240]
                db.commit()
    finally:
        current_tenant.set(prev)


@router.post("/channels/conversations/{session_id}/reply")
async def send_omnichannel_reply(
    session_id: str,
    payload: OmnichannelReplyIn,
    background_tasks: BackgroundTasks,
    agent: Agent = Depends(get_current_agent),
):
    """Send an agent reply and route outbound delivery via the conversation's channel adapter."""
    clean = sanitize_customer_text(payload.content, max_len=MAX_AGENT_MESSAGE_CHARS)
    if not clean.strip():
        raise HTTPException(status_code=422, detail="Reply cannot be empty")

    info = await asyncio.to_thread(
        _prepare_outbound_reply_sync,
        agent.tenant_id,
        session_id,
        agent.username,
        clean,
        payload.subject,
    )

    delivery_status = "sent_ws"
    ext_id: str | None = None
    chan = info["channel"]
    if chan in _INGRESS_CHANNELS:
        email_hdrs = (
            await asyncio.to_thread(_lookup_email_reply_headers_sync, agent.tenant_id, session_id)
            if chan == "email"
            else {}
        )
        adapter = get_channel_adapter(chan)
        res = await adapter.send_outbound(
            info["config"],
            info["credentials"],
            OutboundChannelPayload(
                recipient_external_id=info["recipient"],
                text=clean,
                thread_id=info["thread_id"],
                subject=info["subject"],
                reply_to_message_id=email_hdrs.get("reply_to_message_id"),
                from_address=email_hdrs.get("from_address"),
                sender_name=email_hdrs.get("sender_name"),
            ),
        )
        delivery_status = res.status
        ext_id = res.external_message_id
    else:
        background_tasks.add_task(
            manager.send_to_customer,
            session_id,
            {"reply": clean, "sender": "agent", "name": agent.full_name or agent.username, "message_id": info["message_id"]},
        )

    background_tasks.add_task(
        manager.broadcast_to_agents,
        {
            "type": "new_message",
            "session_id": session_id,
            "tenant_id": agent.tenant_id,
            "channel": chan,
            "sender": "agent",
            "content": clean,
            "is_resolved": info["resolved"],
            "message_id": info["message_id"],
            "author_username": agent.username,
        },
    )
    if chan == "email" and ext_id:
        await asyncio.to_thread(
            _record_email_outbound_ids_sync,
            agent.tenant_id,
            info["message_id"],
            session_id,
            ext_id,
            delivery_status,
        )
    return {
        "status": delivery_status,
        "channel": chan,
        "message_id": info["message_id"],
        "external_message_id": ext_id,
    }


@router.get("/teams")
def list_teams(db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    teams = db.query(Team).order_by(Team.name.asc()).all()
    members = db.query(TeamMember).all()
    by_team: dict[str, list[dict[str, Any]]] = {}
    for m in members:
        by_team.setdefault(m.team_id, []).append({
            "id": m.id,
            "agent_username": m.agent_username,
            "skills": list(m.skills_json or []),
            "is_available": bool(m.is_available),
        })
    return {
        "items": [
            {
                "id": t.id,
                "name": t.name,
                "slug": t.slug,
                "routing_strategy": t.routing_strategy,
                "max_concurrent_per_agent": t.max_concurrent_per_agent,
                "sla_minutes_override": t.sla_minutes_override,
                "members": by_team.get(t.id, []),
            }
            for t in teams
        ]
    }


@router.post("/teams")
def create_team(
    payload: TeamIn,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    if payload.routing_strategy not in _ROUTING_STRATEGIES:
        raise HTTPException(status_code=400, detail="Invalid routing strategy")
    raw_slug = (payload.slug or payload.name).strip().lower().replace(" ", "-")
    slug = "".join(c for c in raw_slug if c.isalnum() or c == "-")[:64] or "team"
    if db.query(Team).filter(Team.tenant_id == mgr.tenant_id, Team.slug == slug).first():
        raise HTTPException(status_code=409, detail="Team slug already exists")
    t = Team(
        tenant_id=mgr.tenant_id,
        name=payload.name.strip(),
        slug=slug,
        routing_strategy=payload.routing_strategy,
        max_concurrent_per_agent=payload.max_concurrent_per_agent,
        sla_minutes_override=payload.sla_minutes_override,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return {
        "id": t.id,
        "name": t.name,
        "slug": t.slug,
        "routing_strategy": t.routing_strategy,
        "max_concurrent_per_agent": t.max_concurrent_per_agent,
        "sla_minutes_override": t.sla_minutes_override,
        "members": [],
    }


@router.post("/teams/{team_id}/members")
def add_team_member(
    team_id: str,
    payload: TeamMemberIn,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    team = db.query(Team).filter(Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    agent_exists = db.query(Agent).filter(Agent.username == payload.agent_username.strip()).first()
    if not agent_exists:
        raise HTTPException(status_code=404, detail="Agent not found")
    member = (
        db.query(TeamMember)
        .filter(TeamMember.team_id == team.id, TeamMember.agent_username == agent_exists.username)
        .first()
    )
    if member:
        member.skills_json = list(payload.skills)
        member.is_available = bool(payload.is_available)
    else:
        member = TeamMember(
            tenant_id=mgr.tenant_id,
            team_id=team.id,
            agent_username=agent_exists.username,
            skills_json=list(payload.skills),
            is_available=bool(payload.is_available),
        )
        db.add(member)
    db.commit()
    return {
        "team_id": team.id,
        "agent_username": member.agent_username,
        "skills": list(member.skills_json or []),
        "is_available": bool(member.is_available),
    }


@router.delete("/teams/{team_id}/members/{agent_username}")
def remove_team_member(
    team_id: str,
    agent_username: str,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    m = db.query(TeamMember).filter(TeamMember.team_id == team_id, TeamMember.agent_username == agent_username).first()
    if not m:
        raise HTTPException(status_code=404, detail="Team member not found")
    db.delete(m)
    db.commit()
    return {"status": "removed"}


@router.post("/teams/{team_id}/route/{session_id}")
def route_conversation_to_team(
    team_id: str,
    session_id: str,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    conv = get_conversation_or_404(db, agent, session_id)
    assigned = auto_route_conversation(db, conv, team_id=team_id)
    if not assigned:
        raise HTTPException(status_code=409, detail="No available team members within concurrent capacity")
    db.commit()
    return {"session_id": conv.session_id, "team_id": conv.team_id, "assigned_agent": assigned}


@router.post("/teams/sla/sweep")
def trigger_sla_sweep(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_manager),
):
    breached = sweep_sla_breaches(db, agent.tenant_id)
    db.commit()
    pending_ids = [
        r[0]
        for r in db.query(WebhookDelivery.id)
        .filter(WebhookDelivery.tenant_id == agent.tenant_id, WebhookDelivery.status == "pending")
        .all()
    ]
    for did in pending_ids:
        background_tasks.add_task(deliver_webhook_delivery, did, agent.tenant_id)
    return {"breached_count": len(breached), "breached": breached}


def _serialize_rule(r: WorkflowRule) -> dict[str, Any]:
    return {
        "id": r.id,
        "name": r.name,
        "trigger_event": r.trigger_event,
        "priority_order": r.priority_order,
        "is_active": bool(r.is_active),
        "conditions": list(r.conditions_json or []),
        "actions": list(r.actions_json or []),
        "execution_count": int(r.execution_count or 0),
        "last_executed_at": r.last_executed_at.isoformat() if r.last_executed_at else None,
    }


@router.get("/workflows/rules")
def list_workflow_rules(db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    rules = db.query(WorkflowRule).order_by(WorkflowRule.priority_order.asc(), WorkflowRule.created_at.asc()).all()
    return {"supported_triggers": list(SUPPORTED_TRIGGERS), "items": [_serialize_rule(r) for r in rules]}


@router.post("/workflows/rules")
def create_workflow_rule(
    payload: WorkflowRuleIn,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    if payload.trigger_event not in SUPPORTED_TRIGGERS:
        raise HTTPException(status_code=400, detail=f"Unsupported trigger_event. Allowed: {list(SUPPORTED_TRIGGERS)}")
    rule = WorkflowRule(
        tenant_id=mgr.tenant_id,
        name=payload.name.strip(),
        trigger_event=payload.trigger_event,
        priority_order=payload.priority_order,
        is_active=payload.is_active,
        conditions_json=payload.conditions,
        actions_json=payload.actions,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return _serialize_rule(rule)


@router.patch("/workflows/rules/{rule_id}")
def update_workflow_rule(
    rule_id: str,
    payload: WorkflowRulePatch,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    rule = db.query(WorkflowRule).filter(WorkflowRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Workflow rule not found")
    if payload.name is not None:
        rule.name = payload.name.strip()
    if payload.is_active is not None:
        rule.is_active = bool(payload.is_active)
    if payload.priority_order is not None:
        rule.priority_order = payload.priority_order
    if payload.conditions is not None:
        rule.conditions_json = payload.conditions
    if payload.actions is not None:
        rule.actions_json = payload.actions
    db.commit()
    db.refresh(rule)
    return _serialize_rule(rule)


@router.delete("/workflows/rules/{rule_id}")
def delete_workflow_rule(
    rule_id: str,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    rule = db.query(WorkflowRule).filter(WorkflowRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Workflow rule not found")
    db.delete(rule)
    db.commit()
    return {"status": "deleted", "id": rule_id}


@router.post("/workflows/rules/test")
def dry_run_workflows(
    payload: WorkflowDryRunIn,
    db: Session = Depends(get_db),
    agent: Agent = Depends(get_current_agent),
):
    matched = evaluate_workflows(
        db,
        agent.tenant_id,
        payload.trigger_event,
        payload.context,
        dry_run=True,
    )
    return {"matched_count": len(matched), "matched": matched}


@router.get("/webhooks/endpoints")
def list_webhook_endpoints(db: Session = Depends(get_db), _mgr: Agent = Depends(get_current_manager)):
    rows = db.query(WebhookEndpoint).order_by(WebhookEndpoint.created_at.desc()).all()
    return {
        "items": [
            {
                "id": ep.id,
                "name": ep.name,
                "url": ep.url,
                "events": list(ep.events_json or []),
                "is_active": bool(ep.is_active),
                "failure_count": int(ep.failure_count or 0),
                "created_at": ep.created_at.isoformat() if ep.created_at else None,
            }
            for ep in rows
        ]
    }


@router.post("/webhooks/endpoints")
def create_webhook_endpoint(
    payload: WebhookEndpointIn,
    request: Request,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    try:
        clean_url = validate_webhook_url(payload.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    raw_secret = f"whsec_{secrets.token_urlsafe(24)}"
    try:
        secret_enc = encrypt(raw_secret)
    except SecretsUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))

    ep = WebhookEndpoint(
        tenant_id=mgr.tenant_id,
        name=payload.name.strip(),
        url=clean_url,
        events_json=list(payload.events or ["*"]),
        signing_secret_enc=secret_enc,
        is_active=bool(payload.is_active),
    )
    db.add(ep)
    add_audit(db, mgr.username, "create_webhook_endpoint", clean_url, ip=_client_ip(request))
    db.commit()
    db.refresh(ep)
    return {
        "id": ep.id,
        "name": ep.name,
        "url": ep.url,
        "events": list(ep.events_json or []),
        "is_active": bool(ep.is_active),
        "signing_secret": raw_secret,
    }


@router.delete("/webhooks/endpoints/{endpoint_id}")
def delete_webhook_endpoint(
    endpoint_id: str,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    ep = db.query(WebhookEndpoint).filter(WebhookEndpoint.id == endpoint_id).first()
    if not ep:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    db.delete(ep)
    db.commit()
    return {"status": "deleted", "id": endpoint_id}


@router.get("/webhooks/deliveries")
def list_webhook_deliveries(
    status: Optional[str] = Query(None, max_length=24),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    q = db.query(WebhookDelivery)
    if status:
        q = q.filter(WebhookDelivery.status == status)
    rows = q.order_by(WebhookDelivery.created_at.desc()).limit(limit).all()
    return {
        "items": [
            {
                "id": d.id,
                "endpoint_id": d.endpoint_id,
                "event_type": d.event_type,
                "event_id": d.event_id,
                "status": d.status,
                "attempts": int(d.attempts or 0),
                "response_status": d.response_status,
                "error_message": d.error_message,
                "delivered_at": d.delivered_at.isoformat() if d.delivered_at else None,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in rows
        ]
    }


@router.post("/webhooks/deliveries/{delivery_id}/retry")
def retry_webhook_delivery(
    delivery_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    d = db.query(WebhookDelivery).filter(WebhookDelivery.id == delivery_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Webhook delivery not found")
    d.status = "pending"
    d.next_retry_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    db.commit()
    background_tasks.add_task(deliver_webhook_delivery, d.id, mgr.tenant_id)
    return {"status": "pending", "id": d.id}


def _serialize_custom_tool(t: AiCustomTool) -> dict[str, Any]:
    return {
        "id": t.id,
        "name": t.name,
        "description": t.description,
        "parameters_schema": dict(t.parameters_schema_json or {}),
        "endpoint_url": t.endpoint_url,
        "http_method": t.http_method,
        "has_headers": bool(t.headers_enc),
        "requires_confirmation": bool(t.requires_confirmation),
        "is_active": bool(t.is_active),
        "execution_count": int(t.execution_count or 0),
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


@router.get("/workflows/ai-tools")
def list_ai_custom_tools(db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    rows = db.query(AiCustomTool).order_by(AiCustomTool.name.asc()).all()
    return {"items": [_serialize_custom_tool(r) for r in rows]}


@router.post("/workflows/ai-tools")
def create_ai_custom_tool(
    payload: AiCustomToolIn,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    try:
        safe_url = validate_webhook_url(payload.endpoint_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if db.query(AiCustomTool).filter(AiCustomTool.tenant_id == mgr.tenant_id, AiCustomTool.name == payload.name).first():
        raise HTTPException(status_code=409, detail="Custom AI tool name already exists")
    hdr_enc = None
    if payload.headers:
        try:
            hdr_enc = encrypt(json.dumps(payload.headers))
        except SecretsUnavailable as e:
            raise HTTPException(status_code=503, detail=str(e))
    row = AiCustomTool(
        tenant_id=mgr.tenant_id,
        name=payload.name,
        description=payload.description.strip(),
        parameters_schema_json=payload.parameters_schema,
        endpoint_url=safe_url,
        http_method=payload.http_method,
        headers_enc=hdr_enc,
        requires_confirmation=bool(payload.requires_confirmation),
        is_active=bool(payload.is_active),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize_custom_tool(row)


@router.patch("/workflows/ai-tools/{tool_id}")
def update_ai_custom_tool(
    tool_id: str,
    payload: AiCustomToolPatch,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    row = db.query(AiCustomTool).filter(AiCustomTool.id == tool_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Custom AI tool not found")
    if payload.endpoint_url is not None:
        try:
            row.endpoint_url = validate_webhook_url(payload.endpoint_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if payload.description is not None:
        row.description = payload.description.strip()
    if payload.parameters_schema is not None:
        row.parameters_schema_json = payload.parameters_schema
    if payload.http_method is not None:
        row.http_method = payload.http_method
    if payload.requires_confirmation is not None:
        row.requires_confirmation = bool(payload.requires_confirmation)
    if payload.is_active is not None:
        row.is_active = bool(payload.is_active)
    db.commit()
    db.refresh(row)
    return _serialize_custom_tool(row)


@router.delete("/workflows/ai-tools/{tool_id}")
def delete_ai_custom_tool(
    tool_id: str,
    db: Session = Depends(get_db),
    _mgr: Agent = Depends(get_current_manager),
):
    row = db.query(AiCustomTool).filter(AiCustomTool.id == tool_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Custom AI tool not found")
    db.delete(row)
    db.commit()
    return {"status": "deleted", "id": tool_id}


@router.post("/channels/translate")
async def translate_channel_message(
    payload: TranslateIn,
    _agent: Agent = Depends(get_current_agent),
):
    from app.services.translation import translate_text

    return await translate_text(payload.text, target_language=payload.target_language, source_language=payload.source_language)


def _ingest_voice_call_sync(tenant_id: str, payload: dict[str, Any], default_team_id: str | None) -> dict[str, Any]:
    import uuid as _uuid

    tok = current_tenant.set(tenant_id)
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            from_num = str(payload.get("From") or payload.get("from_number") or "unknown").strip()
            to_num = str(payload.get("To") or payload.get("to_number") or "").strip() or None
            call_sid = str(payload.get("CallSid") or payload.get("call_sid") or f"call-{_uuid.uuid4().hex[:12]}")[:120]
            status = str(payload.get("CallStatus") or payload.get("status") or "completed").strip().lower()[:32]
            duration = int(payload.get("CallDuration") or payload.get("duration_seconds") or 0)
            rec_url = str(payload.get("RecordingUrl") or payload.get("recording_url") or "").strip()[:500] or None
            transcript = str(payload.get("TranscriptionText") or payload.get("transcript_text") or "").strip() or None

            contact = resolve_or_create_contact(
                db,
                tenant_id,
                channel="sms",
                external_id=from_num,
                phone=from_num if from_num != "unknown" else None,
            )
            conv = Conversation(
                tenant_id=tenant_id,
                session_id=f"voice-{_uuid.uuid4().hex[:16]}",
                customer_email=contact.email,
                contact_id=contact.id,
                channel="voice",
                external_thread_id=call_sid,
                subject=f"Voice Call from {from_num}",
                handoff_active=True,
                team_id=default_team_id,
            )
            db.add(conv)
            db.flush()
            if default_team_id:
                auto_route_conversation(db, conv, team_id=default_team_id)
            apply_sla_deadline(db, conv)

            summary = f"[{status.upper()}] {duration}s call from {from_num}" + (f" - {transcript[:140]}" if transcript else "")
            call_row = CallLog(
                tenant_id=tenant_id,
                conversation_id=conv.id,
                contact_id=contact.id,
                direction=str(payload.get("Direction") or payload.get("direction") or "inbound").lower()[:16],
                from_number=from_num[:40],
                to_number=to_num[:40] if to_num else None,
                external_call_sid=call_sid,
                status=status,
                duration_seconds=max(0, duration),
                recording_url=rec_url,
                transcript_text=transcript,
                summary_text=summary,
            )
            db.add(call_row)
            msg = Message(
                conversation_id=conv.id,
                sender="human",
                content=transcript or summary,
                author_username=from_num,
                channel="voice",
                external_message_id=call_sid,
                metadata_json={"recording_url": rec_url, "duration_seconds": duration, "call_status": status},
            )
            db.add(msg)
            db.commit()
            db.refresh(call_row)
            return {"call_id": call_row.id, "conversation_session_id": conv.session_id, "contact_id": contact.id, "status": status}
    finally:
        current_tenant.reset(tok)


@router.post("/channels/voice/webhook/{account_id}")
@limiter.limit("120/minute")
async def ingest_voice_webhook(
    account_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
):
    raw_body = await request.body()
    acc_meta = await asyncio.to_thread(_load_channel_account_sync, "sms", account_id)
    if not acc_meta:
        acc_meta = await asyncio.to_thread(_load_channel_account_sync, "voice", account_id)
    if not acc_meta:
        raise HTTPException(status_code=404, detail="Voice channel account not found")
    hdr_map = {k.lower(): v for k, v in request.headers.items()}
    if acc_meta["require_signature"]:
        adapter = get_channel_adapter("sms")
        if not adapter.verify_signature(hdr_map, raw_body, acc_meta["webhook_secret"]):
            raise HTTPException(status_code=401, detail="Invalid voice webhook signature")
    try:
        payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    tid = acc_meta["tenant_id"]
    res = await asyncio.to_thread(_ingest_voice_call_sync, tid, payload, acc_meta["config"].get("default_team_id"))
    background_tasks.add_task(
        manager.broadcast_to_agents,
        {
            "type": "new_message",
            "session_id": res["conversation_session_id"],
            "tenant_id": tid,
            "channel": "voice",
            "sender": "human",
            "content": payload.get("TranscriptionText") or f"Voice call ({res['status']})",
            "is_resolved": False,
        },
    )
    return res
