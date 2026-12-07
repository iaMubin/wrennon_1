"""Inbound Omnichannel AI Auto-Reply & Escalation Orchestrator."""

from __future__ import annotations

import asyncio
import datetime
import json
import time
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from app.config import settings
from app.db.models import ChannelAccount, Conversation, Message, Tenant
from app.db.session import SessionLocal
from app.db.tenancy import bind_session, current_tenant
from app.graph.builder import build_graph
from app.graph.state import initial_state
from app.logger import logger
from app.realtime.connection_manager import manager
from app.security.secrets_box import SecretsUnavailable, decrypt
from app.services.analytics import log_resolution
from app.services.channels import OutboundChannelPayload, get_channel_adapter
from app.services.routing import auto_route_conversation
from app.services.turn_telemetry import TurnTelemetryCollector, active_turn_collector, persist_turn_trace_sync
from app.services.webhooks import deliver_webhook_delivery, emit_webhook_event
from app.services.workflow_engine import build_conversation_context, evaluate_workflows


def _load_omnichannel_ai_context_sync(tenant_id: str, session_id: str, channel: str, account_id: str) -> dict[str, Any] | None:
    prev = current_tenant.get()
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            conv = db.query(Conversation).filter(Conversation.session_id == session_id, Conversation.tenant_id == tenant_id).first()
            if not conv or conv.resolved or conv.handoff_active:
                return None
            tenant = db.query(Tenant).execution_options(skip_tenant_filter=True).filter(Tenant.id == tenant_id).first()
            acc = db.query(ChannelAccount).filter(ChannelAccount.id == account_id, ChannelAccount.tenant_id == tenant_id).first()
            msgs = (
                db.query(Message)
                .filter(Message.conversation_id == conv.id, Message.sender.in_(("human", "ai", "agent")))
                .order_by(Message.created_at.asc())
                .limit(12)
                .all()
            )
            creds: dict[str, Any] = {}
            if acc and acc.credentials_enc:
                try:
                    creds = json.loads(decrypt(acc.credentials_enc))
                except (SecretsUnavailable, ValueError):
                    creds = {}
            ext_recipient = conv.customer_email or ""
            reply_to_msg_id: str | None = None
            for m in reversed(msgs):
                md = getattr(m, "metadata_json", None) or {}
                if not ext_recipient or ext_recipient == conv.customer_email:
                    if md.get("sender_external_id"):
                        ext_recipient = str(md["sender_external_id"])
                if not reply_to_msg_id and m.sender == "human" and getattr(m, "external_message_id", None):
                    reply_to_msg_id = str(m.external_message_id)
                if md.get("sender_external_id") and reply_to_msg_id:
                    break
            return {
                "conv_id": conv.id,
                "session_id": conv.session_id,
                "channel": channel,
                "customer_email": conv.customer_email,
                "thread_id": conv.external_thread_id,
                "subject": conv.subject,
                "reply_to_message_id": reply_to_msg_id,
                "from_address": acc.address_or_id if acc else None,
                "sender_name": acc.name if acc else None,
                "team_id": conv.team_id,
                "assigned_agent": conv.assigned_agent,
                "merchant_name": tenant.name if tenant else "Support",
                "ai_config": dict(getattr(tenant, "ai_config", None) or {}) if tenant else {},
                "acc_config": dict(acc.config_json or {}) if acc else {},
                "acc_creds": creds,
                "recipient": ext_recipient,
                "history": [{"sender": m.sender, "content": m.content} for m in msgs],
            }
    finally:
        current_tenant.set(prev)


def _persist_omnichannel_ai_outcome_sync(
    tenant_id: str,
    session_id: str,
    channel: str,
    reply_text: str,
    *,
    handoff_required: bool,
    resolved_required: bool,
    default_team_id: str | None,
) -> tuple[str | None, list[str]]:
    prev = current_tenant.get()
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    delivery_ids: list[str] = []
    msg_id: str | None = None
    try:
        with SessionLocal() as db:
            bind_session(db, tenant_id)
            conv = db.query(Conversation).filter(Conversation.session_id == session_id, Conversation.tenant_id == tenant_id).first()
            if not conv:
                return None, []
            msg = Message(
                conversation_id=conv.id,
                sender="ai",
                content=reply_text,
                author_username="ai:omnichannel",
                channel=channel,
            )
            db.add(msg)
            db.flush()
            msg_id = msg.id
            conv.updated_at = now

            if handoff_required:
                conv.handoff_active = True
                log_resolution(was_autonomous=False)
                if default_team_id and not conv.assigned_agent:
                    auto_route_conversation(db, conv, team_id=default_team_id)
                ctx = build_conversation_context(conv, message_text=reply_text)
                evaluate_workflows(db, tenant_id, "conversation.handoff", ctx, conversation=conv)
                delivery_ids.extend(
                    emit_webhook_event(
                        db,
                        tenant_id,
                        "conversation.handoff",
                        {"session_id": conv.session_id, "channel": channel, "assigned_agent": conv.assigned_agent},
                    )
                )
            elif resolved_required:
                conv.resolved = True
                conv.resolved_at = now
                log_resolution(was_autonomous=True)

            db.commit()
            return msg_id, delivery_ids
    finally:
        current_tenant.set(prev)


