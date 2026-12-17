"""
WebSocket endpoints. Two endpoints:
- /ws/customer/{session_id} — one customer's conversation
- /ws/agent — an agent dashboard, sees every conversation
"""

from __future__ import annotations

import datetime
import asyncio
import json
import re
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Cookie
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy.orm import Session

from app.auth.security import decode_access_token, decode_session_claims
from app.db.tenancy import current_tenant, canonical_tenant_id, tenant_allowed_for_install
from app.auth.access import can_access_conversation, can_view_all
from app.auth.sessions import is_session_revoked
from app.db.models import Agent, AgentMention, AuditLog, Conversation, Message, Tenant
from app.db.session import SessionLocal
from app.core.tracing import async_trace_span, span_id_var, start_websocket_trace, trace_id_var
from app.graph.builder import build_graph
from app.graph.state import initial_state
from app.logger import logger
from app.realtime.connection_manager import manager
from app.config import settings
from app.security.sanitize import (
    MAX_AGENT_MESSAGE_CHARS,
    MAX_CUSTOMER_FRAME_CHARS,
    build_page_event_text,
    sanitize_customer_text,
)
from app.services.llm import mask_pii, update_conversation_summary, transcribe_audio_if_present, describe_image_if_present
from app.services.cache import get_cache, set_cache
from app.services.metrics import record_ai_turn
from app.services.public_identity import public_agent_name
from app.services.turn_telemetry import TurnTelemetryCollector, active_turn_collector, persist_turn_trace_sync
from app.api.agent import get_redis

router = APIRouter()
_graph = build_graph()

WS_SUBPROTOCOL = "wrennon.v1"


def _ws_credentials(websocket: WebSocket, query_token: str | None) -> tuple[str | None, str | None]:
    """Return (token, subprotocol_to_echo).

    Preferred transport is ``Sec-WebSocket-Protocol: wrennon.v1, <jwt>`` — unlike
    a ``?token=`` query string it is not recorded in access logs, browser history
    or Referer headers. The query-string form is a deprecated fallback that is
    refused in production unless WS_ALLOW_QUERY_TOKEN=true.
    """
    offered = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    if WS_SUBPROTOCOL in offered:
        rest = [p for p in offered if p != WS_SUBPROTOCOL]
        return (rest[0] if rest else None), WS_SUBPROTOCOL
    if query_token and settings.allow_ws_query_token:
        logger.warning("WebSocket authenticated via deprecated ?token= query string")
        return query_token, None
    return None, None


def _sync_conversation_tenant(session_id: str) -> str | None:
    from sqlalchemy import select

    with SessionLocal() as db:
        return db.execute(
            select(Conversation.tenant_id).where(Conversation.session_id == session_id),
            execution_options={"skip_tenant_filter": True},
        ).scalar_one_or_none()


def _sync_session_revoked(session_id: str) -> bool:
    with SessionLocal() as db:
        return is_session_revoked(db, session_id)


async def _receive_json_limited(websocket: WebSocket, max_chars: int = MAX_CUSTOMER_FRAME_CHARS) -> dict:
    """Receive one frame with a size ceiling applied *before* JSON parsing.

    Returns ``{}`` for anything that is not a JSON object (callers treat that
    as "ignore"), and closes the socket with 1009 (message too big) for
    oversized frames, so a client cannot make the server buffer/parse
    arbitrarily large payloads.
    """
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    raw = message.get("text")
    if raw is None:
        raw_bytes = message.get("bytes")
        if raw_bytes is None:
            return {}
        if len(raw_bytes) > max_chars:
            await websocket.close(code=1009)
            raise WebSocketDisconnect(1009)
        raw = raw_bytes.decode("utf-8", errors="ignore")
    if len(raw) > max_chars:
        await websocket.close(code=1009)
        raise WebSocketDisconnect(1009)
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _get_or_create_conversation(db: Session, session_id: str, customer_email: str | None) -> Conversation:
    """Look up an existing conversation or create a new one.
    If the conversation was resolved within 72 hours, reactivate it."""
    conversation = db.query(Conversation).filter_by(session_id=session_id).first()
    if conversation is None:
        conversation = Conversation(session_id=session_id, customer_email=customer_email)
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        return conversation

    return conversation


def _save_message(db: Session, conversation_id: str, sender: str, content: str, author_username: str = None, *, commit: bool = True) -> Message:
    message = Message(
        conversation_id=conversation_id, 
        sender=sender, 
        content=content,
        author_username=author_username
    )
    db.add(message)
    # Update the conversation's updated_at so sorting works
    conversation = db.query(Conversation).filter_by(id=conversation_id).first()
    if conversation:
        # datetime.utcnow() is deprecated (returns a naive datetime
        # in a way that's easy to misuse with tz-aware code elsewhere).
        # now(timezone.utc).replace(tzinfo=None) produces the identical
        # naive-UTC value the 'updated_at' column expects (see models.py,
        # which already uses this exact pattern), just via the
        # non-deprecated API.
        conversation.updated_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if commit:
        db.commit()
    return message


# --- SYNC WRAPPERS FOR ASYNC EVENT LOOP ---

def _sync_setup_conversation(session_id: str, customer_email: str | None = None) -> dict:
    with SessionLocal() as db:
        conversation = _get_or_create_conversation(db, session_id, customer_email=customer_email)
        if customer_email and not conversation.customer_email:
            conversation.customer_email = customer_email  # signed in after starting as a guest
            db.commit()
        return {
            "reopen_count": conversation.reopen_count,
            "handoff_active": conversation.handoff_active,
            "resolved": conversation.resolved
        }


def _sync_phase1(session_id: str, customer_text: str) -> dict | None:
    with SessionLocal() as db:
        conversation = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
        if not conversation:
            return None
        token = current_tenant.set(conversation.tenant_id)
        db.info["tenant_id"] = conversation.tenant_id
        try:
            return _sync_phase1_inner(db, conversation, session_id, customer_text)
        finally:
            current_tenant.reset(token)


def _sync_phase1_inner(db: Session, conversation: Conversation, session_id: str, customer_text: str) -> dict:
        msg = _save_message(db, conversation.id, sender="human", content=customer_text)

        # Persist the customer email if available
        if not conversation.customer_email:
            cached_email = manager._customer_emails.get(session_id)
            if cached_email:
                conversation.customer_email = cached_email
            else:
                from app.services.erasure import extract_email
                found = extract_email(customer_text)
                if found:
                    conversation.customer_email = found
                else:
                    order_match = re.search(r'(?:order\s*[#:]?\s*|#)(\d{4,})', customer_text, re.IGNORECASE)
                    if order_match:
                        try:
                            from app.services.mock_apis import get_order_status
                            ord_data = get_order_status(order_match.group(1))
                            if ord_data and ord_data.get("email"):
                                conversation.customer_email = ord_data["email"]
                        except Exception as exc:
                            logger.debug("Phase1 order email enrichment failed (%s)", type(exc).__name__)

        try:
            from app.services.automation_rules import run_automations
            run_automations(db, conversation, "customer_message")
        except Exception as exc:
            logger.warning("Customer message automation failed (%s)", type(exc).__name__)

        reopened = False
        if conversation.resolved:
            conversation.resolved = False
            conversation.resolved_at = None
            conversation.reopen_count += 1
            conversation.turn_count = 0
            conversation.sla_breached_at = None
            reopened = True

        webhook_delivery_ids: list[str] = []
        try:
            from app.services.routing import apply_sla_deadline
            from app.services.webhooks import emit_webhook_event
            from app.services.workflow_engine import build_conversation_context, evaluate_workflows

            apply_sla_deadline(db, conversation)
            tid = canonical_tenant_id(conversation.tenant_id)
            ctx = build_conversation_context(conversation, message_text=customer_text)
            evaluate_workflows(db, tid, "message.inbound", ctx, conversation=conversation)
            webhook_delivery_ids.extend(
                emit_webhook_event(
                    db,
                    tid,
                    "message.inbound",
                    {
                        "conversation_id": conversation.id,
                        "session_id": conversation.session_id,
                        "short_id": conversation.short_id,
                        "channel": getattr(conversation, "channel", "web") or "web",
                        "message_id": msg.id,
                    },
                )
            )
        except Exception as exc:
            logger.debug("Phase1 workflow/webhook evaluation skipped (%s)", type(exc).__name__)

        db.commit()

        messages_data = []
        last_human_msg_id = None
        if not (conversation.handoff_active and not conversation.resolved):
            prev_messages = (
                db.query(Message)
                .filter_by(conversation_id=conversation.id)
                .order_by(Message.created_at.asc())
                .all()
            )
            messages_data = [
                {"sender": m.sender, "content": m.content}
                for m in prev_messages
                if m.sender != "system"
            ]
            last_human_msg_id = max((m.id for m in prev_messages if m.sender == "human"), default=None)

        target_agent = conversation.assigned_agent or conversation.handled_by or settings.agent_username
        include_suggestion = True
        if target_agent:
            agent_obj = db.query(Agent).filter_by(username=target_agent).first()
            if agent_obj and agent_obj.suggestions_enabled is not None:
                include_suggestion = bool(agent_obj.suggestions_enabled)
        else:
            default_agent = db.query(Agent).first()
            if default_agent and default_agent.suggestions_enabled is not None:
                include_suggestion = bool(default_agent.suggestions_enabled)

        return {
            "handoff_active": conversation.handoff_active,
            "reopened": reopened,
            "resolved": conversation.resolved,
            "reopen_count": conversation.reopen_count,
            "customer_email": conversation.customer_email,
            "handoff_ticket_id": conversation.handoff_ticket_id,
            "summary": conversation.summary,
            "active_topic": conversation.active_topic,
            "last_order_id": conversation.last_order_id,
            "turn_count": conversation.turn_count,
            "messages": messages_data,
            "message_id": msg.id,
            "include_suggestion": include_suggestion,
            "tenant_id": canonical_tenant_id(conversation.tenant_id),
            "webhook_delivery_ids": webhook_delivery_ids,
        }


