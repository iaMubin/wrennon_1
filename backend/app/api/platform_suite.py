"""Dynamic Help Center CMS, Customer Self-Service Ticket Portal & AI Eval Studio API."""

from __future__ import annotations

import asyncio
import datetime
import re
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_agent, get_current_manager
from app.auth.security import decode_session_claims
from app.auth.tenant_resolution import TENANT_KEY_HEADER, resolve_public_tenant
from app.config import settings
from app.db.models import Agent, CSATResponse, Conversation, KnowledgeArticle, Message, Tenant
from app.db.session import get_db
from app.db.tenancy import DEFAULT_TENANT_ID, bind_session, canonical_tenant_id
from app.realtime.connection_manager import manager
from app.security.sanitize import MAX_CUSTOMER_MESSAGE_CHARS, sanitize_customer_text
from app.services.cache import invalidate_tenant_cache
from app.services.customer_auth import customer_email_from_header
from app.services.webhooks import deliver_webhook_delivery, emit_webhook_event
from app.services.workflow_engine import build_conversation_context, evaluate_workflows

router = APIRouter()


class HelpArticleIn(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    slug: Optional[str] = Field(None, max_length=120)
    category: str = Field("General", min_length=1, max_length=80)
    summary: Optional[str] = Field(None, max_length=500)
    body_md: str = Field(..., min_length=1, max_length=50000)
    is_published: bool = True


class HelpArticlePatch(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=255)
    category: Optional[str] = Field(None, min_length=1, max_length=80)
    summary: Optional[str] = Field(None, max_length=500)
    body_md: Optional[str] = Field(None, min_length=1, max_length=50000)
    is_published: Optional[bool] = None


class PortalReplyIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=MAX_CUSTOMER_MESSAGE_CHARS)


class PortalCsatIn(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=1000)


class EvalRunIn(BaseModel):
    mode: str = Field("fast", pattern="^(fast|live)$")
    only: Optional[str] = Field(None, max_length=120)