async def run_omnichannel_ai_turn(
    tenant_id: str,
    session_id: str,
    channel: str,
    account_id: str,
    default_team_id: str | None = None,
) -> None:
    """Execute LangGraph AI turn for an omnichannel inbound message and dispatch back via adapter."""
    t_start = time.perf_counter()
    ctx = await asyncio.to_thread(_load_omnichannel_ai_context_sync, tenant_id, session_id, channel, account_id)
    if not ctx or not ctx["history"]:
        return
    p1_ms = (time.perf_counter() - t_start) * 1000.0

    state = initial_state(customer_email=ctx["customer_email"], session_id=session_id, tenant_id=tenant_id)
    for h in ctx["history"]:
        if h["sender"] == "human":
            state["messages"].append(HumanMessage(content=h["content"]))
        else:
            state["messages"].append(AIMessage(content=h["content"]))

    collector = TurnTelemetryCollector(
        tenant_id=tenant_id,
        session_id=session_id,
        channel=channel,
        actor_type="omnichannel_ai",
        agent_username=ctx.get("assigned_agent") or "ai:omnichannel",
        phase1_db_ms=p1_ms,
    )
    tok_tid = current_tenant.set(tenant_id)
    tok_col = active_turn_collector.set(collector)
    try:
        graph = build_graph()
        turn_timeout = max(5.0, float(settings.graph_turn_timeout_seconds or 40.0))
        out = await asyncio.wait_for(graph.ainvoke(state), timeout=turn_timeout)
    except asyncio.TimeoutError:
        collector.outcome = "timeout"
        await asyncio.to_thread(
            persist_turn_trace_sync,
            collector,
            total_ms=(time.perf_counter() - t_start) * 1000.0,
        )
        logger.warning("Omnichannel AI turn timed out after %.1fs for %s (%s)", turn_timeout, session_id, channel)
        return
    except Exception as exc:
        collector.outcome = "error"
        await asyncio.to_thread(
            persist_turn_trace_sync,
            collector,
            total_ms=(time.perf_counter() - t_start) * 1000.0,
        )
        logger.warning("Omnichannel AI turn failed for %s (%s): %s", session_id, channel, exc)
        return
    finally:
        active_turn_collector.reset(tok_col)
        current_tenant.reset(tok_tid)

    reply_text = str(out["messages"][-1].content or "").strip() if out.get("messages") else ""
    if not reply_text:
        return

    handoff_req = bool(out.get("handoff_requested"))
    resolved_req = bool(out.get("resolved_required"))

    t_p3 = time.perf_counter()
    msg_id, delivery_ids = await asyncio.to_thread(
        _persist_omnichannel_ai_outcome_sync,
        tenant_id,
        session_id,
        channel,
        reply_text,
        handoff_required=handoff_req,
        resolved_required=resolved_req,
        default_team_id=default_team_id,
    )
    collector.phase3_db_ms = (time.perf_counter() - t_p3) * 1000.0
    outcome = "handoff" if handoff_req else ("resolved" if resolved_req else "ok")
    await asyncio.to_thread(
        persist_turn_trace_sync,
        collector,
        total_ms=(time.perf_counter() - t_start) * 1000.0,
        outcome=outcome,
    )

    if ctx["recipient"]:
        adapter = get_channel_adapter(channel)
        await adapter.send_outbound(
            ctx["acc_config"],
            ctx["acc_creds"],
            OutboundChannelPayload(
                recipient_external_id=ctx["recipient"],
                text=reply_text,
                thread_id=ctx["thread_id"],
                subject=ctx["subject"],
                reply_to_message_id=ctx.get("reply_to_message_id"),
                from_address=ctx.get("from_address"),
                sender_name=ctx.get("sender_name"),
            ),
        )

    await manager.broadcast_to_agents({
        "type": "new_message",
        "session_id": session_id,
        "tenant_id": tenant_id,
        "channel": channel,
        "sender": "ai",
        "content": reply_text,
        "is_resolved": resolved_req,
        "message_id": msg_id,
    })

    for did in delivery_ids:
        await deliver_webhook_delivery(did, tenant_id)