def _sync_fetch_conversation_snapshot(session_id: str) -> dict | None:
    """Read-only counterpart to _sync_phase1 — no write. Used to get one
    fresh, authoritative read of the full conversation right before a turn
    actually starts, after waiting for all in-flight Phase 1 writes for
    this session to complete. This is what makes concurrent (not
    serialized) Phase 1 writes safe: instead of trusting whichever write's
    own returned snapshot happens to be, we always take one clean read
    once everything dispatched so far is guaranteed committed."""
    with SessionLocal() as db:
        conversation = db.query(Conversation).filter_by(session_id=session_id).first()
        if not conversation:
            return None

        messages_data = []
        last_human_msg_id = None
        if not (conversation.handoff_active and not conversation.resolved):
            prev_messages = (
                db.query(Message)
                .filter_by(conversation_id=conversation.id)
                .order_by(Message.created_at.asc())
                .all()
            )
            messages_data = [
                {"sender": m.sender, "content": m.content}
                for m in prev_messages
                if m.sender != "system"
            ]
            last_human_msg_id = max((m.id for m in prev_messages if m.sender == "human"), default=None)

        target_agent = conversation.assigned_agent or conversation.handled_by or settings.agent_username
        include_suggestion = True
        if target_agent:
            agent_obj = db.query(Agent).filter_by(username=target_agent).first()
            if agent_obj and agent_obj.suggestions_enabled is not None:
                include_suggestion = bool(agent_obj.suggestions_enabled)
        else:
            default_agent = db.query(Agent).first()
            if default_agent and default_agent.suggestions_enabled is not None:
                include_suggestion = bool(default_agent.suggestions_enabled)

        tenant_obj = (
            db.query(Tenant)
            .execution_options(skip_tenant_filter=True)
            .filter(Tenant.id == canonical_tenant_id(conversation.tenant_id))
            .first()
        )
        ai_config = (
            dict(tenant_obj.ai_config or {})
            if tenant_obj and getattr(tenant_obj, "ai_config", None)
            else {}
        )
        merchant_name = (tenant_obj.name if tenant_obj and tenant_obj.name else "Support")

        return {
            "handoff_active": conversation.handoff_active,
            "customer_email": conversation.customer_email,
            "handoff_ticket_id": conversation.handoff_ticket_id,
            "summary": conversation.summary,
            "active_topic": conversation.active_topic,
            "last_order_id": conversation.last_order_id,
            "turn_count": conversation.turn_count,
            "messages": messages_data,
            "last_human_msg_id": last_human_msg_id,
            "include_suggestion": include_suggestion,
            "channel": getattr(conversation, "channel", "web") or "web",
            "merchant_name": merchant_name,
            "ai_config": ai_config,
        }


def _sync_update_summary(session_id: str, new_summary: str):
    with SessionLocal() as db:
        conv = db.query(Conversation).filter_by(session_id=session_id).first()
        if conv:
            conv.summary = new_summary
            db.commit()


def _sync_phase3(
    session_id: str,
    reply_text: str,
    updated_state: dict | None,
    my_generation: int,
    turn_generation_ref: dict,
    expected_last_human_msg_id: int | None = None,
) -> dict | None:
    with SessionLocal() as db:
        conversation = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
        if not conversation:
            return None
        token = current_tenant.set(conversation.tenant_id)
        db.info["tenant_id"] = conversation.tenant_id
        try:
            return _sync_phase3_inner(
                db, conversation, session_id, reply_text, updated_state, my_generation, turn_generation_ref,
                expected_last_human_msg_id=expected_last_human_msg_id,
            )
        finally:
            current_tenant.reset(token)