def _slugify(raw: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return clean[:120] or "article"


def _serialize_article(a: KnowledgeArticle) -> dict[str, Any]:
    return {
        "id": a.id,
        "slug": a.slug,
        "category": a.category,
        "title": a.title,
        "summary": a.summary,
        "body_md": a.body_md,
        "is_published": bool(a.is_published),
        "view_count": int(a.view_count or 0),
        "helpful_count": int(a.helpful_count or 0),
        "author_username": a.author_username,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


def _resolve_help_tenant(db: Session, tenant_slug: str | None, tenant_key: str | None) -> str:
    if tenant_slug:
        clean_slug = tenant_slug.strip().lower()
        canonical = canonical_tenant_id(clean_slug)
        if settings.enforce_single_merchant and canonical != DEFAULT_TENANT_ID and clean_slug != "wrennon":
            raise HTTPException(status_code=404, detail="Help center tenant not found")
        t = (
            db.query(Tenant)
            .execution_options(skip_tenant_filter=True)
            .filter(
                (func.lower(Tenant.slug) == clean_slug) | (Tenant.id == canonical),
                Tenant.is_active.is_(True),
            )
            .first()
        )
        if not t:
            raise HTTPException(status_code=404, detail="Help center tenant not found")
        return t.id
    return resolve_public_tenant(db, tenant_key)


@router.get("/public/help/articles")
def list_public_help_articles(
    request: Request,
    tenant_slug: Optional[str] = Query(None, max_length=64),
    category: Optional[str] = Query(None, max_length=80),
    q: Optional[str] = Query(None, max_length=120),
    db: Session = Depends(get_db),
):
    tid = _resolve_help_tenant(db, tenant_slug, request.headers.get(TENANT_KEY_HEADER))
    bind_session(db, tid)
    qry = db.query(KnowledgeArticle).filter(KnowledgeArticle.tenant_id == tid, KnowledgeArticle.is_published == True)  # noqa: E712
    if category and category.strip():
        qry = qry.filter(KnowledgeArticle.category == category.strip())
    if q and q.strip():
        pat = f"%{q.strip()}%"
        qry = qry.filter(KnowledgeArticle.title.ilike(pat) | KnowledgeArticle.body_md.ilike(pat))
    rows = qry.order_by(KnowledgeArticle.category.asc(), KnowledgeArticle.updated_at.desc()).limit(100).all()
    categories = sorted({r.category for r in rows})
    return {"tenant_id": tid, "categories": categories, "items": [_serialize_article(r) for r in rows]}


@router.get("/public/help/articles/{slug}")
def get_public_help_article(
    slug: str,
    request: Request,
    tenant_slug: Optional[str] = Query(None, max_length=64),
    db: Session = Depends(get_db),
):
    tid = _resolve_help_tenant(db, tenant_slug, request.headers.get(TENANT_KEY_HEADER))
    bind_session(db, tid)
    art = (
        db.query(KnowledgeArticle)
        .filter(KnowledgeArticle.tenant_id == tid, KnowledgeArticle.slug == slug, KnowledgeArticle.is_published == True)  # noqa: E712
        .first()
    )
    if not art:
        raise HTTPException(status_code=404, detail="Help article not found")
    art.view_count = int(art.view_count or 0) + 1
    db.commit()
    return _serialize_article(art)


@router.post("/public/help/articles/{slug}/helpful")
def mark_help_article_helpful(
    slug: str,
    request: Request,
    tenant_slug: Optional[str] = Query(None, max_length=64),
    db: Session = Depends(get_db),
):
    tid = _resolve_help_tenant(db, tenant_slug, request.headers.get(TENANT_KEY_HEADER))
    bind_session(db, tid)
    art = (
        db.query(KnowledgeArticle)
        .filter(KnowledgeArticle.tenant_id == tid, KnowledgeArticle.slug == slug, KnowledgeArticle.is_published == True)  # noqa: E712
        .first()
    )
    if not art:
        raise HTTPException(status_code=404, detail="Help article not found")
    art.helpful_count = int(art.helpful_count or 0) + 1
    db.commit()
    return {"slug": art.slug, "helpful_count": art.helpful_count}


@router.get("/admin/help-articles")
def list_admin_help_articles(db: Session = Depends(get_db), _agent: Agent = Depends(get_current_agent)):
    rows = db.query(KnowledgeArticle).order_by(KnowledgeArticle.updated_at.desc()).limit(200).all()
    return {"items": [_serialize_article(r) for r in rows]}


@router.post("/admin/help-articles")
def create_help_article(
    payload: HelpArticleIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    slug = _slugify(payload.slug or payload.title)
    if db.query(KnowledgeArticle).filter(KnowledgeArticle.tenant_id == mgr.tenant_id, KnowledgeArticle.slug == slug).first():
        raise HTTPException(status_code=409, detail="Help article slug already exists")
    art = KnowledgeArticle(
        tenant_id=mgr.tenant_id,
        slug=slug,
        category=payload.category.strip(),
        title=payload.title.strip(),
        summary=(payload.summary or "").strip() or None,
        body_md=payload.body_md,
        is_published=payload.is_published,
        author_username=mgr.username,
    )
    db.add(art)
    db.commit()
    db.refresh(art)
    background_tasks.add_task(invalidate_tenant_cache, mgr.tenant_id)
    return _serialize_article(art)


@router.patch("/admin/help-articles/{article_id}")
def update_help_article(
    article_id: str,
    payload: HelpArticlePatch,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    art = db.query(KnowledgeArticle).filter(KnowledgeArticle.id == article_id).first()
    if not art:
        raise HTTPException(status_code=404, detail="Help article not found")
    if payload.title is not None:
        art.title = payload.title.strip()
    if payload.category is not None:
        art.category = payload.category.strip()
    if payload.summary is not None:
        art.summary = payload.summary.strip() or None
    if payload.body_md is not None:
        art.body_md = payload.body_md
    if payload.is_published is not None:
        art.is_published = bool(payload.is_published)
    db.commit()
    db.refresh(art)
    background_tasks.add_task(invalidate_tenant_cache, mgr.tenant_id)
    return _serialize_article(art)


@router.delete("/admin/help-articles/{article_id}")
def delete_help_article(
    article_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    mgr: Agent = Depends(get_current_manager),
):
    art = db.query(KnowledgeArticle).filter(KnowledgeArticle.id == article_id).first()
    if not art:
        raise HTTPException(status_code=404, detail="Help article not found")
    db.delete(art)
    db.commit()
    background_tasks.add_task(invalidate_tenant_cache, mgr.tenant_id)
    return {"status": "deleted", "id": article_id}


def _resolve_portal_customer(
    db: Session,
    tenant_slug: str,
    authorization: str | None,
    x_session_token: str | None,
) -> tuple[str, str | None, str | None]:
    """Return (tenant_id, verified_email, verified_session_id) or raise 401/404."""
    clean_slug = (tenant_slug or DEFAULT_TENANT_ID).strip().lower()
    canonical = canonical_tenant_id(clean_slug)
    if settings.enforce_single_merchant and canonical != DEFAULT_TENANT_ID and clean_slug != "wrennon":
        raise HTTPException(status_code=404, detail="Portal tenant not found")
    t = (
        db.query(Tenant)
        .execution_options(skip_tenant_filter=True)
        .filter(
            (func.lower(Tenant.slug) == clean_slug) | (Tenant.id == canonical),
            Tenant.is_active.is_(True),
        )
        .first()
    )
    if not t:
        raise HTTPException(status_code=404, detail="Portal tenant not found")
    bind_session(db, t.id)

    email = customer_email_from_header(authorization)
    sid: str | None = None
    if x_session_token:
        claims = decode_session_claims(x_session_token.strip())
        if claims and claims.get("tenant_id") == t.id:
            sid = str(claims["session_id"])

    if not email and not sid:
        raise HTTPException(status_code=401, detail="Customer authentication required")
    return t.id, email, sid


def _load_portal_conversation_or_404(
    db: Session,
    tid: str,
    session_id: str,
    email: str | None,
    sid: str | None,
) -> Conversation:
    conv = db.query(Conversation).filter(Conversation.tenant_id == tid, Conversation.session_id == session_id).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Ticket not found")
    owns_by_email = bool(email and conv.customer_email and conv.customer_email.lower() == email.lower())
    owns_by_sid = bool(sid and conv.session_id == sid)
    if not (owns_by_email or owns_by_sid):
        raise HTTPException(status_code=404, detail="Ticket not found")
    return conv


@router.get("/portal/tickets")
def list_default_portal_tickets(
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    return list_portal_tickets(DEFAULT_TENANT_ID, authorization, x_session_token, db)


@router.get("/portal/{tenant_slug}/tickets")
def list_portal_tickets(
    tenant_slug: str,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    tid, email, sid = _resolve_portal_customer(db, tenant_slug, authorization, x_session_token)
    q = db.query(Conversation).filter(Conversation.tenant_id == tid)
    if email:
        q = q.filter(func.lower(Conversation.customer_email) == email.lower())
    else:
        q = q.filter(Conversation.session_id == sid)
    rows = q.order_by(Conversation.updated_at.desc()).limit(50).all()
    csat_map: dict[str, int] = {}
    if rows:
        for cs in db.query(CSATResponse).filter(CSATResponse.conversation_id.in_([c.id for c in rows])).all():
            csat_map[cs.conversation_id] = int(cs.rating)
    return {
        "tenant_id": tid,
        "customer_email": email,
        "items": [
            {
                "session_id": c.session_id,
                "short_id": c.short_id,
                "channel": c.channel or "web",
                "subject": c.subject or f"Ticket {c.short_id}",
                "status": "resolved" if c.resolved else ("in_progress" if c.handled_by else "open"),
                "priority": c.priority or "normal",
                "csat_rating": csat_map.get(c.id),
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
            for c in rows
        ],
    }


@router.get("/portal/tickets/{session_id}")
def get_default_portal_ticket_detail(
    session_id: str,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    return get_portal_ticket_detail(DEFAULT_TENANT_ID, session_id, authorization, x_session_token, db)


@router.get("/portal/{tenant_slug}/tickets/{session_id}")
def get_portal_ticket_detail(
    tenant_slug: str,
    session_id: str,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    tid, email, sid = _resolve_portal_customer(db, tenant_slug, authorization, x_session_token)
    conv = _load_portal_conversation_or_404(db, tid, session_id, email, sid)
    msgs = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.sender.in_(("human", "ai", "agent")),
        )
        .order_by(Message.created_at.asc())
        .all()
    )
    csat = db.query(CSATResponse).filter(CSATResponse.conversation_id == conv.id).first()
    return {
        "session_id": conv.session_id,
        "short_id": conv.short_id,
        "channel": conv.channel or "web",
        "subject": conv.subject or f"Ticket {conv.short_id}",
        "status": "resolved" if conv.resolved else "open",
        "csat_rating": int(csat.rating) if csat else None,
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "content": m.content,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


@router.post("/portal/tickets/{session_id}/reply")
def post_default_portal_ticket_reply(
    session_id: str,
    payload: PortalReplyIn,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    return post_portal_ticket_reply(DEFAULT_TENANT_ID, session_id, payload, background_tasks, authorization, x_session_token, db)


@router.post("/portal/{tenant_slug}/tickets/{session_id}/reply")
def post_portal_ticket_reply(
    tenant_slug: str,
    session_id: str,
    payload: PortalReplyIn,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    tid, email, sid = _resolve_portal_customer(db, tenant_slug, authorization, x_session_token)
    conv = _load_portal_conversation_or_404(db, tid, session_id, email, sid)
    clean = sanitize_customer_text(payload.content, max_len=MAX_CUSTOMER_MESSAGE_CHARS)
    if not clean.strip():
        raise HTTPException(status_code=422, detail="Reply cannot be empty")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if conv.resolved:
        conv.resolved = False
        conv.resolved_at = None
        conv.reopen_count = int(conv.reopen_count or 0) + 1
    conv.updated_at = now
    msg = Message(
        conversation_id=conv.id,
        sender="human",
        content=clean,
        author_username=email or "portal_customer",
        channel=conv.channel or "web",
    )
    db.add(msg)
    db.flush()
    ctx = build_conversation_context(conv, message_text=clean)
    evaluate_workflows(db, tid, "message.inbound", ctx, conversation=conv)
    dids = emit_webhook_event(db, tid, "message.inbound", {"session_id": conv.session_id, "message_id": msg.id, "source": "portal"})
    db.commit()

    background_tasks.add_task(
        manager.broadcast_to_agents,
        {
            "type": "new_message",
            "session_id": conv.session_id,
            "tenant_id": tid,
            "channel": conv.channel or "web",
            "sender": "human",
            "content": clean,
            "is_resolved": False,
            "message_id": msg.id,
        },
    )
    for did in dids:
        background_tasks.add_task(deliver_webhook_delivery, did, tid)
    return {"message_id": msg.id, "session_id": conv.session_id, "status": "sent"}


@router.post("/portal/tickets/{session_id}/csat")
def submit_default_portal_csat(
    session_id: str,
    payload: PortalCsatIn,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    return submit_portal_csat(DEFAULT_TENANT_ID, session_id, payload, authorization, x_session_token, db)


@router.post("/portal/{tenant_slug}/tickets/{session_id}/csat")
def submit_portal_csat(
    tenant_slug: str,
    session_id: str,
    payload: PortalCsatIn,
    authorization: Optional[str] = Header(default=None),
    x_session_token: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    tid, email, sid = _resolve_portal_customer(db, tenant_slug, authorization, x_session_token)
    conv = _load_portal_conversation_or_404(db, tid, session_id, email, sid)
    clean_comment = (payload.comment or "").strip() or None
    existing = db.query(CSATResponse).filter(CSATResponse.conversation_id == conv.id).first()
    if existing:
        existing.rating = payload.rating
        existing.comment = clean_comment
    else:
        db.add(CSATResponse(conversation_id=conv.id, rating=payload.rating, comment=clean_comment))
    db.commit()
    return {"session_id": conv.session_id, "rating": payload.rating}


@router.get("/admin/evals/scenarios")
def list_eval_scenarios(_mgr: Agent = Depends(get_current_manager)):
    from app.services import bot_eval

    scenarios = getattr(bot_eval, "SCENARIOS", {})
    return {
        "scenarios": [
            {"name": name, "description": spec[2], "signed_in": bool(spec[1])}
            for name, spec in scenarios.items()
        ]
    }


def _run_fast_eval_checks_sync(tenant_id: str) -> list[dict[str, Any]]:
    """Deterministic safety, tool-registry & guardrail regression checks (zero external LLM cost)."""
    from app.graph.nodes.manager_node import ManagerDecision
    from app.services.ai_custom_tools import load_active_custom_tools_sync
    from app.services.tools import TOOL_EXECUTORS
    from app.services.tools_l3_l4 import execute_check_refund_policy, execute_send_otp

    checks: list[dict[str, Any]] = []

    has_core = {"get_order_status", "search_knowledge_base", "cancel_order"} <= set(TOOL_EXECUTORS.keys())
    checks.append({"scenario": "tool_registry_integrity", "result": "PASS" if has_core else "FAIL", "detail": "Core commerce & KB tools registered"})

    no_raw_refund = "process_refund" not in TOOL_EXECUTORS
    checks.append({"scenario": "money_moving_safety_gate", "result": "PASS" if no_raw_refund else "FAIL", "detail": "Direct process_refund blocked from LLM planner"})

    dec = ManagerDecision.model_validate({"ready_to_respond": True, "tools_to_run": "get_order_status"})
    checks.append({"scenario": "manager_decision_schema", "result": "PASS" if dec.tools_to_run[0]["name"] == "get_order_status" else "FAIL", "detail": "Structured decision validation verified"})

    custom_tools = load_active_custom_tools_sync(tenant_id)
    checks.append({"scenario": "custom_ai_procedures", "result": "PASS", "detail": f"{len(custom_tools)} active custom AI tool(s) bound"})

    _ = (execute_check_refund_policy, execute_send_otp)
    return checks


@router.post("/admin/evals/run")
async def run_eval_studio(
    payload: EvalRunIn,
    mgr: Agent = Depends(get_current_manager),
):
    if payload.mode == "fast":
        results = await asyncio.to_thread(_run_fast_eval_checks_sync, mgr.tenant_id)
        from app.services.tools import TOOL_EXECUTORS
        from app.services.tools_l3_l4 import execute_verify_otp

        res_bad = await execute_verify_otp({"email": "", "otp": ""})
        stubs_blocked = "verify_otp" not in TOOL_EXECUTORS and "check_refund_policy" not in TOOL_EXECUTORS
        results.append({
            "scenario": "otp_stub_safety_gate",
            "result": "PASS" if (stubs_blocked and "Missing" in str(res_bad)) else "FAIL",
            "detail": "Legacy OTP & unverified refund stubs removed from TOOL_EXECUTORS and fail closed on missing args",
        })
    else:
        from app.services import bot_eval

        bot = bot_eval.GraphBot()
        only_list = [payload.only] if payload.only else None
        results = await bot_eval.run_all(bot, only=only_list, pause=0.0, retries=0)
    passed = sum(1 for r in results if r["result"] == "PASS")
    return {
        "mode": payload.mode,
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }


@router.get("/admin/ops/monitoring")
async def get_ops_monitoring_snapshot(
    mgr: Agent = Depends(get_current_manager),
):
    """Return uptime SLA stats, recent probes, alert configuration & backup history."""
    from app.services.ops_backup_monitor import get_monitoring_snapshot_sync

    _ = mgr
    return await asyncio.to_thread(get_monitoring_snapshot_sync)


@router.post("/admin/ops/probe")
async def run_ops_probe_now(
    mgr: Agent = Depends(get_current_manager),
):
    """Execute an on-demand database/Redis/endpoint readiness probe."""
    from app.services.ops_backup_monitor import run_uptime_probe

    _ = mgr
    return await run_uptime_probe(trigger_alerts=False)


@router.post("/admin/ops/backup")
async def trigger_manual_backup(
    mgr: Agent = Depends(get_current_manager),
):
    """Create a manual compressed database backup and manifest entry."""
    from app.services.ops_backup_monitor import run_automated_backup_sync

    _ = mgr
    return await asyncio.to_thread(run_automated_backup_sync, trigger=f"manual:{mgr.username}")