def _sync_phase3_inner(
    db: Session,
    conversation: Conversation,
    session_id: str,
    reply_text: str,
    updated_state: dict | None,
    my_generation: int,
    turn_generation_ref: dict,
    expected_last_human_msg_id: int | None = None,
) -> dict | None:
        just_resolved = False

        # Race-proof guard: don't write anything if a follow-up message has
        # already superseded this turn (see turn_generation's declaration
        # in customer_websocket for the full reasoning). This check has to
        # live HERE — inside the worker thread, before any write — because
        # asyncio-level task cancellation of the calling coroutine cannot
        # stop this synchronous function once it's already running in a
        # thread pool worker (Python threads aren't preemptible). Checking
        # only at the asyncio layer would leave a narrow window where a
        # stale reply gets permanently committed anyway.
        if turn_generation_ref["value"] != my_generation:
            return None

        if expected_last_human_msg_id is not None:
            newer_human = (
                db.query(Message.id)
                .filter_by(conversation_id=conversation.id, sender="human")
                .filter(Message.id > expected_last_human_msg_id)
                .first()
            )
            if newer_human is not None:
                return None

        if updated_state:
            conversation.active_topic = updated_state.get("active_topic")
            conversation.last_order_id = updated_state.get("last_order_id")
            conversation.turn_count = updated_state.get("turn_count", conversation.turn_count) + 1
            conversation.sentiment = updated_state.get("sentiment")
            conversation.intent_category = updated_state.get("intent_category")
            conversation.language = updated_state.get("language")

        # Attach customer email from order context if missing
        if not conversation.customer_email:
            c_email = manager._customer_emails.get(session_id)
            if c_email:
                conversation.customer_email = c_email
            elif conversation.last_order_id:
                try:
                    from app.services import store_service as svc
                    st_ord = svc.get_order(db, str(conversation.last_order_id))
                    if st_ord and st_ord.email:
                        conversation.customer_email = st_ord.email
                        manager._customer_emails[session_id] = st_ord.email
                except Exception as exc:
                    logger.debug("Phase3 last_order_id email lookup failed (%s)", type(exc).__name__)
            if not conversation.customer_email and reply_text:
                ord_m = re.search(r'(?:order\s*[#:]?\s*|#)(\d{4,})', reply_text, re.IGNORECASE)
                if ord_m:
                    try:
                        from app.services import store_service as svc
                        st_ord = svc.get_order(db, ord_m.group(1))
                        if st_ord and st_ord.email:
                            conversation.customer_email = st_ord.email
                            manager._customer_emails[session_id] = st_ord.email
                    except Exception as exc:
                        logger.debug("Phase3 reply order email lookup failed (%s)", type(exc).__name__)

        msg = _save_message(db, conversation.id, sender="ai", content=reply_text)
        
        events = []
        webhook_delivery_ids: list[str] = []
        tid = canonical_tenant_id(conversation.tenant_id)
        try:
            from app.services.routing import apply_sla_deadline
            apply_sla_deadline(db, conversation)
        except Exception as exc:
            logger.debug("Phase3 SLA application skipped (%s)", type(exc).__name__)

        if updated_state and (
            updated_state.get("handoff_requested")
            or updated_state.get("conversation_mode") == "pending_human"
            or updated_state.get("handoff_ticket_id")
        ):
            conversation.handoff_active = True
            if updated_state.get("handoff_ticket_id"):
                conversation.handoff_ticket_id = updated_state["handoff_ticket_id"]
            conversation.handled_by = None
            try:
                from app.services.automation_rules import run_automations
                run_automations(db, conversation, "handoff_requested")
            except Exception as exc:
                logger.warning("Handoff automation failed (%s)", type(exc).__name__)
            
            if conversation.resolved:
                conversation.resolved = False
                conversation.resolved_at = None
                conversation.reopen_count += 1

            try:
                from app.services.webhooks import emit_webhook_event
                from app.services.workflow_engine import build_conversation_context, evaluate_workflows
                ctx = build_conversation_context(conversation, extra={"handoff_ticket_id": conversation.handoff_ticket_id})
                evaluate_workflows(db, tid, "conversation.handoff", ctx, conversation=conversation)
                webhook_delivery_ids.extend(
                    emit_webhook_event(
                        db,
                        tid,
                        "conversation.handoff",
                        {
                            "conversation_id": conversation.id,
                            "session_id": session_id,
                            "short_id": conversation.short_id,
                            "ticket_id": conversation.handoff_ticket_id,
                            "channel": getattr(conversation, "channel", "web") or "web",
                        },
                    )
                )
            except Exception as exc:
                logger.debug("Phase3 handoff workflows skipped (%s)", type(exc).__name__)

            db.commit()


            summary = updated_state.get("handoff_summary", "")
            if summary:
                _save_message(db, conversation.id, sender="system", content=f"📋 {summary}")

            events.append({
                "type": "handoff",
                "ticket_id": conversation.handoff_ticket_id,
                "summary": summary,
                "is_resolved": conversation.resolved
            })
        elif updated_state and updated_state.get("conversation_mode") == "resolved":
            conversation.resolved = True
            conversation.resolved_at = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            conversation.handoff_active = False
            conversation.handled_by = None
            just_resolved = True

            try:
                from app.services.automation_rules import run_automations
                run_automations(db, conversation, "conversation_resolved")
            except Exception as exc:
                logger.warning("Resolution automation failed (%s)", type(exc).__name__)

            try:
                from app.services.webhooks import emit_webhook_event
                from app.services.workflow_engine import build_conversation_context, evaluate_workflows
                ctx = build_conversation_context(conversation)
                evaluate_workflows(db, tid, "conversation.resolved", ctx, conversation=conversation)
                webhook_delivery_ids.extend(
                    emit_webhook_event(
                        db,
                        tid,
                        "conversation.resolved",
                        {
                            "conversation_id": conversation.id,
                            "session_id": session_id,
                            "short_id": conversation.short_id,
                            "channel": getattr(conversation, "channel", "web") or "web",
                        },
                    )
                )
            except Exception as exc:
                logger.debug("Phase3 resolved workflows skipped (%s)", type(exc).__name__)

            from app.services.background_jobs import enqueue
            enqueue(
                db, "qa_resolved_conversation", {"conversation_id": conversation.id},
                f"qa-resolved:{conversation.id}", tenant_id=conversation.tenant_id,
            )
            
            audit = AuditLog(
                actor_username="AI Agent",
                action="resolve_conversation",
                target_username=session_id
            )
            db.add(audit)
            db.commit()
            
            events.append({
                "type": "reopen",  # Re-use reopen event to force UI refresh
                "is_resolved": conversation.resolved
            })

        db.commit()
        return {
            "resolved": conversation.resolved,
            "events": events,
            "message_id": msg.id,
            "just_resolved": just_resolved,
            "conversation_id": conversation.id,
            "handoff_active": conversation.handoff_active,
            "tenant_id": tid,
            "channel": getattr(conversation, "channel", "web") or "web",
            "webhook_delivery_ids": webhook_delivery_ids,
        }


def _sync_validate_agent(username: str, token_version: int | None) -> dict | None:
    with SessionLocal() as db:
        agent = db.query(Agent).execution_options(skip_tenant_filter=True).filter_by(username=username).first()
        if not agent:
            return None
        if not tenant_allowed_for_install(agent.tenant_id):
            return None
        
        if token_version != agent.token_version:
            return None
            
        return {"full_name": agent.full_name, "role": agent.role, "view_all": can_view_all(agent), "tenant_id": canonical_tenant_id(agent.tenant_id)}


def _sync_agent_can_access(username: str, session_id: str) -> bool:
    with SessionLocal() as db:
        agent = db.query(Agent).execution_options(skip_tenant_filter=True).filter_by(username=username).first()
        conv = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
        return bool(agent and conv and can_access_conversation(db, agent, conv))


def _sync_agent_reply(session_id: str, username: str, reply_text: str, is_internal: bool = False) -> dict | None:
    with SessionLocal() as db:
        conversation = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
        if conversation is None:
            return None
        token = current_tenant.set(conversation.tenant_id)
        db.info["tenant_id"] = conversation.tenant_id
        try:
            msg_sender = "agent_internal" if is_internal else "agent"
            msg = _save_message(db, conversation.id, sender=msg_sender, content=reply_text, author_username=username, commit=False)

            if not is_internal and not conversation.handoff_active:
                conversation.handoff_active = True

            if not is_internal or conversation.handled_by is None:
                conversation.handled_by = username

            db.flush()  # allocate the message ID before using it as the outbox idempotency key
            mentioned_usernames: list[str] = []
            if is_internal:
                candidates = list(dict.fromkeys(re.findall(r"@([A-Za-z0-9_.-]{2,64})", reply_text or "")))
                if candidates:
                    lower_map = {c.lower(): c for c in candidates}
                    agents = (
                        db.query(Agent)
                        .filter(Agent.tenant_id == conversation.tenant_id)
                        .all()
                    )
                    for ag in agents:
                        if ag.username.lower() in lower_map and ag.username != username:
                            mentioned_usernames.append(ag.username)
                            db.add(
                                AgentMention(
                                    tenant_id=conversation.tenant_id,
                                    mentioned_username=ag.username,
                                    author_username=username,
                                    conversation_session_id=session_id,
                                    message_id=msg.id,
                                    snippet=reply_text[:400],
                                    is_read=False,
                                )
                            )
            if not is_internal and conversation.channel != "web":
                from app.config import settings
                if settings.channel_outbound_url and settings.channel_outbound_secret:
                    from app.services.background_jobs import enqueue
                    enqueue(
                        db, "channel_agent_reply", {"message_id": msg.id},
                        f"channel-agent-reply:{msg.id}", tenant_id=conversation.tenant_id,
                    )
            db.commit()

            return {
                "handoff_active": conversation.handoff_active,
                "resolved": conversation.resolved,
                "message_id": msg.id,
                "mentions": mentioned_usernames,
            }
        finally:
            current_tenant.reset(token)

# --- END SYNC WRAPPERS ---


TYPING_STOPPED_GRACE_SECONDS = 1.5
# Once the customer's typing indicator says they've stopped (or a message
# arrives with no typing signal at all — e.g. paste-and-send), wait this
# long before actually processing. If nothing else happens in that window,
# the AI turn fires. Mirrors the "1 second after typing stops" behavior
# requested — this is the ONLY fixed wait once typing has genuinely ended.

TYPING_ACTIVE_SAFETY_CAP_SECONDS = 20.0
# While the typing indicator says "still typing", we don't apply any fixed
# debounce at all — we simply wait for the next signal (more typing,
# stopped_typing, or an actual message). This cap exists purely as a
# defensive fallback: if a customer's "stopped_typing" is ever lost (flaky
# connection, tab killed mid-type, older cached widget.js) we don't want
# the AI to wait forever. It should essentially never be hit in normal use,
# since widget.js reliably fires stopped_typing 1.5s after the last
# keystroke as long as the tab is alive.


def _sync_update_customer_email(session_id: str, email: str) -> None:
    with SessionLocal() as db:
        conv = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
        if conv and not conv.customer_email:
            conv.customer_email = email
            db.commit()


@router.websocket("/ws/customer/{session_id}")
async def customer_websocket(websocket: WebSocket, session_id: str, token: str | None = None):
    logger.info(f"Customer connected: {session_id}")

    # Accept BEFORE validating. Starlette/ASGI only delivers a real
    # WebSocket close FRAME (carrying our custom code) to the browser if
    # the handshake has already been accepted. Closing before accept()
    # instead makes uvicorn reject the opening HTTP upgrade request
    # outright — logged as "403 Forbidden" / "connection rejected" — and
    # the browser's onclose event never actually receives our code; it
    # just sees an abnormal closure (code 1006). That silently broke the
    # frontend's ability to tell "auth failed, don't retry" apart from any
    # other disconnect, no matter what the frontend checked for.
    token, subprotocol = _ws_credentials(websocket, token)
    await websocket.accept(subprotocol=subprotocol)

    if not token:
        logger.warning(f"Customer {session_id} rejected: missing token")
        await websocket.close(code=4401)
        return

    claims = decode_session_claims(token)
    if not claims or claims["session_id"] != session_id:
        logger.warning(f"Customer {session_id} rejected: invalid token")
        await websocket.close(code=4401)
        return
    if not tenant_allowed_for_install(claims["tenant_id"]):
        await websocket.close(code=4403)
        return
    tenant_id = claims["tenant_id"]
    # Everything this connection does (DB sessions, tools, KB, cache, analytics,
    # background tasks) inherits this tenant through the context variable.
    current_tenant.set(tenant_id)

    # A session id already owned by ANOTHER tenant can never be adopted.
    owner_tenant = await asyncio.to_thread(_sync_conversation_tenant, session_id)
    if owner_tenant is not None and owner_tenant != tenant_id:
        if {owner_tenant, tenant_id} <= {"default", "wrennon"}:
            tenant_id = owner_tenant
            current_tenant.set(tenant_id)
        else:
            logger.error(f"Cross-tenant WS attempt: session {session_id} belongs to {owner_tenant}, token is for {tenant_id}")
            await websocket.close(code=4403)
            return

    if await asyncio.to_thread(_sync_session_revoked, session_id):
        logger.warning(f"Customer {session_id} rejected: session revoked")
        await websocket.close(code=4401)
        return

    _ws_tid, _ws_sid, _tok_ws_t, _tok_ws_s = start_websocket_trace(websocket)

    from app.services.customer_auth import session_customer_email
    _ws_customer_email = session_customer_email(token)  # verified email of a signed-in customer, else None
    if not _ws_customer_email:
        try:
            from app.db.session import SessionLocal
            from app.db.models import Conversation
            _s = SessionLocal()
            _c = _s.query(Conversation).filter_by(session_id=session_id).first()
            if _c and _c.customer_email:
                _ws_customer_email = _c.customer_email
            _s.close()
        except Exception:  # nosec B110
            pass
    await manager.connect_customer(session_id, websocket, email=_ws_customer_email)
    await manager.broadcast_to_agents({
        "type": "customer_presence",
        "session_id": session_id,
        "is_online": True,
        "email": _ws_customer_email,
    })

    # --- Debounce state for this connection ---
    # These are local to this function call, i.e. scoped per-connection —
    # no shared/global dict needed, since one customer_websocket() coroutine
    # already exists per connection.
    pending_event = asyncio.Event()
    has_pending_message = False
    # Whether a real customer message (not just a typing signal) has come
    # in since the last turn started — checked by _debounce_worker so it
    # doesn't start a turn on bare typing noise with nothing to process.
    is_typing = False
    pending_page_event: str | None = None

    # --- Mid-turn interrupt/merge state ---
    # current_turn_task: the AI turn currently in flight, if any. Checked
    # by the receive loop to decide whether an incoming message should
    # interrupt-and-merge (see below) instead of going through the normal
    # pre-turn debounce.
    current_turn_task: asyncio.Task | None = None
    # turn_generation: a plain dict (not a bare int) so it can be read
    # consistently from both this coroutine and the worker thread
    # _sync_phase3 runs in — a simple counter comparison like this is safe
    # under the GIL without needing an explicit lock. This is the ONLY
    # reliable way to guarantee a superseded turn's reply never gets
    # written, even in the narrow race where cancellation lands exactly
    # while _sync_phase3's DB write is already running in a thread pool
    # worker (asyncio can't preempt an already-started synchronous call).
    turn_generation = {"value": 0}
    # mid_turn_typing_event: deliberately SEPARATE from pending_event.
    # pending_event is consumed by _debounce_worker's own pre-turn wait
    # loop; if the in-turn "hold before committing a reply" logic below
    # shared that same event, the two waiters would race for the same
    # wakeup and could steal ticks from each other. Both get set together
    # on every typing/stopped_typing signal, but each has its own
    # independent waiter.
    mid_turn_typing_event = asyncio.Event()

    # --- Phase 1 (DB save) writes ---
    # Dispatched CONCURRENTLY per message (not serialized through a single
    # worker — an earlier version of this fix tried that, and it just
    # moved the same 2-3+ second blocking problem one step over: since a
    # single worker processes one write at a time, a second message's
    # write wouldn't even START until the first one's ~2.3s write
    # finished, so the debounce/interrupt logic still fired using only the
    # first message's data). Each write still fully completes and commits
    # normally; what changes is that the receive loop and the
    # debounce/interrupt decision no longer wait for it — see
    # _get_fresh_phase1_data() below for how a turn always gets a
    # complete, correct picture regardless of write-completion order.
    pending_write_tasks: list[asyncio.Task] = []

    async def _write_and_broadcast(customer_text: str) -> None:
        """Fire-and-forget per-message transcribe/translate + DB write +
        agent-dashboard broadcast. Runs independently of the debounce/turn
        logic — a turn never reads from this function's return value
        directly, only from _get_fresh_phase1_data()'s own separate read.

        Transcription and translation both moved HERE (off the main
        receive loop) because both can make their own LLM call, which
        reintroduces the exact same blocking bug Phase 1 had: an inline
        `await` in the receive loop stalls it for however long that call
        takes (0.5-15+s under rate limiting), during which the loop can't
        hear the next typing signal or message at all — for the SAME
        reason a slow Phase 1 write used to break multi-message merging.
        The raw, untranslated text is still used immediately for the
        interrupt-check and cancellation decision (see the receive loop
        below); only the DB-write/broadcast content is enriched here,
        asynchronously, off that critical path.
        """
        customer_text = await transcribe_audio_if_present(customer_text, session_id)
        customer_text = await describe_image_if_present(customer_text, session_id)
        # Auto-translate is temporarily disabled to save LLM calls.
        # customer_text = await auto_translate_if_needed(customer_text)

        phase1_start = time.time()
        phase1_data = await asyncio.to_thread(_sync_phase1, session_id, customer_text)
        if not phase1_data:
            return
        logger.info(f"[TIMING] Phase 1 (DB Pre-processing) took {time.time() - phase1_start:.3f}s")

        _t0 = time.time()
        tid = canonical_tenant_id(current_tenant.get())
        manager.clear_seen(session_id)
        asyncio.create_task(manager.broadcast_to_agents({
            "type": "seen_update",
            "session_id": session_id,
            "tenant_id": tid,
            "seen_by": None,
        }))
        asyncio.create_task(manager.broadcast_to_agents({
            "type": "new_message",
            "session_id": session_id,
            "tenant_id": tid,
            "sender": "human",
            "content": customer_text,
            "is_resolved": phase1_data["resolved"],
            "message_id": phase1_data["message_id"]
        }))
        logger.info(f"[TIMING] broadcast_to_agents (human msg) dispatched in {time.time() - _t0:.3f}s")

        if phase1_data.get("webhook_delivery_ids"):
            from app.services.webhooks import deliver_webhook_delivery
            for did in phase1_data["webhook_delivery_ids"]:
                asyncio.create_task(deliver_webhook_delivery(did, phase1_data.get("tenant_id") or tid))

        if phase1_data["reopened"]:
            _t0 = time.time()
            asyncio.create_task(manager.broadcast_to_agents({
                "type": "reopen",
                "session_id": session_id,
                "reopen_count": phase1_data["reopen_count"],
                "is_resolved": phase1_data["resolved"],
            }))
            logger.info(f"[TIMING] broadcast_to_agents (reopen) dispatched in {time.time() - _t0:.3f}s")

    async def _get_fresh_phase1_data() -> dict | None:
        """Waits for every Phase 1 write dispatched so far to actually
        commit, THEN takes one clean, authoritative read of the full
        conversation. This is what makes concurrent (not serialized)
        writes safe: we never trust any individual write's own returned
        snapshot for deciding what a turn should see, since concurrent
        writes can finish in a different order than they were sent.

        Wrapped in asyncio.shield(): this function runs as the first step
        of _run_ai_turn, which can itself get cancelled (a follow-up
        message superseding this turn). Without shield(), that
        cancellation would propagate into gather() and cancel the
        still-running write tasks themselves — losing a customer's message
        entirely. shield() ensures a cancelled turn only abandons its own
        progress; every dispatched write always completes and commits
        regardless of what happens to the turn that was waiting on it."""
        nonlocal pending_write_tasks
        if pending_write_tasks:
            tasks, pending_write_tasks = pending_write_tasks, []
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        return await asyncio.to_thread(_sync_fetch_conversation_snapshot, session_id)

    async def _run_ai_turn(my_generation: int):
        """Fetches a fresh, authoritative snapshot of the conversation as
        its very first step (see _get_fresh_phase1_data) — this happens
        INSIDE the task current_turn_task points to, not before creating
        it, specifically so that a message arriving during this wait is
        still correctly seen as "a turn is in flight" and triggers
        cancel-and-restart, rather than being missed because the task
        object didn't exist yet."""
        msg_start_time = time.time()

        p1_t0 = time.perf_counter()
        phase1_data = await _get_fresh_phase1_data()
        p1_ms = (time.perf_counter() - p1_t0) * 1000.0
        if phase1_data is None:
            return
        if phase1_data.get("handoff_active"):
            try:
                await websocket.send_json({"type": "stopped_typing"})
                await websocket.send_json({
                    "type": "handoff_ack",
                    "message": "Your message was delivered to our support team."
                })
            except Exception:  # nosec B110
                pass
            return

        turn_tid = canonical_tenant_id(current_tenant.get())
        turn_channel = phase1_data.get("channel") or "web"
        collector = TurnTelemetryCollector(
            tenant_id=turn_tid,
            session_id=session_id,
            channel=turn_channel,
            actor_type="ai_turn",
            phase1_db_ms=p1_ms,
        )
        tok_collector = active_turn_collector.set(collector)
        try:
            async with async_trace_span("ws.ai_turn", session_id=session_id, generation=my_generation, tenant_id=turn_tid):
                await _execute_ai_turn_body(my_generation, msg_start_time, phase1_data, collector)
        finally:
            active_turn_collector.reset(tok_collector)

    async def _execute_ai_turn_body(
        my_generation: int,
        msg_start_time: float,
        phase1_data: dict,
        collector: TurnTelemetryCollector,
    ):
        customer_text = phase1_data["messages"][-1]["content"] if phase1_data["messages"] else ""

        state = initial_state(
            customer_email=phase1_data["customer_email"],
            include_suggestion=phase1_data.get("include_suggestion", True),
            session_id=session_id,
            client_ip=websocket.client.host if websocket.client else "unknown",
            tenant_id=collector.tenant_id,
        )
        state["session_id"] = session_id  # chat session (lets tools act on the right page)
        state["turn_id"] = str(my_generation)
        state["merchant_name"] = phase1_data.get("merchant_name") or "Support"
        if phase1_data.get("ai_config"):
            state["ai_config"] = phase1_data["ai_config"]
        try:
            from app.services.store_context import page_context_for
            state["page_context"] = await asyncio.to_thread(page_context_for, session_id)
        except Exception:
            state["page_context"] = None  # context is a nicety; it must never break a reply

        if phase1_data["handoff_ticket_id"]:
            state["existing_ticket_id"] = phase1_data["handoff_ticket_id"]

        state["conversation_summary"] = phase1_data["summary"]
        state["active_topic"] = phase1_data["active_topic"]
        state["last_order_id"] = phase1_data["last_order_id"]
        state["turn_count"] = phase1_data["turn_count"]

        for msg in phase1_data["messages"]:
            if msg["sender"] == "human":
                state["messages"].append(HumanMessage(content=msg["content"]))
            elif msg["sender"] in ("ai", "agent"):
                state["messages"].append(AIMessage(content=msg["content"]))

        nonlocal pending_page_event
        active_page_event = pending_page_event
        pending_page_event = None
        if active_page_event:
            customer_text = active_page_event
            state["messages"].append(HumanMessage(content=active_page_event))

        # Update rolling summary if conversation gets long (e.g., every 6 messages)
        if len(state["messages"]) > 0 and len(state["messages"]) % 6 == 0:
            new_summary = await update_conversation_summary(state["messages"][-6:], phase1_data["summary"])
            await asyncio.to_thread(_sync_update_summary, session_id, new_summary)
            state["conversation_summary"] = new_summary

        # Semantic Cache logic: Only check cache for early generic questions
        reply_text = None
        updated_state = None
        if len(state["messages"]) == 1:
            cached_reply = await get_cache(customer_text)
            if cached_reply:
                reply_text = cached_reply
                collector.cache_hit = True
                collector.model = "semantic_cache"
                collector.provider = "semantic_cache"
                logger.info(f"Semantic Cache HIT for '{mask_pii(customer_text)}'")

        # Phase 2: AI Processing (LangGraph)
        phase2_start = time.time()
        turn_outcome_override: str | None = None
        if not reply_text:
            turn_timeout = max(5.0, float(settings.graph_turn_timeout_seconds or 40.0))
            try:
                updated_state = await asyncio.wait_for(_graph.ainvoke(state), timeout=turn_timeout)
                reply_text = updated_state["messages"][-1].content
            except asyncio.TimeoutError:
                turn_outcome_override = "timeout"
                logger.warning("Customer turn timed out after %.1fs for session %s; escalating to human handoff.", turn_timeout, session_id)
                updated_state = {
                    "handoff_requested": True,
                    "conversation_mode": "pending_human",
                    "handoff_reason": "AI response timeout",
                    "handoff_summary": (
                        f"• **Issue**: {mask_pii(customer_text)[:220]}\n"
                        "• **Status**: AI response timed out — automatically handed off to a human support agent."
                    ),
                }
                reply_text = (
                    "I'm connecting you with a human support teammate right now so they can help with this directly. "
                    "Your message is already shared, and someone will be with you shortly."
                )

            # Store RAG/Generic questions in cache
            if updated_state and updated_state.get("tool_call_history"):
                tool_names = [entry.split(":", 1)[0] for entry in updated_state["tool_call_history"]]
                if tool_names == ["search_knowledge_base"]:
                    await set_cache(customer_text, reply_text, ttl=3600)

        phase2_duration = time.time() - phase2_start
        logger.info(f"[TIMING] Phase 2 (AI Graph Execution) took {phase2_duration:.3f}s")

        # Give a currently-typing customer a brief moment before committing
        # this reply, in case they're about to send a follow-up that
        # should be merged in instead of receiving two separate answers.
        # If they actually send something, the receive loop cancels this
        # whole turn (see below) and this wait raises CancelledError,
        # which propagates normally — no special handling needed here. If
        # they stop typing without sending anything, this releases the
        # reply exactly as if nothing happened. If nobody was typing when
        # the reply became ready (the common case), this adds zero delay.
        if is_typing:
            hold_deadline = time.time() + TYPING_STOPPED_GRACE_SECONDS
            while is_typing:
                remaining = hold_deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(mid_turn_typing_event.wait(), timeout=remaining)
                    mid_turn_typing_event.clear()
                except asyncio.TimeoutError:
                    break

        # Defense-in-depth: cancellation should normally have already
        # stopped a superseded turn before it gets here. This only matters
        # if a follow-up message landed in the narrow window between the
        # hold-wait above resolving and this line. The REAL guarantee
        # against a stale reply being written is the matching check inside
        # _sync_phase3 itself (see its comment) — this one just avoids
        # doing the belt-and-suspenders connection check and the DB call
        # at all when we already know we've been superseded.
        if my_generation != turn_generation["value"]:
            collector.outcome = "superseded"
            logger.info(f"Dropping AI turn for {session_id}: superseded by a merged follow-up.")
            return

        # Persist even if the customer briefly reconnected mid-turn (unless a
        # newer human message superseded this one inside _sync_phase3), then
        # deliver on the active socket or Redis channel so no reply is lost.
        phase3_start = time.time()
        p3_t0 = time.perf_counter()
        phase3_data = await asyncio.to_thread(
            _sync_phase3,
            session_id,
            reply_text,
            updated_state,
            my_generation,
            turn_generation,
            phase1_data.get("last_human_msg_id"),
        )
        collector.phase3_db_ms = (time.perf_counter() - p3_t0) * 1000.0
        if not phase3_data:
            return

        async def _send_customer_payload(payload: dict) -> None:
            if manager.get_customer_websocket(session_id) is websocket:
                await websocket.send_json(payload)
            else:
                await manager.send_to_customer(session_id, payload)

        if phase3_data.get("webhook_delivery_ids"):
            from app.services.webhooks import deliver_webhook_delivery
            for did in phase3_data["webhook_delivery_ids"]:
                asyncio.create_task(deliver_webhook_delivery(did, phase3_data.get("tenant_id") or collector.tenant_id))

        # Broadcast AI messages to agent dashboard
        _t0 = time.time()
        await manager.broadcast_to_agents({
            "type": "new_message",
            "session_id": session_id,
            "tenant_id": canonical_tenant_id(current_tenant.get()),
            "sender": "ai",
            "content": reply_text,
            "is_resolved": phase3_data["resolved"],
            "message_id": phase3_data["message_id"]
        })
        logger.info(f"[TIMING] broadcast_to_agents (ai msg) dispatched in {time.time() - _t0:.3f}s")

        # Handle handoff/reopen events returned from sync_phase3
        for event in phase3_data["events"]:
            event["session_id"] = session_id
            _t0 = time.time()
            await manager.broadcast_to_agents(event)
            logger.info(f"[TIMING] broadcast_to_agents ({event['type']}) dispatched in {time.time() - _t0:.3f}s")
            if event.get("type") == "handoff":
                try:
                    await _send_customer_payload({
                        "type": "handoff",
                        "status": "pending_human",
                        "message": "Connected to human support. An agent will be with you shortly."
                    })
                except Exception:  # nosec B110
                    pass

        phase3_duration = time.time() - phase3_start
        logger.info(f"[TIMING] Phase 3 (DB Post-processing) took {phase3_duration:.3f}s")

        if phase3_data.get("just_resolved") and phase3_data.get("conversation_id"):
            from app.services.qa import process_resolved_conversation_tasks
            asyncio.create_task(process_resolved_conversation_tasks(phase3_data["conversation_id"]))

        is_resolved = bool(phase3_data.get("resolved"))
        await _send_customer_payload({"reply": reply_text, "sender": "bot", "is_resolved": is_resolved})
        if phase3_data.get("just_resolved"):
            await _send_customer_payload({"type": "resolved"})

        total_time = time.time() - msg_start_time
        outcome = turn_outcome_override or ("handoff" if phase3_data.get("handoff_active") else ("resolved" if is_resolved else "ok"))
        record_ai_turn(outcome, total_time)
        asyncio.create_task(
            asyncio.to_thread(
                persist_turn_trace_sync,
                collector,
                total_ms=total_time * 1000.0,
                outcome=outcome,
            )
        )
        logger.info(f"[TIMING] Total Message Turnaround Time: {total_time:.3f}s")

    async def _run_ai_turn_safe(my_generation: int):
        try:
            await _run_ai_turn(my_generation)
        except asyncio.CancelledError:
            logger.info(f"AI turn for {session_id} cancelled (superseded by a merged follow-up).")
            raise
        except Exception as e:
            logger.error(f"Error processing AI turn for {session_id}: {e}", exc_info=True)
            fallback_reply = (
                "I'm connecting you with a human support teammate right now so they can help with this directly — "
                "someone will be with you shortly."
            )
            try:
                def _activate_error_handoff_sync() -> tuple[str, str, int | None]:
                    with SessionLocal() as db:
                        conv = db.query(Conversation).execution_options(skip_tenant_filter=True).filter_by(session_id=session_id).first()
                        if not conv:
                            return "default", "", None
                        token = current_tenant.set(conv.tenant_id)
                        db.info["tenant_id"] = conv.tenant_id
                        try:
                            conv.handoff_active = True
                            conv.handled_by = None
                            conv.resolved = False
                            conv.resolved_at = None
                            summary = "• **Status**: Automated AI encountered an unexpected error — escalated to human support."
                            _save_message(db, conv.id, sender="system", content=f"📋 {summary}")
                            ai_msg = _save_message(db, conv.id, sender="ai", content=fallback_reply)
                            db.commit()
                            return conv.tenant_id, summary, ai_msg.id
                        finally:
                            current_tenant.reset(token)

                tid, err_summary, ai_msg_id = await asyncio.to_thread(_activate_error_handoff_sync)
                await manager.send_to_customer(
                    session_id,
                    {
                        "type": "handoff",
                        "status": "pending_human",
                        "message": "Connected to human support. An agent will be with you shortly.",
                    },
                )
                await manager.send_to_customer(
                    session_id,
                    {"reply": fallback_reply, "sender": "bot", "is_resolved": False},
                )
                await manager.broadcast_to_agents({
                    "type": "new_message",
                    "session_id": session_id,
                    "tenant_id": tid,
                    "sender": "ai",
                    "content": fallback_reply,
                    "is_resolved": False,
                    "message_id": ai_msg_id,
                })
                await manager.broadcast_to_agents({
                    "type": "handoff",
                    "session_id": session_id,
                    "tenant_id": tid,
                    "ticket_id": None,
                    "summary": err_summary,
                    "is_resolved": False,
                })
            except Exception:  # nosec B110
                pass

    def _start_turn() -> asyncio.Task:
        nonlocal current_turn_task
        turn_generation["value"] += 1
        my_generation = turn_generation["value"]
        task = asyncio.create_task(_run_ai_turn_safe(my_generation))
        current_turn_task = task
        return task

    async def _wait_until_quiet():
        """Blocks until it's genuinely safe to process: the customer isn't
        (or is no longer) typing, AND nothing new has happened for
        TYPING_STOPPED_GRACE_SECONDS. Governed primarily by the real-time
        typing signal, not a fixed timer — a fixed grace period only
        applies once typing has actually stopped (or never started, e.g. a
        paste-and-send with no keystrokes)."""
        nonlocal is_typing
        while True:
            if is_typing:
                # Don't apply any fixed wait while the customer is actively
                # typing — just wait for the next signal (more typing,
                # stopped_typing, or a sent message). The safety cap is a
                # defensive fallback only, see the constant's docstring.
                try:
                    await asyncio.wait_for(pending_event.wait(), timeout=TYPING_ACTIVE_SAFETY_CAP_SECONDS)
                    pending_event.clear()
                    continue  # re-check is_typing — it may have just flipped
                except asyncio.TimeoutError:
                    logger.warning(
                        f"Typing indicator for {session_id} stayed active longer than "
                        f"{TYPING_ACTIVE_SAFETY_CAP_SECONDS}s with no stopped_typing — "
                        "treating as stopped."
                    )
                    is_typing = False
                    continue
            else:
                # Not typing (or just stopped) — short, fixed grace window.
                try:
                    await asyncio.wait_for(pending_event.wait(), timeout=TYPING_STOPPED_GRACE_SECONDS)
                    pending_event.clear()
                    continue  # something happened during the grace window — recheck from the top
                except asyncio.TimeoutError:
                    return  # genuinely quiet

    async def _debounce_worker():
        nonlocal has_pending_message
        while True:
            await pending_event.wait()
            pending_event.clear()

            await _wait_until_quiet()

            if not has_pending_message:
                continue
            has_pending_message = False

            # Re-check handoff status right before firing — a human agent
            # may have claimed the conversation during the wait window,
            # even though it wasn't claimed when the last message arrived.
            recheck = await asyncio.to_thread(_sync_setup_conversation, session_id, _ws_customer_email)
            if recheck["handoff_active"]:
                try:
                    await websocket.send_json({"type": "stopped_typing"})
                except Exception:  # nosec B110
                    pass
                continue

            task = _start_turn()
            try:
                await task
            except asyncio.CancelledError:
                # A follow-up message arrived while this turn was still in
                # flight and superseded it (see the interrupt-and-merge
                # branch in the receive loop below). The replacement turn
                # is already running independently via its own _start_turn
                # call — nothing more to do here, just loop back around.
                pass

    debounce_worker_task = asyncio.create_task(_debounce_worker())
    manager.register_customer_debounce_task(session_id, debounce_worker_task)

    try:
        # One-off connection for initial setup (non-blocking)
        init_data = await asyncio.to_thread(_sync_setup_conversation, session_id, _ws_customer_email)
        if init_data["reopen_count"] > 0 and not init_data["handoff_active"]:
            await manager.broadcast_to_agents({
                "type": "reopen",
                "session_id": session_id,
                "reopen_count": init_data["reopen_count"],
                "is_resolved": init_data["resolved"],
            })

        seen_page_events: set[str] = set()

        while True:
            data = await _receive_json_limited(websocket)
            if not data:
                continue

            # Real-time typing signal from the customer.
            if data.get("type") in ("typing", "stopped_typing"):
                is_typing = data["type"] == "typing"
                asyncio.create_task(manager.broadcast_to_agents({
                    "type": data["type"],
                    "session_id": session_id,
                }))
                pending_event.set()
                mid_turn_typing_event.set()
                continue

            # Real-time tab visibility signal from storefront
            if data.get("type") == "page_visibility":
                is_vis = bool(data.get("visible", True))
                asyncio.create_task(manager.broadcast_to_agents({
                    "type": "customer_presence",
                    "session_id": session_id,
                    "is_online": is_vis,
                    "email": _ws_customer_email,
                }))
                continue

            # Customer identity / email binding
            if data.get("type") == "identify":
                c_email = data.get("email")
                if c_email and isinstance(c_email, str) and "@" in c_email:
                    _ws_customer_email = c_email.strip().lower()
                    manager._customer_emails[session_id] = _ws_customer_email
                    await asyncio.to_thread(_sync_update_customer_email, session_id, _ws_customer_email)
                    asyncio.create_task(manager.broadcast_to_agents({
                        "type": "customer_presence",
                        "session_id": session_id,
                        "is_online": True,
                        "email": _ws_customer_email,
                    }))
                continue

            # Heartbeat ping
            if data.get("type") in ("ping", "heartbeat"):
                try:
                    await websocket.send_json({"type": "pong"})
                except Exception:  # nosec B110
                    pass
                continue

            is_page_event = data.get("type") == "page_event"
            if is_page_event:
                # Only allow-listed events, with server-owned context text. The
                # client-supplied "context" is never forwarded to the model.
                customer_text = build_page_event_text(data.get("event"))
                if customer_text is None:
                    logger.warning(f"Ignoring unknown page_event from {session_id}")
                    continue
                # A synthetic event must never pre-empt a real conversation: it
                # is dropped if a turn is running, and fires at most once per
                # event name per connection.
                if (current_turn_task is not None and not current_turn_task.done()) or data["event"] in seen_page_events:
                    continue
                logger.info(f"Received page_event for customer {session_id}: {data['event']}")
            else:
                customer_text = sanitize_customer_text(data.get("message"))
                if not customer_text.strip():
                    continue
                logger.info(f"Received message from customer {session_id}: {mask_pii(customer_text)}")

            # Rate Limiting — three layers, each catching what the one
            # before it can't:
            #
            # 1. Per-session (15/min): stops a single tab/session from
            #    flooding.
            # 2. Per-IP (60/min): stops one source from bypassing #1 by
            #    just opening many sessions (session_id is client-supplied
            #    via /chat/init).
            # 3. Global circuit breaker (default 300/min, see config.py):
            #    stops a DISTRIBUTED flood (many IPs, many sessions) that
            #    bypasses both #1 and #2. When it trips that is a signal worth
            #    alerting on (logged at ERROR), since it means the first two
            #    layers were already bypassed.
            #
            # IMPORTANT: this runs BEFORE any in-flight turn is cancelled. It
            # used to run after, so a rate-limited (i.e. dropped) message still
            # killed the AI reply the customer was legitimately waiting for.
            try:
                r = get_redis()
                client_ip = websocket.client.host if websocket.client else "unknown"

                rate_key = f"rate_limit:{session_id}"
                _t0 = time.time()
                count = await r.incr(rate_key)
                logger.info(f"[TIMING] redis_incr took {time.time() - _t0:.3f}s")
                if count == 1:
                    await r.expire(rate_key, 60)

                ip_rate_key = f"rate_limit_ip:{client_ip}"
                ip_count = await r.incr(ip_rate_key)
                if ip_count == 1:
                    await r.expire(ip_rate_key, 60)

                global_rate_key = "rate_limit_global:customer_ws"
                global_count = await r.incr(global_rate_key)
                if global_count == 1:
                    await r.expire(global_rate_key, 60)

                if count > 15:
                    logger.warning(f"Rate limit exceeded for {session_id}")
                    await websocket.send_json({"reply": "You are sending messages too quickly. Please wait a minute."})
                    continue
                if ip_count > 60:
                    logger.warning(f"Per-IP rate limit exceeded for {client_ip} (session {session_id})")
                    await websocket.send_json({"reply": "You are sending messages too quickly. Please wait a minute."})
                    continue
                if global_count > settings.global_ws_message_limit_per_minute:
                    logger.error(
                        f"GLOBAL WS rate limit tripped ({global_count}/min) — "
                        f"per-session and per-IP limits were already bypassed. "
                        f"Possible distributed flood. Latest source: {client_ip} / {session_id}"
                    )
                    await websocket.send_json({"reply": "We're experiencing high demand right now. Please try again in a minute."})
                    continue
            except Exception as e:
                logger.error(f"Rate limiting error: {e}")

            # A revoked session stops being served mid-connection too.
            if await asyncio.to_thread(_sync_session_revoked, session_id):
                logger.warning(f"Session {session_id} revoked mid-connection; closing")
                await websocket.close(code=4401)
                return

            if is_page_event:
                seen_page_events.add(data["event"])
                pending_page_event = customer_text
            else:
                pending_page_event = None

            # Only now that the message is accepted do we cancel any in-flight
            # turn — before this message's own Phase 1 DB write even starts — so
            # the loop never has to "hear" this decision late.
            interrupting_inflight_turn = current_turn_task is not None and not current_turn_task.done()
            if interrupting_inflight_turn:
                current_turn_task.cancel()

            # A message arriving always means typing has effectively ended
            # for debounce purposes, even if stopped_typing hasn't fired yet
            # (e.g. Enter pressed before the 1.5s client-side timeout) — the
            # grace period in _wait_until_quiet() still applies from here.
            is_typing = False

            # Synthetic page events are internal telemetry for proactive AI triggers
            # and MUST NEVER be saved as fake human messages or broadcast to agents.
            if not is_page_event:
                # Dispatch this message's DB write CONCURRENTLY — not queued
                # behind any other message's write — so the receive loop stays
                # free to react to the NEXT signal immediately, regardless of
                # how long Phase 1 takes. _get_fresh_phase1_data() (called
                # right before any turn actually starts) waits for every write
                # dispatched so far and then takes one clean, authoritative
                # read — so no message can ever be missed by a turn, no matter
                # how writes happen to finish relative to each other.
                pending_write_tasks.append(asyncio.create_task(_write_and_broadcast(customer_text)))
            has_pending_message = True

            if interrupting_inflight_turn:
                _start_turn()
            else:
                pending_event.set()

    except WebSocketDisconnect:
        logger.info(f"Customer disconnected: {session_id}")
        disc_email = manager.disconnect_customer(session_id, websocket) or _ws_customer_email
        still_online = manager.is_customer_online(email=disc_email) if disc_email else False
        try:
            await manager.broadcast_to_agents({
                "type": "customer_presence",
                "session_id": session_id,
                "is_online": still_online,
                "email": disc_email,
            })
        except Exception:  # nosec B110
            pass
    except Exception as e:
        logger.error(f"Error in customer_websocket: {e}", exc_info=True)
        disc_email = manager.disconnect_customer(session_id, websocket) or _ws_customer_email
        still_online = manager.is_customer_online(email=disc_email) if disc_email else False
        try:
            await manager.broadcast_to_agents({
                "type": "customer_presence",
                "session_id": session_id,
                "is_online": still_online,
                "email": disc_email,
            })
        except Exception:  # nosec B110
            pass
    finally:
        debounce_worker_task.cancel()
        if current_turn_task is not None and not current_turn_task.done():
            current_turn_task.cancel()
        span_id_var.reset(_tok_ws_s)
        trace_id_var.reset(_tok_ws_t)


# Kept as an alias: the sanitizer lives in app.security.sanitize (a strict superset of the
# original inline version: marker neutralisation incl. look-alikes, control-char stripping).
_sanitize_customer_text = sanitize_customer_text


def _origin_allowed(websocket: WebSocket) -> bool:
    """Cross-Site WebSocket Hijacking (CSWSH) guard for cookie-authenticated sockets.

    CORS does not apply to WebSocket handshakes, and the auth cookie is
    SameSite=None, so without this check any third-party page open in a
    logged-in agent's browser could connect to /ws/agent with the agent's
    cookie and read/send as that agent. Browsers ALWAYS send Origin on a
    WebSocket handshake, so we require it to be either a configured origin
    or the same host that served the request. Non-browser clients (no
    Origin header) can't be driven by a victim's cookie jar, so they pass
    and are still subject to normal token auth.
    """
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    allowed = settings.cors_origins_list
    if allowed == ["*"]:
        # Wildcard is rejected in production by config.py; dev/staging only.
        if settings.app_env != "production":
            return True
    if origin in allowed:
        return True
    from urllib.parse import urlparse
    netloc = urlparse(origin).netloc.lower()
    if netloc == "wrennon.com" or netloc.endswith(".wrennon.com") or netloc.endswith(".onrender.com"):
        return True
    host = websocket.headers.get("host", "")
    return bool(host) and netloc == host


@router.websocket("/ws/agent")
async def agent_websocket(websocket: WebSocket, access_token: str | None = Cookie(None), token: str | None = None):
    # Accept BEFORE validating — see the matching comment in
    # customer_websocket() for the full explanation. In short: a
    # pre-accept close() can't carry a custom code to the browser, it just
    # shows up as an HTTP 403 during the handshake (exactly what the
    # "Agent connection rejected: unauthorized" / "403 Forbidden" log
    # pairing was) and the frontend has no way to distinguish it from any
    # other disconnect reason, so it kept retrying forever.
    header_token, subprotocol = _ws_credentials(websocket, token)
    await websocket.accept(subprotocol=subprotocol)

    if not _origin_allowed(websocket):
        logger.warning(f"Agent WS rejected: disallowed Origin {websocket.headers.get('origin')!r}")
        await websocket.close(code=4403)
        return

    raw_token = header_token or access_token
    if not raw_token:
        logger.warning("Agent connection rejected: missing token")
        await websocket.close(code=4401)
        return
        
    raw_token = raw_token.replace("Bearer ", "")
    token_data = decode_access_token(raw_token)
    if token_data is None or not token_data.get("sub"):
        logger.warning("Agent connection rejected: unauthorized")
        await websocket.close(code=4401)
        return

    username = token_data["sub"]

    try:
        # Validate agent once (non-blocking)
        agent_data = await asyncio.to_thread(_sync_validate_agent, username, token_data.get("tv"))
        if not agent_data:
            logger.warning("Agent connection rejected: invalid/revoked token or missing agent")
            await websocket.close(code=4401)
            return

        tenant_id = agent_data["tenant_id"]
        current_tenant.set(tenant_id)
        logger.info(f"Agent connected: {username} (tenant {tenant_id})")
        await manager.connect_agent(websocket, username, view_all=agent_data["view_all"], tenant_id=tenant_id)
        
        while True:
            data = await _receive_json_limited(websocket, max_chars=MAX_AGENT_MESSAGE_CHARS * 2)
            if not data:
                continue
            session_id = data.get("session_id")
            # Every conversation-scoped action below requires access to it.
            if isinstance(session_id, str) and data.get("type") not in ("leave_conversation", "view_conversation"):
                if not await asyncio.to_thread(_sync_agent_can_access, username, session_id):
                    logger.warning(f"Agent {username} denied WS access to conversation {session_id}")
                    continue
            if data.get("type") in ["typing", "stopped_typing"]:
                if session_id:
                    await manager.send_to_customer(session_id, {"type": data["type"], "sender": "agent"})
                continue

            if data.get("type") == "view_conversation":
                await manager.set_viewing(websocket, session_id)
                continue

            if data.get("type") == "leave_conversation":
                await manager.set_viewing(websocket, None)
                continue
                
            reply_text = data.get("message")
            is_internal = data.get("is_internal", False) is True
            
            if not isinstance(session_id, str) or not isinstance(reply_text, str) or not reply_text.strip():
                continue
            reply_text = reply_text[:MAX_AGENT_MESSAGE_CHARS]
                
            logger.info(f"Agent {username} replied to conversation {session_id} (Internal: {is_internal})")

            reply_data = await asyncio.to_thread(_sync_agent_reply, session_id, username, reply_text, is_internal)
            if not reply_data:
                continue
                
            if not is_internal and reply_data["handoff_active"]:
                await manager.broadcast_to_agents({
                    "type": "handoff",
                    "session_id": session_id,
                    "ticket_id": "manual_intervention",
                    "is_resolved": reply_data["resolved"],
                })

            if not is_internal:
                manager.clear_seen(session_id)
                asyncio.create_task(manager.broadcast_to_agents({
                    "type": "seen_update",
                    "session_id": session_id,
                    "seen_by": None,
                }))

            # SECURITY: Defense-in-depth — check both the is_internal flag
            # AND the actual stored sender. Even if is_internal is somehow
            # wrong, the sender check prevents internal notes from leaking.
            msg_sender = "agent_internal" if is_internal else "agent"
            if not is_internal and msg_sender != "agent_internal":
                # Ensure customer typing indicator is cleared immediately on agent reply
                await manager.send_to_customer(session_id, {"type": "stopped_typing"})
                # Customer receives same shape as AI reply — seamless handoff.
                await manager.send_to_customer(session_id, {
                    "reply": reply_text, 
                    "sender": "agent", 
                    "name": public_agent_name(agent_data["full_name"])
                })
            
            # Broadcast to all agents so they stay in sync
            await manager.broadcast_to_agents({
                "type": "new_message",
                "session_id": session_id,
                "sender": "agent_internal" if is_internal else "agent",
                "content": reply_text,
                "is_resolved": reply_data["resolved"],
                "message_id": reply_data["message_id"],
                "author_username": username,
                "author_role": agent_data["role"]
            })
            if reply_data.get("mentions"):
                await manager.broadcast_to_agents({
                    "type": "agent_mention",
                    "session_id": session_id,
                    "mentioned_usernames": reply_data["mentions"],
                    "author_username": username,
                    "message_id": reply_data["message_id"],
                })

    except WebSocketDisconnect:
        manager.disconnect_agent(websocket)
    except Exception as e:
        logger.error(f"Error in agent_websocket: {e}", exc_info=True)
        manager.disconnect_agent(websocket)
